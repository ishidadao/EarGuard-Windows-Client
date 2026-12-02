"""WASAPI 独占模式播放检测模块（基于零依赖 WinRT SMTC 媒体控制接口 + 端点会话核验）。

设计目标：
1. 当 Spotify / Foobar2000 / Apple Music / Tidal 等开启 WASAPI 独占直通时，音频流绕过
   Windows 混音器 (audiodg.exe)，常规环回采集将收不到 PCM 样本。
2. 本模块通过纯 ctypes 调用系统级 GlobalSystemMediaTransportControlsSessionManager (SMTC)
   获取实时播放状态 (Playing / Paused)，完全不触碰底层声卡驱动，绝不引发音频卡顿或爆音。
3. 对 Spotify 桌面端额外按文件修改时间缓存读取其 prefs 配置（识别独占开关、目标输出设备 ID
   以及响度归一化开关），确保在多声卡环境下也不会误判输出设备。
"""

from __future__ import annotations

import ctypes
from ctypes import POINTER, WINFUNCTYPE, byref, c_int32, c_uint32, c_void_p, c_wchar_p
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import List, Optional, Tuple

from comtypes import GUID

from .audio import is_any_other_render_device_playing

_PLAYBACK_STATUS_PLAYING = 4  # GlobalSystemMediaTransportControlsSessionPlaybackStatus.Playing

_IID_SMTC_STATICS = GUID("{2050C4EE-11A0-57DE-AED7-C97C70338245}")
_IID_ASYNC_INFO = GUID("{00000036-0000-0000-C000-000000000046}")
_SMTC_CLASS_NAME = "Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager"

_RO_LOCAL = threading.local()


class _HSTRING(c_void_p):
    pass


@dataclass(frozen=True)
class SpotifyPrefsInfo:
    found: bool = False
    exclusive: bool = False
    normalize: bool = True
    device_id: str = ""


@dataclass(frozen=True)
class ExclusivePlaybackState:
    playing: bool = False
    app_name: str = ""
    estimated_dbfs_a: float = -13.5
    spotify_exclusive_pref: bool = False
    should_yield_loopback: bool = False
    should_probe_exclusive_lock: bool = False


