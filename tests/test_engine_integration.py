"""MonitorEngine 与日志落盘的端到端集成测试。"""

from __future__ import annotations

import csv
from datetime import datetime
import math
from pathlib import Path
import time

import numpy as np

from earguard.audio import AudioBlock, VolumeState
from earguard.config import AppConfig
from earguard.logger import EarGuardLogger
from earguard.monitor import MonitorEngine
from earguard.tp35_hid import TP35HidState


class _StubVolumeReader:
    def __init__(
        self,
        vol_db: float = -10.0,
        muted: bool = False,
        device_name: str = "扬声器 (EPZ TP35 Pro)",
    ) -> None:
        self._vol_db = vol_db
        self._muted = muted
        self._device_name = device_name

    def read(self, device_name_filter: str = "") -> VolumeState:
        return VolumeState(
            available=True,
            device_id="stub-tp35-pro",
            device_name=self._device_name,
            volume_db=self._vol_db,
            muted=self._muted,
        )


class _StubTP35HidReader:
    def __init__(self, state: TP35HidState) -> None:
        self._state = state

    def start(self) -> None:
        pass

    def stop(self, timeout: float = 1.5) -> None:
        pass

    def set_enabled(self, enabled: bool) -> None:
        pass

    def set_idle_mode(self, idle: bool) -> None:
        pass

    def state(self) -> TP35HidState:
        return self._state


def _push_sine_blocks(engine: MonitorEngine, count: int = 25, dbfs_sine: float = -20.0) -> None:
    fs = 48000.0
    amp = 10.0 ** (dbfs_sine / 20.0)
    block_frames = 4800  # 100ms
    phase = 0
    for _ in range(count):
        idx = np.arange(block_frames, dtype=np.float64) + phase
        phase += block_frames
        mono = (amp * np.sin(2.0 * np.pi * 1000.0 * idx / fs)).astype(np.float32)
        stereo = np.stack([mono, mono], axis=1)
        engine.capture.queue.put(
            AudioBlock(
                samples=stereo,
                sample_rate=fs,
                channels=2,
                device_name="耳机 (TP35 Pro) [Loopback]",
                timestamp=time.time(),
            )
        )
        time.sleep(0.1)


def test_monitor_engine_end_to_end_logging(tmp_path: Path, monkeypatch) -> None:
    cfg = AppConfig(
        output_preset="3.5mm 单端 低增益",
        vmax_v=1.0,
        sens_db_per_v=121.0,
        loopback_post_volume=False,
        tp35_hid_enabled=False,
        cloud_sync_enabled=False,
        first_run=False,
    ).normalized()
    logger = EarGuardLogger(logs_dir=tmp_path)
    engine = MonitorEngine(cfg=cfg, logger=logger)
    monkeypatch.setattr(engine.capture, "start", lambda: None)
    monkeypatch.setattr(engine.capture, "stop", lambda timeout=2.0: None)
    monkeypatch.setattr(
        engine.capture,
        "status",
        lambda: (True, "扬声器 (EPZ TP35 Pro) [Loopback]", 48000.0, 2, ""),
    )
    engine.volume_reader = _StubVolumeReader(vol_db=-10.0, muted=False)  # type: ignore[assignment]

    engine.start()
    try:
        _push_sine_blocks(engine, count=25, dbfs_sine=-20.0)
    finally:
        engine.stop()

    snap = engine.snapshot()
    # 理论值: 121 + 0 + (-20) + (-10) + (-8.5 WHO自由场+真人耳套修正) = 82.5 dB(A)
    assert snap.listening_seconds_today >= 1
    assert snap.today_leq_dba is not None
    assert abs(snap.today_leq_dba - 82.5) <= 0.6
    assert snap.niosh_dose_pct_today > 0.0

    today_str = datetime.now().strftime("%Y-%m-%d")
    daily_csv = tmp_path / f"{today_str}.csv"
    assert daily_csv.exists()
    with daily_csv.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) >= 1
    assert rows[0]["device"] == "扬声器 (EPZ TP35 Pro)"
    assert rows[0]["hw_volume_db"] == ""
    assert abs(float(rows[0]["spl_leq_1s_dBA"]) - 82.5) <= 0.6

    summary_csv = tmp_path / "summary.csv"
    assert summary_csv.exists()
    with summary_csv.open("r", encoding="utf-8-sig", newline="") as f:
        srows = list(csv.DictReader(f))
    assert len(srows) == 1
    assert srows[0]["date"] == today_str


