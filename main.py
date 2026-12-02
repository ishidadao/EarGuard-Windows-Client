"""EarGuard 耳机音量监测主程序入口。"""

from __future__ import annotations

import argparse
import ctypes
import os
from pathlib import Path
import sys
import time

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

from earguard.config import DEFAULT_CONFIG_PATH, load_config, save_config
from earguard.monitor import MonitorEngine
from earguard.tray import notify_existing_tray_to_show

_SINGLE_INSTANCE_MUTEX = None


def _acquire_single_instance_lock(nogui: bool = False) -> bool:
    """确保同一时间只有一个 EarGuard 实例轮询 TP35 Pro USB HID，重复打开时唤醒已驻留托盘的窗口。"""
    global _SINGLE_INSTANCE_MUTEX
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        mutex = kernel32.CreateMutexW(None, False, "Local\\EarGuardSingleInstanceMutex")
        err = kernel32.GetLastError()
        _SINGLE_INSTANCE_MUTEX = mutex
        if err == 183:  # ERROR_ALREADY_EXISTS
            if not nogui:
                if not notify_existing_tray_to_show():
                    try:
                        user32 = ctypes.windll.user32
                        hwnd = user32.FindWindowW(None, "EarGuard 耳机音量监测")
                        if hwnd:
                            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                            user32.SetForegroundWindow(hwnd)
                    except Exception:
                        pass
            return False
    except Exception:
        return True
    return True


def run_nogui(engine: MonitorEngine) -> None:
    """无图形界面模式：每秒向控制台输出一行监测数据。"""
    print("EarGuard 控制台监测模式已启动，按 Ctrl+C 退出...")
    last_seq = -1
    try:
        while True:
            snap = engine.snapshot()
            if snap.tick_seq != last_seq:
                last_seq = snap.tick_seq
                spl_txt = (
                    f"{snap.spl_leq_1s_dba:.1f} dB(A)"
                    if snap.spl_leq_1s_dba is not None
                    else "静音"
                )
                lmax_txt = (
                    f"{snap.spl_max_1s_dba:.1f}"
                    if snap.spl_max_1s_dba is not None
                    else "--"
                )
                leq1m_txt = (
                    f"{snap.leq_1min_dba:.1f}"
                    if snap.leq_1min_dba is not None
                    else "--"
                )
                dbfs_txt = (
                    f"{snap.current_dbfs_a:.1f}"
                    if snap.current_dbfs_a is not None
                    else "--"
                )
                vol_txt = (
                    f"{snap.volume_db:.1f}dB"
                    if snap.volume_available
                    else "N/A"
                )
                if snap.muted and snap.volume_available:
                    vol_txt += "(静音)"
                if snap.hw_hid_active and snap.hw_volume_db is not None:
                    g_txt = (
                        "高增益"
                        if snap.hw_high_gain is True
                        else ("低增益" if snap.hw_high_gain is False else "?")
                    )
                    hw_txt = f"{snap.hw_volume_db:.2f}dB({g_txt})"
                else:
                    hw_txt = "未启用"
                warn_txt = f" [警告: {snap.warn_reason}]" if snap.warn_active else ""
                print(
                    f"[{snap.timestamp_str}] 设备={snap.device_name} | Win音量={vol_txt} | TP35硬件={hw_txt} | "
                    f"dBFS_A={dbfs_txt} | 声压={spl_txt} (峰 {lmax_txt}, 1m={leq1m_txt}) | "
                    f"NIOSH={snap.niosh_dose_pct_today:.3f}% | WHO周={snap.who_dose_pct_week:.3f}%{warn_txt}",
                    flush=True,
                )
            time.sleep(0.2)
    except KeyboardInterrupt:
        print("\n正在保存日志并退出...")


def main() -> None:
    parser = argparse.ArgumentParser(description="EarGuard 耳机实时音量（分贝）监测工具")
    parser.add_argument(
        "--nogui",
        action="store_true",
        help="以控制台无界面模式运行，每秒打印一行实时监测日志",
    )
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="启动后直接静默隐藏到系统托盘（用于开机自动启动）",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="配置文件路径（默认 config.json）",
    )
    args = parser.parse_args()

    if not _acquire_single_instance_lock(nogui=bool(args.nogui)):
        if args.nogui:
            print("检测到已有 EarGuard 实例正在运行，已避免重复抢占 USB HID 设备。")
        return

    cfg = load_config(args.config)
    if not args.config.exists():
        save_config(cfg, args.config)

    engine = MonitorEngine(cfg=cfg)
    engine.start()

    try:
        if args.nogui:
            run_nogui(engine)
        else:
            from earguard.gui import EarGuardApp

            app = EarGuardApp(
                engine=engine,
                cfg=cfg,
                start_minimized=bool(args.minimized),
            )
            app.run()
    finally:
        engine.stop()


if __name__ == "__main__":
    main()