class _WinRtSmtcBridge:
    """轻量级纯 ctypes WinRT SMTC 读取器（严格释放所有 COM 接口与 HSTRING）。"""

    def __init__(self) -> None:
        self._available = sys.platform == "win32"
        self._combase = None
        self._mgr_ptr: int = 0
        if self._available:
            try:
                cb = ctypes.windll.combase
                cb.WindowsCreateString.argtypes = [c_wchar_p, c_uint32, POINTER(_HSTRING)]
                cb.WindowsCreateString.restype = c_int32
                cb.WindowsDeleteString.argtypes = [_HSTRING]
                cb.WindowsDeleteString.restype = c_int32
                cb.WindowsGetStringRawBuffer.argtypes = [_HSTRING, POINTER(c_uint32)]
                cb.WindowsGetStringRawBuffer.restype = c_wchar_p
                self._combase = cb
            except Exception:
                self._available = False

    def _ensure_ro_init(self) -> None:
        if not getattr(_RO_LOCAL, "ro_inited", False) and self._combase is not None:
            # S_OK(0), S_FALSE(1), RPC_E_CHANGED_MODE(0x80010106 — 已由 CoInitialize 初始化 STA) 均可直接调用
            self._combase.RoInitialize(1)
            _RO_LOCAL.ro_inited = True

    def _make_hstring(self, text: str) -> _HSTRING:
        hs = _HSTRING()
        if self._combase is not None:
            self._combase.WindowsCreateString(text, len(text), byref(hs))
        return hs

    def _free_hstring(self, hs: _HSTRING) -> None:
        if self._combase is not None and hs and hs.value:
            self._combase.WindowsDeleteString(hs)

    def _read_hstring(self, hs: _HSTRING) -> str:
        if self._combase is None or not hs or not hs.value:
            return ""
        ln = c_uint32()
        buf = self._combase.WindowsGetStringRawBuffer(hs, byref(ln))
        return buf[: ln.value] if buf else ""

    @staticmethod
    def _vcall(obj_ptr: int, slot: int, restype, *argtypes_and_vals):
        vtbl = ctypes.cast(obj_ptr, POINTER(POINTER(c_void_p))).contents
        argtypes = [c_void_p] + [a for a, _ in argtypes_and_vals]
        args = [c_void_p(obj_ptr)] + [v for _, v in argtypes_and_vals]
        fn = WINFUNCTYPE(restype, *argtypes)(vtbl[slot])
        return fn(*args)

    @classmethod
    def _release(cls, ptr: int) -> None:
        if ptr:
            try:
                cls._vcall(ptr, 2, c_uint32)
            except Exception:
                pass

    def _ensure_manager(self) -> int:
        if self._mgr_ptr:
            return self._mgr_ptr
        if not self._available or self._combase is None:
            return 0

        self._ensure_ro_init()
        cls_hs = self._make_hstring(_SMTC_CLASS_NAME)
        statics = c_void_p()
        async_op = c_void_p()
        ainfo = c_void_p()
        mgr = c_void_p()
        try:
            hr = self._combase.RoGetActivationFactory(
                cls_hs, byref(_IID_SMTC_STATICS), byref(statics)
            )
            if hr < 0 or not statics.value:
                return 0

            # RequestAsync -> slot 6
            hr = self._vcall(statics.value, 6, c_int32, (POINTER(c_void_p), byref(async_op)))
            if hr < 0 or not async_op.value:
                return 0

            hr = self._vcall(
                async_op.value,
                0,
                c_int32,
                (POINTER(GUID), byref(_IID_ASYNC_INFO)),
                (POINTER(c_void_p), byref(ainfo)),
            )
            if hr == 0 and ainfo.value:
                for _ in range(30):
                    st = c_int32()
                    if self._vcall(ainfo.value, 7, c_int32, (POINTER(c_int32), byref(st))) < 0:
                        break
                    if st.value != 0:  # 0=Started, 1=Completed
                        break
                    time.sleep(0.01)

            # GetResults -> slot 8
            hr = self._vcall(async_op.value, 8, c_int32, (POINTER(c_void_p), byref(mgr)))
            if hr == 0 and mgr.value:
                self._mgr_ptr = int(mgr.value)
                mgr = c_void_p(0)  # 转移所有权到 self._mgr_ptr
                return self._mgr_ptr
            return 0
        except Exception:
            return 0
        finally:
            self._release(mgr.value or 0)
            self._release(ainfo.value or 0)
            self._release(async_op.value or 0)
            self._release(statics.value or 0)
            self._free_hstring(cls_hs)

    def close(self) -> None:
        if self._mgr_ptr:
            self._release(self._mgr_ptr)
            self._mgr_ptr = 0

    def list_playing_apps(self) -> List[str]:
        """返回当前在系统媒体中心处于 Playing (4) 状态的应用标识列表。"""
        mgr_ptr = self._ensure_manager()
        if not mgr_ptr:
            return []

        vec = c_void_p()
        playing: List[str] = []
        try:
            # GetSessions -> slot 7
            hr = self._vcall(mgr_ptr, 7, c_int32, (POINTER(c_void_p), byref(vec)))
            if hr < 0 or not vec.value:
                self.close()
                return []

            sz = c_uint32()
            if self._vcall(vec.value, 7, c_int32, (POINTER(c_uint32), byref(sz))) < 0:
                return []

            count = min(16, int(sz.value))
            for idx in range(count):
                sess = c_void_p()
                pinfo = c_void_p()
                app_hs = _HSTRING()
                try:
                    if (
                        self._vcall(
                            vec.value,
                            6,
                            c_int32,
                            (c_uint32, c_uint32(idx)),
                            (POINTER(c_void_p), byref(sess)),
                        )
                        < 0
                        or not sess.value
                    ):
                        continue

                    if (
                        self._vcall(sess.value, 9, c_int32, (POINTER(c_void_p), byref(pinfo)))
                        < 0
                        or not pinfo.value
                    ):
                        continue

                    # IPlaybackInfo.get_PlaybackStatus -> slot 7
                    st = c_int32()
                    if (
                        self._vcall(pinfo.value, 7, c_int32, (POINTER(c_int32), byref(st)))
                        == 0
                        and st.value == _PLAYBACK_STATUS_PLAYING
                    ):
                        if (
                            self._vcall(
                                sess.value, 6, c_int32, (POINTER(_HSTRING), byref(app_hs))
                            )
                            == 0
                        ):
                            app_id = self._read_hstring(app_hs)
                            if app_id:
                                playing.append(app_id)
                finally:
                    self._free_hstring(app_hs)
                    self._release(pinfo.value or 0)
                    self._release(sess.value or 0)
        except Exception:
            self.close()
            return []
        finally:
            self._release(vec.value or 0)

        return playing