def test_monitor_engine_with_tp35_hid_volume_and_auto_gain(tmp_path: Path, monkeypatch) -> None:
    # 模拟用户真实场景: Windows 音量 100% (0.0 dB)，TP35 Pro 处于高增益 (2.0V) 且硬件音量为 -30.0 dB
    cfg = AppConfig(
        output_preset="3.5mm 单端 低增益",
        vmax_v=1.0,
        sens_db_per_v=121.0,
        loopback_post_volume=False,
        tp35_hid_enabled=True,
        tp35_auto_gain=True,
        cloud_sync_enabled=False,
        first_run=False,
    ).normalized()
    logger = EarGuardLogger(logs_dir=tmp_path)
    engine = MonitorEngine(cfg=cfg, logger=logger)
    monkeypatch.setattr(engine.capture, "start", lambda: None)
    monkeypatch.setattr(engine.capture, "stop", lambda timeout=2.0: None)
    monkeypatch.setattr(
        engine.capture,
        "status",
        lambda: (True, "耳机 (TP35 Pro) [Loopback]", 48000.0, 2, ""),
    )
    engine.volume_reader = _StubVolumeReader(
        vol_db=0.0, muted=False, device_name="耳机 (TP35 Pro)"
    )  # type: ignore[assignment]
    engine.tp35_reader = _StubTP35HidReader(
        TP35HidState(
            connected=True,
            product_name="TP35 Pro",
            firmware_version="1.5",
            hw_volume_db=-30.0,
            raw_0x03=-30 * 256,
            high_gain=True,
            hw_muted=False,
        )
    )  # type: ignore[assignment]

    engine.start()
    try:
        _push_sine_blocks(engine, count=25, dbfs_sine=-20.0)
    finally:
        engine.stop()

    snap = engine.snapshot()
    # 理论值: 121 + 20*log10(2.0) + (-20) + 0.0 + (-30.0) + (-8.5 WHO自由场+真人耳套修正) ≈ 68.52 dB(A)
    expected_spl = 121.0 + 20.0 * math.log10(2.0) - 20.0 - 30.0 - 8.5
    assert snap.hw_hid_active is True
    assert snap.hw_gain_synced is True
    assert snap.output_preset == "3.5mm 单端 高增益"
    assert snap.today_leq_dba is not None
    assert abs(snap.today_leq_dba - expected_spl) <= 0.6

    today_str = datetime.now().strftime("%Y-%m-%d")
    daily_csv = tmp_path / f"{today_str}.csv"
    with daily_csv.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) >= 1
    assert rows[0]["hw_volume_db"] == "-30.00"
    assert rows[0]["output_preset"] == "3.5mm 单端 高增益"
    assert abs(float(rows[0]["spl_leq_1s_dBA"]) - expected_spl) <= 0.6


def test_monitor_engine_holds_last_hid_volume_on_transient_drop(tmp_path: Path, monkeypatch) -> None:
    """回归测试：HID 偶发短暂断连重连时，必须沿用最近有效衰减值，绝不能跳回 0dB 产生 +30dB 假尖峰。"""
    cfg = AppConfig(
        output_preset="4.4mm 平衡 低增益",
        vmax_v=2.0,
        sens_db_per_v=121.0,
        tp35_hid_enabled=True,
        tp35_auto_gain=True,
        cloud_sync_enabled=False,
        first_run=False,
    ).normalized()
    logger = EarGuardLogger(logs_dir=tmp_path)
    engine = MonitorEngine(cfg=cfg, logger=logger)
    monkeypatch.setattr(engine.capture, "start", lambda: None)
    monkeypatch.setattr(engine.capture, "stop", lambda timeout=2.0: None)
    monkeypatch.setattr(
        engine.capture,
        "status",
        lambda: (True, "耳机 (TP35 Pro) [Loopback]", 48000.0, 2, ""),
    )
    engine.volume_reader = _StubVolumeReader(
        vol_db=0.0, muted=False, device_name="耳机 (TP35 Pro)"
    )  # type: ignore[assignment]

    stub_hid = _StubTP35HidReader(
        TP35HidState(
            connected=True,
            product_name="TP35 Pro",
            firmware_version="1.5",
            hw_volume_db=-32.0,
            raw_0x03=-32 * 256,
            high_gain=False,
            hw_muted=False,
        )
    )
    engine.tp35_reader = stub_hid  # type: ignore[assignment]

    engine.start()
    try:
        _push_sine_blocks(engine, count=12, dbfs_sine=-20.0)
        # 模拟 HID 突然断连 1.2 秒
        stub_hid._state = TP35HidState(
            connected=False,
            hw_volume_db=-32.0,
            raw_0x03=-32 * 256,
            high_gain=False,
            last_error="timeout",
        )
        _push_sine_blocks(engine, count=12, dbfs_sine=-20.0)
    finally:
        engine.stop()

    snap = engine.snapshot()
    expected_spl = 121.0 + 20.0 * math.log10(2.0) - 20.0 - 32.0 - 8.5  # ~66.52 dB(A)
    assert snap.today_lmax_dba is not None
    assert snap.today_lmax_dba < 72.0
    assert abs((snap.today_leq_dba or 0.0) - expected_spl) <= 0.6
