"""EarGuard 云端同步模块与声压区间统计单元测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from earguard.cloud_sync import CloudSyncClient
from earguard.config import AppConfig
from earguard.logger import DayAccumulator, EarGuardLogger, classify_spl_band


def test_classify_spl_bands() -> None:
    assert classify_spl_band(52.0) == "lt60"
    assert classify_spl_band(65.0) == "b60_70"
    assert classify_spl_band(72.5) == "b70_75"
    assert classify_spl_band(78.0) == "b75_80"
    assert classify_spl_band(82.0) == "b80_85"
    assert classify_spl_band(87.0) == "b85_90"
    assert classify_spl_band(95.0) == "ge90"


def test_day_accumulator_extended_restore(tmp_path: Path) -> None:
    logger = EarGuardLogger(logs_dir=tmp_path)
    acc = DayAccumulator(
        date_str="2026-12-01",
        listening_seconds=600,
        leq_dba=73.5,
        lmax_dba=84.0,
        niosh_dose_pct=2.5,
        seconds_above_80=30,
        seconds_above_85=0,
        seconds_above_90=0,
        seconds_above_100=0,
        max_continuous_seconds=480,
        device_preset="3.5mm 单端 低增益",
    )
    acc.bands["b70_75"] = 570
    acc.bands["b80_85"] = 30
    acc.hourly_seconds[20] = 600
    logger.upsert_summary(acc)

    restored = logger.load_or_init_day("2026-12-01")
    assert restored.max_continuous_seconds == 480
    assert restored.seconds_above_80 == 30
    assert restored.bands["b70_75"] == 570
    assert restored.hourly_seconds[20] == 600
    assert restored.device_preset == "3.5mm 单端 低增益"


def test_cloud_sync_minute_bucket_and_flush(tmp_path: Path, monkeypatch) -> None:
    captured_payloads: list[dict] = []

    def _fake_post(url: str, token: str, payload: dict, timeout_s: float = 8.0) -> dict:
        assert token == "eg_test_token_1234567890"
        captured_payloads.append(payload)
        return {"ok": True}

    monkeypatch.setattr("earguard.cloud_sync._post_json_with_fallback", _fake_post)

    cfg = AppConfig(
        cloud_sync_enabled=True,
        cloud_api_url="https://earguard.example.com/api/earguard/ingest",
        cloud_api_token="eg_test_token_1234567890",
        cloud_sync_interval_s=30,
        device_label="UnitTest-PC",
    ).normalized()

    client = CloudSyncClient(cfg=cfg, logs_dir=tmp_path)
    # 模拟两个跨分钟的数据点
    client.record_active_second(
        now_epoch=1764590400.0,
        date_str="2026-12-01",
        time_hm="20:00",
        leq_1s=70.0,
        lmax_1s=73.0,
        dbfs_1s=-22.0,
        hw_vol_db=-45.0,
        win_vol_db=0.0,
        high_gain=False,
        output_preset="3.5mm 单端 低增益",
    )
    client.record_active_second(
        now_epoch=1764590465.0,
        date_str="2026-12-01",
        time_hm="20:01",
        leq_1s=74.0,
        lmax_1s=78.0,
        dbfs_1s=-18.0,
        hw_vol_db=-45.0,
        win_vol_db=0.0,
        high_gain=False,
        output_preset="3.5mm 单端 低增益",
    )
    acc = DayAccumulator(date_str="2026-12-01", listening_seconds=2, leq_dba=72.4, lmax_dba=78.0)
    client.update_snapshot_state({"audio_device": "耳机 (TP35 Pro)", "is_silent": False}, acc)

    ok = client.flush_once()
    assert ok is True
    assert len(captured_payloads) == 1
    sent = captured_payloads[0]
    assert sent["device_label"] == "UnitTest-PC"
    assert len(sent["samples"]) == 2
    assert sent["samples"][0]["leq_dba"] == pytest.approx(70.0)
    assert sent["samples"][1]["leq_dba"] == pytest.approx(74.0)
    assert client.status().last_sync_ok is True