class SpotifyPrefsCache:
    """按文件 mtime 缓存解析 Spotify 用户 prefs，零轮询磁盘开销。"""

    def __init__(self) -> None:
        self._cached_path: Optional[Path] = None
        self._cached_mtime: float = -1.0
        self._last_scan_ts: float = 0.0
        self._info = SpotifyPrefsInfo()

    def _locate_user_prefs(self) -> Optional[Path]:
        appdata = os.environ.get("APPDATA", "")
        if not appdata:
            return None
        users_dir = Path(appdata) / "Spotify" / "Users"
        if not users_dir.exists():
            return None
        best_path: Optional[Path] = None
        best_mtime = -1.0
        try:
            for sub in users_dir.iterdir():
                p = sub / "prefs"
                if p.is_file():
                    mt = p.stat().st_mtime
                    if mt > best_mtime:
                        best_mtime = mt
                        best_path = p
        except Exception:
            return None
        return best_path

    def read(self) -> SpotifyPrefsInfo:
        now = time.monotonic()
        if self._cached_path is None or (now - self._last_scan_ts) > 15.0:
            self._last_scan_ts = now
            cand = self._locate_user_prefs()
            if cand is not None:
                self._cached_path = cand

        if self._cached_path is None or not self._cached_path.exists():
            return SpotifyPrefsInfo()

        try:
            mt = self._cached_path.stat().st_mtime
            if abs(mt - self._cached_mtime) < 1e-6:
                return self._info
            self._cached_mtime = mt

            excl = False
            normalize = True
            dev_id = ""
            txt = self._cached_path.read_text(encoding="utf-8", errors="ignore")
            for raw_line in txt.splitlines():
                line = raw_line.strip()
                if line.startswith("audio.normalize_v2="):
                    val = line.split("=", 1)[1].strip().lower()
                    normalize = val != "false"
                elif line.startswith("audio.device_selected="):
                    raw_val = line.split("=", 1)[1].strip()
                    try:
                        # Spotify 将 JSON 作为转义字符串写入 prefs
                        unescaped = json.loads(raw_val)
                        obj = json.loads(unescaped) if isinstance(unescaped, str) else unescaped
                        if isinstance(obj, dict):
                            excl = bool(obj.get("excl", False))
                            dev_id = str(obj.get("id", "") or "")
                    except Exception:
                        excl = '"excl":true' in raw_line.lower()
            self._info = SpotifyPrefsInfo(
                found=True, exclusive=excl, normalize=normalize, device_id=dev_id
            )
        except Exception:
            pass
        return self._info


def _friendly_app_name(app_id: str) -> str:
    raw = (app_id or "").strip()
    if not raw:
        return "媒体播放器"
    low = raw.lower()
    if "spotify" in low:
        return "Spotify"
    if "foobar" in low:
        return "Foobar2000"
    if "applemusic" in low or "itunes" in low:
        return "Apple Music"
    if "tidal" in low:
        return "TIDAL"
    if "qobuz" in low:
        return "Qobuz"
    if "musicbee" in low:
        return "MusicBee"
    if "cloudmusic" in low:
        return "网易云音乐"
    if "qqmusic" in low:
        return "QQ音乐"
    name = raw.replace("\\", "/").split("/")[-1]
    if name.endswith(".exe"):
        name = name[:-4]
    return name[:28] or "媒体播放器"


