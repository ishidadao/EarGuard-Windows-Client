"""WASAPI 独占检测、Win32 系统托盘与开机自启模块的单元与集成测试。"""

from __future__ import annotations

import csv
from datetime import datetime
import math
from pathlib import Path
import threading
import time

import pytest

from earguard.audio import VolumeState
from earguard.autostart import build_autostart_command
from earguard.config import PROJECT_ROOT, AppConfig
from earguard.exclusive_detector import (
    ExclusiveModeDetector,
    ExclusivePlaybackState,
    SpotifyPrefsInfo,
)
from earguard.logger import EarGuardLogger
from earguard.monitor import MonitorEngine
from earguard.tp35_hid import TP35HidState
from earguard.tray import Win32TrayIcon, notify_existing_tray_to_show


def test_exclusive_detector_spotify_and_false_positive_guards(monkeypatch) -> None:
    det = ExclusiveModeDetector()
    monkeypatch.setattr(det._smtc, "list_playing_apps", lambda: ["Spotify.exe"])

    # 1) Spotify 开启独占且关闭归一化 (无损直通): 触发独占监测并主动让出环回流
    monkeypatch.setattr(
        det._spotify_prefs,
        "read",
        lambda: SpotifyPrefsInfo(
            found=True,
            exclusive=True,
            normalize=False,
            device_id="{dev-tp35}",
        ),
    )
    st = det.evaluate(
        target_device_id="{dev-tp35}",
        loopback_silent_for_s=2.0,
        loopback_callbacks_stalled_for_s=2.0,
        endpoint_exclusive_locked=False,
        base_exclusive_dbfs_a=-13.5,
    )
    assert st.playing is True
    assert st.app_name == "Spotify"
    assert st.should_yield_loopback is True
    assert st.estimated_dbfs_a == pytest.approx(-13.5)

    # 2) Spotify 输出到另一台音箱设备 ID 时，绝不能误判到当前 TP35 耳机上
    st_other_dev = det.evaluate(
        target_device_id="{dev-other-speaker}",
        loopback_silent_for_s=3.0,
        loopback_callbacks_stalled_for_s=3.0,
        endpoint_exclusive_locked=False,
        base_exclusive_dbfs_a=-13.5,
    )
    assert st_other_dev.playing is False

    # 3) 共享模式下静音网页视频/静音片段 (excl=False 且端点未被独占锁): 绝不误报
    monkeypatch.setattr(
        det._spotify_prefs,
        "read",
        lambda: SpotifyPrefsInfo(
            found=True,
            exclusive=False,
            normalize=True,
            device_id="{dev-tp35}",
        ),
    )
    st_shared_quiet = det.evaluate(
        target_device_id="{dev-tp35}",
        loopback_silent_for_s=5.0,
        loopback_callbacks_stalled_for_s=0.1,
        endpoint_exclusive_locked=False,
        base_exclusive_dbfs_a=-13.5,
    )
    assert st_shared_quiet.playing is False


def test_monitor_engine_spotify_exclusive_mode_spl_and_logging(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = AppConfig(
        output_preset="4.4mm 平衡 低增益",
        vmax_v=2.0,
        sens_db_per_v=121.0,
        iem_df_comp_db=-6.0,
        tp35_hid_enabled=True,
        tp35_auto_gain=True,
        exclusive_mode_detect=True,
        exclusive_ref_dbfs_a=-13.5,
        cloud_sync_enabled=False,
        first_run=False,
    ).normalized()
    logger = EarGuardLogger(logs_dir=tmp_path)
    engine = MonitorEngine(cfg=cfg, logger=logger)

    yield_flags: list[bool] = []
    monkeypatch.setattr(engine.capture, "start", lambda: None)
    monkeypatch.setattr(engine.capture, "stop", lambda timeout=2.0: None)
    monkeypatch.setattr(
        engine.capture,
        "status",
        lambda: (False, "耳机 (TP35 Pro)", 96000.0, 2, "WASAPI 独占让行中"),
    )
    monkeypatch.setattr(engine.capture, "exclusive_metrics", lambda: (True, 5.0))
    monkeypatch.setattr(
        engine.capture,
        "set_yield_for_exclusive",
        lambda flag: yield_flags.append(bool(flag)),
    )

    # 模拟即使 Windows 系统共享音量为 -20 dB 且静音，独占直通依然只受 TP35 硬件音量 (-30 dB) 控制
    monkeypatch.setattr(
        engine.volume_reader,
        "read",
        lambda filt="": VolumeState(
            available=True,
            device_id="{tp35-id}",
            device_name="耳机 (TP35 Pro)",
            volume_db=-20.0,
            muted=True,
        ),
    )
    monkeypatch.setattr(engine.tp35_reader, "start", lambda: None)
    monkeypatch.setattr(engine.tp35_reader, "stop", lambda timeout=1.5: None)
    monkeypatch.setattr(
        engine.tp35_reader,
        "state",
        lambda: TP35HidState(
            connected=True,
            product_name="TP35 Pro",
            firmware_version="1.5",
            hw_volume_db=-30.0,
            raw_0x03=-30 * 256,
            high_gain=False,
            hw_muted=False,
        ),
    )
    monkeypatch.setattr(
        engine.exclusive_detector,
        "evaluate",
        lambda **kwargs: ExclusivePlaybackState(
            playing=True,
            app_name="Spotify",
            estimated_dbfs_a=-13.5,
            spotify_exclusive_pref=True,
            should_yield_loopback=True,
        ),
    )

    engine.start()
    try:
        time.sleep(1.35)
    finally:
        engine.stop()

    snap = engine.snapshot()
    # 理论值: 121 + 20*log10(2.0) + (-13.5) + 0.0(独占绕过系统音量) + (-30.0) + (-6.0) = 77.52 dB(A)
    expected_spl = 121.0 + 20.0 * math.log10(2.0) - 13.5 - 30.0 - 6.0
    assert snap.exclusive_active is True
    assert snap.exclusive_app == "Spotify"
    assert snap.listening_seconds_today >= 1
    assert snap.today_leq_dba is not None
    assert abs(snap.today_leq_dba - expected_spl) <= 0.2
    assert any(yield_flags)

    today_str = datetime.now().strftime("%Y-%m-%d")
    daily_csv = tmp_path / f"{today_str}.csv"
    assert daily_csv.exists()
    with daily_csv.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) >= 1
    assert "[Spotify 独占]" in rows[0]["device"]
    assert rows[0]["hw_volume_db"] == "-30.00"


def test_win32_tray_lifecycle_and_show_ipc() -> None:
    shown_ev = threading.Event()
    icon_file = PROJECT_ROOT / "assets" / "earguard.ico"
    tray = Win32TrayIcon(
        icon_path=icon_file if icon_file.exists() else None,
        on_show=lambda: shown_ev.set(),
        on_open_portal=lambda: None,
        on_sync_now=lambda: None,
        get_autostart=lambda: True,
        on_toggle_autostart=lambda: None,
        on_exit=lambda: None,
    )
    tray.start()
    try:
        tray.update_tooltip("EarGuard 单元测试: 71.5 dB(A)")
        assert notify_existing_tray_to_show() is True
        assert shown_ev.wait(timeout=1.5) is True
    finally:
        tray.stop()


def test_autostart_command_has_minimized_flag() -> None:
    cmd = build_autostart_command()
    assert "--minimized" in cmd
