"""纯 ctypes 原生 Win32 系统托盘图标与右键菜单模块（零外部依赖，静默无提示音）。"""

from __future__ import annotations

import ctypes
from ctypes import POINTER, Structure, WINFUNCTYPE, byref, c_ssize_t, c_size_t, c_wchar
from ctypes import wintypes
from pathlib import Path
import sys
import threading
from typing import Callable, Optional

from comtypes import GUID

TRAY_WINDOW_CLASS = "EarGuardTrayMessageWindow"
WM_APP = 0x8000
WM_EARGUARD_TRAY = WM_APP + 1
WM_EARGUARD_SHOW_MAIN = WM_APP + 2
WM_EARGUARD_QUIT_LOOP = WM_APP + 3

WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
NIN_BALLOONUSERCLICK = 0x0405

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010

# NIIF_INFO (0x01) | NIIF_NOSOUND (0x10)：弹出托盘气泡时严格禁止播放系统提示音以免惊吓耳朵！
NIIF_INFO_SILENT = 0x00000001 | 0x00000010

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
IDI_APPLICATION = 32512

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
MF_CHECKED = 0x00000008
MF_UNCHECKED = 0x00000000
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002

IDM_SHOW = 1001
IDM_PORTAL = 1002
IDM_SYNC = 1003
IDM_AUTOSTART = 1004
IDM_EXIT = 1005

LRESULT = c_ssize_t
WPARAM = c_size_t
LPARAM = c_ssize_t
WNDPROC = WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)