class ExclusiveModeDetector:
    """结合 WinRT SMTC、端点独占占用标志与 Spotify 配置识别 WASAPI 独占播放。"""

    def __init__(self) -> None:
        self._smtc = _WinRtSmtcBridge()
        self._spotify_prefs = SpotifyPrefsCache()
        self._last_poll_mono: float = 0.0
        self._cached_playing_apps: List[str] = []
        self._probed_for_current_play: bool = False

    def close(self) -> None:
        self._smtc.close()

    def evaluate(
        self,
        target_device_id: str,
        loopback_silent_for_s: float,
        loopback_callbacks_stalled_for_s: float,
        endpoint_exclusive_locked: bool,
        base_exclusive_dbfs_a: float = -13.5,
    ) -> ExclusivePlaybackState:
        """评估当前是否处于真实的 WASAPI 独占模式播放（零误报、零声卡轮询干扰）。"""
        # 只要共享环回仍在正常收到非静音音频，说明并非独占模式
        if loopback_silent_for_s < 1.5 and not endpoint_exclusive_locked:
            self._probed_for_current_play = False
            return ExclusivePlaybackState()

        now = time.monotonic()
        if (now - self._last_poll_mono) >= 1.0:
            self._last_poll_mono = now
            self._cached_playing_apps = self._smtc.list_playing_apps()

        if not self._cached_playing_apps:
            self._probed_for_current_play = False
            return ExclusivePlaybackState()

        sp_prefs = self._spotify_prefs.read()
        spotify_playing = any("spotify" in a.lower() for a in self._cached_playing_apps)

        if spotify_playing:
            # 若 Spotify 明确指定了其它非当前监测耳机的输出设备 ID，则不计入当前耳机
            if (
                sp_prefs.found
                and sp_prefs.device_id
                and target_device_id
                and sp_prefs.device_id.lower() != target_device_id.lower()
            ):
                return ExclusivePlaybackState()

            est_dbfs = (
                float(base_exclusive_dbfs_a) - 3.5
                if (sp_prefs.found and sp_prefs.normalize)
                else float(base_exclusive_dbfs_a)
            )

            # 情况 A：Spotify 配置已明确开启独占或底层端点已回报独占占用
            if sp_prefs.exclusive or endpoint_exclusive_locked:
                return ExclusivePlaybackState(
                    playing=True,
                    app_name="Spotify",
                    estimated_dbfs_a=est_dbfs,
                    spotify_exclusive_pref=sp_prefs.exclusive,
                    should_yield_loopback=True,
                    should_probe_exclusive_lock=False,
                )

            # 情况 B：未能读取到 Spotify prefs 文件时，若 SMTC 正在播放而混音器峰值持续为 0 >= 2.2s（且其它声卡无声音）
            if (
                not sp_prefs.found
                and loopback_silent_for_s >= 2.2
                and loopback_callbacks_stalled_for_s >= 2.2
                and not is_any_other_render_device_playing(target_device_id)
            ):
                return ExclusivePlaybackState(
                    playing=True,
                    app_name="Spotify",
                    estimated_dbfs_a=est_dbfs,
                    spotify_exclusive_pref=False,
                    should_yield_loopback=True,
                    should_probe_exclusive_lock=False,
                )

            return ExclusivePlaybackState()

        # 浏览器标签页不支持 WASAPI 独占，峰值持续为 0 说明网页处于静音状态，不计剂量
        raw_first = self._cached_playing_apps[0].lower()
        if any(br in raw_first for br in ("chrome", "msedge", "firefox", "brave", "opera")):
            return ExclusivePlaybackState()

        # 其它 Hi-Fi 播放器（Foobar2000 / Apple Music / TIDAL 等独占）：SMTC 播放中且混音器连续 >= 2.5s 完全为 0
        if endpoint_exclusive_locked or (
            loopback_silent_for_s >= 2.5
            and loopback_callbacks_stalled_for_s >= 2.5
            and not is_any_other_render_device_playing(target_device_id)
        ):
            primary_app = _friendly_app_name(self._cached_playing_apps[0])
            return ExclusivePlaybackState(
                playing=True,
                app_name=primary_app,
                estimated_dbfs_a=float(base_exclusive_dbfs_a),
                spotify_exclusive_pref=False,
                should_yield_loopback=True,
                should_probe_exclusive_lock=False,
            )

        return ExclusivePlaybackState()
