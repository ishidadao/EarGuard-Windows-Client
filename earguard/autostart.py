"""Windows 开机自启动注册表管理模块 (HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run)。"""

from __future__ import annotations

from pathlib import Path
import sys

from .config import PROJECT_ROOT

RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "EarGuard"


def build_autostart_command() -> str:
    """生成开机静默驻留托盘启动命令（优先使用打包后的 EarGuard.exe）。"""
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        return f'"{exe_path}" --minimized'

    packaged_exe = (PROJECT_ROOT / "EarGuard.exe").resolve()
    if packaged_exe.exists():
        return f'"{packaged_exe}" --minimized'

    py_exe = Path(sys.executable).resolve()
    pyw_exe = py_exe.with_name("pythonw.exe")
    runner = pyw_exe if pyw_exe.exists() else py_exe
    main_py = (PROJECT_ROOT / "main.py").resolve()
    return f'"{runner}" "{main_py}" --minimized'


def is_autostart_enabled() -> bool:
    """检查当前用户注册表中是否已配置 EarGuard 开机自启。"""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ
        ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_VALUE_NAME)
            return bool(str(val or "").strip())
    except FileNotFoundError:
        return False
    except Exception:
        return False


def set_autostart_enabled(enabled: bool) -> bool:
    """写入或移除 HKCU Run 注册表开机自启项，无需管理员权限。"""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            if enabled:
                cmd = build_autostart_command()
                winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, RUN_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False