class WNDCLASSW(Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class NOTIFYICONDATAW(Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", c_wchar * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", c_wchar * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", c_wchar * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


def notify_existing_tray_to_show() -> bool:
    """当用户重复双击 EarGuard.exe 时，唤醒已驻留托盘的实例弹出主窗口。"""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = wintypes.HWND
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL
        hwnd = user32.FindWindowW(TRAY_WINDOW_CLASS, None)
        if hwnd:
            user32.PostMessageW(hwnd, WM_EARGUARD_SHOW_MAIN, 0, 0)
            return True
    except Exception:
        pass
    return False


class Win32TrayIcon:
    """后台消息线程驱动的原生 Windows 托盘图标。"""

    def __init__(
        self,
        icon_path: Optional[Path],
        on_show: Callable[[], None],
        on_open_portal: Callable[[], None],
        on_sync_now: Callable[[], None],
        get_autostart: Callable[[], bool],
        on_toggle_autostart: Callable[[], None],
        on_exit: Callable[[], None],
    ) -> None:
        self._icon_path = icon_path
        self._on_show = on_show
        self._on_open_portal = on_open_portal
        self._on_sync_now = on_sync_now
        self._get_autostart = get_autostart
        self._on_toggle_autostart = on_toggle_autostart
        self._on_exit = on_exit

        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._hwnd: Optional[int] = None
        self._hicon: Optional[int] = None
        self._added = False
        self._last_tip = "EarGuard 耳机音量监测"
        self._thread: Optional[threading.Thread] = None
        self._wndproc_ref: Optional[WNDPROC] = None

    def start(self) -> None:
        if sys.platform != "win32":
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="EarGuardTrayThread", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def stop(self) -> None:
        if sys.platform != "win32":
            return
        with self._lock:
            hwnd = self._hwnd
        if hwnd:
            try:
                user32 = ctypes.windll.user32
                user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
                user32.PostMessageW(hwnd, WM_EARGUARD_QUIT_LOOP, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def update_tooltip(self, tip: str) -> None:
        clean = (tip or "EarGuard 耳机音量监测")[:120]
        with self._lock:
            if not self._added or not self._hwnd or clean == self._last_tip:
                return
            self._last_tip = clean
            hwnd = self._hwnd
            hicon = self._hicon

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_TIP
        if hicon:
            nid.uFlags |= NIF_ICON
            nid.hIcon = hicon
        nid.szTip = clean
        try:
            ctypes.windll.shell32.Shell_NotifyIconW(NIM_MODIFY, byref(nid))
        except Exception:
            pass

    def show_silent_balloon(self, title: str, message: str) -> None:
        """弹出完全无声 (NIIF_NOSOUND) 的托盘提示气泡。"""
        with self._lock:
            if not self._added or not self._hwnd:
                return
            hwnd = self._hwnd
            tip = self._last_tip

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_INFO | NIF_TIP
        nid.szTip = tip[:120]
        nid.szInfoTitle = (title or "EarGuard")[:60]
        nid.szInfo = (message or "")[:240]
        nid.dwInfoFlags = NIIF_INFO_SILENT
        try:
            ctypes.windll.shell32.Shell_NotifyIconW(NIM_MODIFY, byref(nid))
        except Exception:
            pass

    def _show_context_menu(self, hwnd: int) -> None:
        user32 = ctypes.windll.user32
        user32.CreatePopupMenu.restype = wintypes.HMENU
        user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, WPARAM, wintypes.LPCWSTR]
        user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
        user32.TrackPopupMenu.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            ctypes.c_void_p,
        ]
        user32.DestroyMenu.argtypes = [wintypes.HMENU]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.GetCursorPos.argtypes = [POINTER(wintypes.POINT)]

        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            auto_flag = MF_CHECKED if self._get_autostart() else MF_UNCHECKED
            user32.AppendMenuW(hmenu, MF_STRING, IDM_SHOW, "打开 EarGuard 主界面")
            user32.SetMenuDefaultItem(hmenu, IDM_SHOW, 0)
            user32.AppendMenuW(hmenu, MF_STRING, IDM_PORTAL, "打开网页工作台")
            user32.AppendMenuW(hmenu, MF_STRING, IDM_SYNC, "立即同步云端")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING | auto_flag, IDM_AUTOSTART, "开机自动启动")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, IDM_EXIT, "彻底退出 EarGuard")

            pt = wintypes.POINT()
            user32.GetCursorPos(byref(pt))
            user32.SetForegroundWindow(hwnd)
            user32.TrackPopupMenu(
                hmenu,
                TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON,
                pt.x,
                pt.y,
                0,
                hwnd,
                None,
            )
            user32.PostMessageW(hwnd, 0, 0, 0)
        finally:
            user32.DestroyMenu(hmenu)

    def _run_loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        shell32 = ctypes.windll.shell32

        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.RegisterClassW.argtypes = [POINTER(WNDCLASSW)]
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
        user32.LoadIconW.restype = wintypes.HICON
        user32.GetMessageW.argtypes = [POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.TranslateMessage.argtypes = [POINTER(wintypes.MSG)]
        user32.DispatchMessageW.argtypes = [POINTER(wintypes.MSG)]
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, POINTER(NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        hinst = kernel32.GetModuleHandleW(None)

        def _wnd_proc(hwnd, msg, wparam, lparam):
            if msg == WM_EARGUARD_TRAY:
                ev = int(lparam) & 0xFFFF
                if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK, NIN_BALLOONUSERCLICK):
                    self._on_show()
                elif ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._show_context_menu(hwnd)
                return 0
            if msg == WM_EARGUARD_SHOW_MAIN:
                self._on_show()
                return 0
            if msg == WM_COMMAND:
                cmd_id = int(wparam) & 0xFFFF
                if cmd_id == IDM_SHOW:
                    self._on_show()
                elif cmd_id == IDM_PORTAL:
                    self._on_open_portal()
                elif cmd_id == IDM_SYNC:
                    self._on_sync_now()
                elif cmd_id == IDM_AUTOSTART:
                    self._on_toggle_autostart()
                elif cmd_id == IDM_EXIT:
                    self._on_exit()
                return 0
            if msg == WM_EARGUARD_QUIT_LOOP:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(_wnd_proc)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = TRAY_WINDOW_CLASS
        user32.RegisterClassW(byref(wc))

        hwnd = user32.CreateWindowExW(
            0,
            TRAY_WINDOW_CLASS,
            "EarGuardTrayHidden",
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            hinst,
            None,
        )
        if not hwnd:
            self._ready.set()
            return

        hicon = None
        if self._icon_path and self._icon_path.exists():
            hicon = user32.LoadImageW(
                None,
                str(self._icon_path),
                IMAGE_ICON,
                0,
                0,
                LR_LOADFROMFILE | LR_DEFAULTSIZE,
            )
        if not hicon:
            hicon = user32.LoadIconW(None, ctypes.cast(IDI_APPLICATION, wintypes.LPCWSTR))

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_EARGUARD_TRAY
        nid.hIcon = hicon
        nid.szTip = self._last_tip

        added = bool(shell32.Shell_NotifyIconW(NIM_ADD, byref(nid)))
        with self._lock:
            self._hwnd = int(hwnd)
            self._hicon = int(hicon) if hicon else None
            self._added = added

        self._ready.set()

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(byref(msg))
                user32.DispatchMessageW(byref(msg))
        finally:
            if added:
                del_nid = NOTIFYICONDATAW()
                del_nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
                del_nid.hWnd = hwnd
                del_nid.uID = 1
                shell32.Shell_NotifyIconW(NIM_DELETE, byref(del_nid))
            with self._lock:
                self._added = False
                self._hwnd = None
