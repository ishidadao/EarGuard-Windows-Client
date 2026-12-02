"""EarGuard 声学计算、配置换算与日志持久化的单元测试。"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from earguard.acoustics import (
    AWeightedMeter,
    combine_energy_db,
    dbfs_sine_ref,
    energy_average_db,
    estimate_spl,
    niosh_dose_increment_pct,
    who_dose_from_niosh_pct,
    who_dose_increment_pct,
)
from earguard.config import (
    AppConfig,
    db_per_mw_to_db_per_v,
    db_per_v_to_db_per_mw,
    load_config,
    save_config,
)
from earguard.logger import DayAccumulator, EarGuardLogger


def _sine_blocks(freq_hz: float, amp: float, fs: float = 48000.0, seconds: float = 1.0):
    n = int(fs * seconds)
    t = np.arange(n, dtype=np.float64) / fs
    mono = amp * np.sin(2.0 * np.pi * freq_hz * t)
    stereo = np.stack([mono, mono], axis=1)
    # 拆分为 100ms 块，模拟实时处理，并丢弃前几块滤波器瞬态响应
    block_len = int(fs * 0.1)
    return [stereo[i : i + block_len] for i in range(0, n, block_len)]


def test_1khz_sine_amplitude_1_dbfs_a() -> None:
    meter = AWeightedMeter(48000.0, 2)
    blocks = _sine_blocks(1000.0, 1.0, 48000.0, seconds=1.0)
    rms = 0.0
    for blk in blocks:
        rms = meter.process(blk)
    dbfs = dbfs_sine_ref(rms)
    assert dbfs is not None
    assert abs(dbfs - 0.0) <= 0.2


def test_1khz_sine_amplitude_0_1_dbfs_a() -> None:
    meter = AWeightedMeter(48000.0, 2)
    blocks = _sine_blocks(1000.0, 0.1, 48000.0, seconds=1.0)
    rms = 0.0
    for blk in blocks:
        rms = meter.process(blk)
    dbfs = dbfs_sine_ref(rms)
    assert dbfs is not None
    assert abs(dbfs - (-20.0)) <= 0.2


def test_100hz_a_weighting_attenuation() -> None:
    meter = AWeightedMeter(48000.0, 2)
    blocks = _sine_blocks(100.0, 1.0, 48000.0, seconds=2.0)
    rms = 0.0
    for blk in blocks:
        rms = meter.process(blk)
    dbfs = dbfs_sine_ref(rms)
    assert dbfs is not None
    assert abs(dbfs - (-19.1)) <= 0.5


def test_multichannel_binaural_energy_average() -> None:
    meter = AWeightedMeter(48000.0, 2)
    t = np.arange(48000, dtype=np.float64) / 48000.0
    left = np.zeros_like(t)
    right = 1.0 * np.sin(2.0 * np.pi * 1000.0 * t)
    stereo = np.stack([left, right], axis=1)
    rms = meter.process(stereo)
    dbfs = dbfs_sine_ref(rms)
    assert dbfs is not None
    # 单声道满幅、另一声道静音时，ITU-T H.870 双耳能量等效平均应为 -3.01 dBFS
    assert abs(dbfs - (-3.0103)) <= 0.25


def test_silence_returns_none() -> None:
    assert dbfs_sine_ref(0.0) is None
    assert dbfs_sine_ref(1e-10) is None


def test_estimate_spl_and_volume_modes() -> None:
    # 默认入耳式耳塞启用 -6.0 dB 耦合腔 DRP -> WHO 自由/扩散场等效修正
    cfg_default = AppConfig(
        output_preset="3.5mm 单端 低增益",
        vmax_v=1.0,
        sens_db_per_v=121.0,
        calib_offset_db=0.0,
        loopback_post_volume=False,
    )
    assert cfg_default.iem_df_comp_db == pytest.approx(-6.0)
    assert estimate_spl(0.0, 0.0, cfg_default, muted=False) == pytest.approx(115.0, abs=1e-6)

    cfg = AppConfig(
        output_preset="3.5mm 单端 低增益",
        vmax_v=1.0,
        sens_db_per_v=121.0,
        iem_df_comp_db=0.0,
        calib_offset_db=0.0,
        loopback_post_volume=False,
    )
    spl = estimate_spl(0.0, 0.0, cfg, muted=False)
    assert spl == pytest.approx(121.0, abs=1e-6)

    # 音量衰减 -20 dB 时应降至 101 dB
    spl_att = estimate_spl(0.0, -20.0, cfg, muted=False)
    assert spl_att == pytest.approx(101.0, abs=1e-6)

    # 环回在音量之后时不再叠加系统音量
    cfg_post = AppConfig(
        output_preset="4.4mm 平衡 高增益",
        vmax_v=4.0,
        sens_db_per_v=121.0,
        iem_df_comp_db=-6.0,
        calib_offset_db=-1.5,
        loopback_post_volume=True,
    )
    spl_post = estimate_spl(-10.0, -20.0, cfg_post, muted=False)
    expected = 121.0 + 20.0 * math.log10(4.0) - 10.0 - 6.0 - 1.5
    assert spl_post == pytest.approx(expected, abs=1e-6)

    # 静音应返回 None
    assert estimate_spl(0.0, 0.0, cfg, muted=True) is None


def test_niosh_and_who_dose() -> None:
    assert niosh_dose_increment_pct(85.0, 8 * 3600.0) == pytest.approx(100.0, rel=1e-6)
    assert niosh_dose_increment_pct(88.0, 4 * 3600.0) == pytest.approx(100.0, rel=1e-6)
    assert who_dose_increment_pct(80.0, 40 * 3600.0) == pytest.approx(100.0, rel=1e-6)

    # 验证由 NIOSH 日剂量推算 WHO 周剂量的一致性
    niosh_40h_80db = niosh_dose_increment_pct(80.0, 40 * 3600.0)
    assert who_dose_from_niosh_pct(niosh_40h_80db) == pytest.approx(100.0, rel=1e-6)


def test_db_mw_conversion() -> None:
    # 16 Ω 时 10*log10(1000/16) ≈ 17.9588 dB
    db_v = db_per_mw_to_db_per_v(103.0412, 16.0)
    assert db_v == pytest.approx(121.0, abs=1e-3)
    db_mw = db_per_v_to_db_per_mw(121.0, 16.0)
    assert db_mw == pytest.approx(103.0412, abs=1e-3)


def test_energy_average_helpers() -> None:
    assert energy_average_db([80.0, 80.0]) == pytest.approx(80.0, abs=1e-6)
    # 两段等能量信号合并（比如 80 dB 1s + 静音等效不调用，若 80 dB 1s 与 83 dB 1s）
    combined = combine_energy_db(80.0, 1.0, 80.0, 1.0)
    assert combined == pytest.approx(80.0, abs=1e-6)


def test_config_roundtrip(tmp_path: Path) -> None:
    p = tmp_path / "config.json"
    cfg = AppConfig(output_preset="4.4mm 平衡 低增益", first_run=False)
    save_config(cfg, p)
    loaded = load_config(p)
    assert loaded.output_preset == "4.4mm 平衡 低增益"
    assert loaded.vmax_v == pytest.approx(2.0)
    assert loaded.first_run is False


def test_logger_summary_and_restore(tmp_path: Path) -> None:
    logger = EarGuardLogger(logs_dir=tmp_path)
    yesterday = DayAccumulator(
        date_str="2026-11-30",
        listening_seconds=3600,
        leq_dba=82.0,
        lmax_dba=88.0,
        niosh_dose_pct=6.25,
        seconds_above_85=120,
        seconds_above_100=0,
    )
    logger.upsert_summary(yesterday)

    today = DayAccumulator(
        date_str="2026-12-01",
        listening_seconds=1800,
        leq_dba=85.0,
        lmax_dba=91.0,
        niosh_dose_pct=6.25,
        seconds_above_85=900,
        seconds_above_100=0,
    )
    logger.upsert_summary(today)

    restored = logger.load_or_init_day("2026-12-01")
    assert restored.listening_seconds == 1800
    assert restored.niosh_dose_pct == pytest.approx(6.25)

    prior_6d = logger.get_prior_6day_niosh_pct("2026-12-01")
    assert prior_6d == pytest.approx(6.25)
    who_week = logger.compute_who_weekly_pct(today.niosh_dose_pct, prior_6d)
    assert who_week == pytest.approx(who_dose_from_niosh_pct(12.5))
