"""实时音频监控引擎：聚合 100ms 采样块、计算声压级与剂量、驱动日志落盘与云端同步。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import math
import queue
import threading
import time
from typing import Deque, Optional

import numpy as np

from .acoustics import (
    AWeightedMeter,
    combine_energy_db,
    dbfs_sine_ref,
    duty_cycle_energy_average_db,
    energy_average_db,
    estimate_spl,
    niosh_dose_increment_pct,
)
from .audio import AudioBlock, LoopbackCapture, VolumeReader, VolumeState
from .cloud_sync import CloudSyncClient, CloudSyncStatus
from .config import AppConfig
from .exclusive_detector import ExclusiveModeDetector, ExclusivePlaybackState
from .logger import DayAccumulator, EarGuardLogger, classify_spl_band
from .tp35_hid import (
    TP35HidReader,
    is_tp35_device_name,
    resolve_effective_preset_and_vmax,
)


@dataclass(frozen=True)
class MonitorSnapshot:
    tick_seq: int
    timestamp_str: str
    date_str: str
    stream_active: bool
    stream_error: str
    device_name: str
    volume_available: bool
    volume_db: float
    muted: bool
    is_silent: bool
    current_dbfs_a: Optional[float]
    current_spl_dba: Optional[float]
    spl_leq_1s_dba: Optional[float]
    spl_max_1s_dba: Optional[float]
    leq_1min_dba: Optional[float]
    niosh_dose_pct_today: float
    who_dose_pct_week: float
    listening_seconds_today: int
    continuous_listening_seconds: int
    today_leq_dba: Optional[float]
    today_lmax_dba: Optional[float]
    warn_active: bool
    warn_reason: str
    dose_100_reached: bool
    output_preset: str
    vmax_v: float
    hw_hid_connected: bool = False
    hw_hid_active: bool = False
    hw_volume_db: Optional[float] = None
    hw_high_gain: Optional[bool] = None
    hw_gain_synced: bool = False
    hw_firmware: str = ""
    exclusive_active: bool = False
    exclusive_app: str = ""
    cloud_status: CloudSyncStatus = CloudSyncStatus()


class MonitorEngine:
    """后台监测主引擎线程。"""

    def __init__(
        self,
        cfg: AppConfig,
        logger: Optional[EarGuardLogger] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._cfg = cfg
        self.logger = logger or EarGuardLogger()
        self.capture = LoopbackCapture(device_name_filter=cfg.device_name_filter)
        self.volume_reader = VolumeReader()
        self.tp35_reader = TP35HidReader(enabled=cfg.tp35_hid_enabled)
        self.exclusive_detector = ExclusiveModeDetector()
        self.cloud_client = CloudSyncClient(cfg=cfg, logs_dir=self.logger.logs_dir)

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        today_str = datetime.now().strftime("%Y-%m-%d")
        self._day = self.logger.load_or_init_day(today_str)
        self._prior_6day_niosh = self.logger.get_prior_6day_niosh_pct(today_str)

        self._snapshot = self._build_initial_snapshot()

    def _build_initial_snapshot(self) -> MonitorSnapshot:
        who_pct = self.logger.compute_who_weekly_pct(
            self._day.niosh_dose_pct, self._prior_6day_niosh
        )
        return MonitorSnapshot(
            tick_seq=0,
            timestamp_str=datetime.now().strftime("%H:%M:%S"),
            date_str=self._day.date_str,
            stream_active=False,
            stream_error="",
            device_name="未检测到播放设备",
            volume_available=False,
            volume_db=0.0,
            muted=True,
            is_silent=True,
            current_dbfs_a=None,
            current_spl_dba=None,
            spl_leq_1s_dba=None,
            spl_max_1s_dba=None,
            leq_1min_dba=None,
            niosh_dose_pct_today=self._day.niosh_dose_pct,
            who_dose_pct_week=who_pct,
            listening_seconds_today=self._day.listening_seconds,
            continuous_listening_seconds=0,
            today_leq_dba=self._day.leq_dba,
            today_lmax_dba=self._day.lmax_dba,
            warn_active=self._day.niosh_dose_pct >= 100.0,
            warn_reason="今日 NIOSH 噪声剂量已达 100%" if self._day.niosh_dose_pct >= 100.0 else "",
            dose_100_reached=self._day.niosh_dose_pct >= 100.0,
            output_preset=self._cfg.output_preset,
            vmax_v=self._cfg.vmax_v,
            cloud_status=self.cloud_client.status(),
        )

    def get_config(self) -> AppConfig:
        with self._lock:
            return AppConfig(**self._cfg.__dict__)

    def update_config(self, new_cfg: AppConfig) -> None:
        new_cfg.normalized()
        with self._lock:
            self._cfg = new_cfg
        self.capture.set_device_filter(new_cfg.device_name_filter)
        self.tp35_reader.set_enabled(new_cfg.tp35_hid_enabled)
        self.cloud_client.update_config(new_cfg)

    def trigger_cloud_sync(self) -> None:
        self.cloud_client.trigger_now()

    def snapshot(self) -> MonitorSnapshot:
        with self._lock:
            return self._snapshot

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        cfg = self.get_config()
        self.tp35_reader.set_enabled(cfg.tp35_hid_enabled)
        self.tp35_reader.start()
        self.capture.start()
        self.cloud_client.update_config(cfg)
        self.cloud_client.start()
        self._thread = threading.Thread(
            target=self._run, name="MonitorEngine", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 4.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self.capture.stop(timeout=2.0)
        self.tp35_reader.stop(timeout=1.5)
        self.exclusive_detector.close()
        self.logger.upsert_summary(self._day)
        self.cloud_client.stop(timeout=2.5)

    def _run(self) -> None:
        meter: Optional[AWeightedMeter] = None
        meter_fs: float = 0.0
        meter_ch: int = 0
        pending_samples: Optional[np.ndarray] = None

        sec_spl_values: list[float] = []
        sec_dbfs_values: list[float] = []
        sec_total_blocks = 0

        # 实时表头采用类声级计时间计权能量平滑 (τ ≈ 0.5s)，消除 100ms 瞬态跳字虚高感，同时在停播 400ms 内迅速归零
        _DISPLAY_EMA_ALPHA = 0.18
        ema_spl_lin = 0.0
        ema_dbfs_lin = 0.0
        silent_block_streak = 0

        window_1min: Deque[tuple[float, float]] = deque()
        high_level_streak_s = 0
        continuous_listen_s = 0
        silence_streak_s = 0
        tick_seq = 0

        last_audio_ts = 0.0
        last_non_silent_loopback_mono = 0.0
        current_dbfs_a: Optional[float] = None
        current_spl_dba: Optional[float] = None
        last_leq_1s: Optional[float] = None
        last_lmax_1s: Optional[float] = None
        excl_state = ExclusivePlaybackState()

        last_sec_tick = time.monotonic()
        last_summary_flush = time.monotonic()
        engine_start_mono = time.monotonic()

        last_tp35_vol_db: Optional[float] = None
        last_tp35_high_gain: Optional[bool] = None
        last_tp35_muted: bool = False

        while not self._stop_event.is_set():
            cfg = self.get_config()

            drained_blocks: list[AudioBlock] = []
            try:
                first_block = self.capture.queue.get(timeout=0.05)
                drained_blocks.append(first_block)
                while True:
                    try:
                        drained_blocks.append(self.capture.queue.get_nowait())
                    except queue.Empty:
                        break
            except queue.Empty:
                pass

            vol_state: VolumeState = self.volume_reader.read(cfg.device_name_filter)
            stream_active, cap_dev_name, _, _, stream_err = self.capture.status()
            dev_display = (
                vol_state.device_name
                if vol_state.available
                else (cap_dev_name or "未检测到播放设备")
            )

            hid_state = self.tp35_reader.state()
            is_tp35_endpoint = is_tp35_device_name(dev_display) or is_tp35_device_name(cap_dev_name)
            if hid_state.connected:
                last_tp35_vol_db = hid_state.hw_volume_db
                last_tp35_high_gain = hid_state.high_gain
                last_tp35_muted = bool(hid_state.hw_muted)

            hid_waiting_first_read = False
            if cfg.tp35_hid_enabled and is_tp35_endpoint:
                if hid_state.connected:
                    hid_active = True
                    applied_hw_vol_db = hid_state.hw_volume_db
                    effective_high_gain = hid_state.high_gain
                    hw_muted = bool(hid_state.hw_muted)
                elif last_tp35_vol_db is not None:
                    # HID 短暂重连期间沿用最近一次有效硬件衰减值，杜绝回退到 0.0 dB 产生 +30dB 假尖峰
                    hid_active = True
                    applied_hw_vol_db = last_tp35_vol_db
                    effective_high_gain = last_tp35_high_gain
                    hw_muted = last_tp35_muted
                else:
                    hid_active = False
                    applied_hw_vol_db = 0.0
                    effective_high_gain = None
                    hw_muted = False
                    # 启动前 2.5 秒等待 HID 完成首次握手，避免尚未读到衰减时按满量程计算
                    if (time.monotonic() - engine_start_mono) < 2.5:
                        hid_waiting_first_read = True
            else:
                hid_active = False
                applied_hw_vol_db = 0.0
                effective_high_gain = None
                hw_muted = False

            effective_muted = vol_state.muted or hw_muted

            if hid_active:
                eff_preset, eff_vmax, gain_synced = resolve_effective_preset_and_vmax(
                    cfg.output_preset,
                    cfg.vmax_v,
                    cfg.tp35_auto_gain,
                    effective_high_gain,
                )
            else:
                eff_preset, eff_vmax, gain_synced = cfg.output_preset, cfg.vmax_v, False

            def _ingest_block_level(dbfs_val: Optional[float], spl_val: Optional[float]) -> None:
                nonlocal last_audio_ts, last_non_silent_loopback_mono
                nonlocal current_dbfs_a, current_spl_dba
                nonlocal sec_total_blocks, ema_spl_lin, ema_dbfs_lin, silent_block_streak

                last_audio_ts = time.monotonic()
                sec_total_blocks += 1

                if dbfs_val is not None and dbfs_val >= -65.0:
                    last_non_silent_loopback_mono = last_audio_ts

                if (
                    dbfs_val is not None
                    and spl_val is not None
                    and not effective_muted
                    and not hid_waiting_first_read
                ):
                    sec_dbfs_values.append(dbfs_val)
                    sec_spl_values.append(spl_val)
                    silent_block_streak = 0
                    lin_spl = 10.0 ** (spl_val / 10.0)
                    lin_dbfs = 10.0 ** (dbfs_val / 10.0)
                    if ema_spl_lin <= 0.0:
                        ema_spl_lin = lin_spl
                        ema_dbfs_lin = lin_dbfs
                    else:
                        ema_spl_lin = (1.0 - _DISPLAY_EMA_ALPHA) * ema_spl_lin + _DISPLAY_EMA_ALPHA * lin_spl
                        ema_dbfs_lin = (1.0 - _DISPLAY_EMA_ALPHA) * ema_dbfs_lin + _DISPLAY_EMA_ALPHA * lin_dbfs
                    current_spl_dba = 10.0 * math.log10(max(ema_spl_lin, 1e-12))
                    current_dbfs_a = 10.0 * math.log10(max(ema_dbfs_lin, 1e-16))
                else:
                    silent_block_streak += 1
                    if silent_block_streak >= 4 or effective_muted or hid_waiting_first_read:
                        ema_spl_lin = 0.0
                        ema_dbfs_lin = 0.0
                        current_spl_dba = None
                        current_dbfs_a = None
                    elif ema_spl_lin > 0.0:
                        ema_spl_lin *= (1.0 - _DISPLAY_EMA_ALPHA)
                        ema_dbfs_lin *= (1.0 - _DISPLAY_EMA_ALPHA)
                        current_spl_dba = 10.0 * math.log10(max(ema_spl_lin, 1e-12))
                        current_dbfs_a = 10.0 * math.log10(max(ema_dbfs_lin, 1e-16))

            for blk in drained_blocks:
                if blk.has_meter_mode:
                    dbfs = blk.precomputed_dbfs_a
                    spl = (
                        None
                        if hid_waiting_first_read
                        else estimate_spl(
                            dbfs,
                            vol_state.volume_db,
                            cfg,
                            muted=effective_muted,
                            hw_vol_db=applied_hw_vol_db,
                            vmax_override=eff_vmax,
                        )
                    )
                    _ingest_block_level(dbfs, spl)
                    continue

                if (
                    meter is None
                    or abs(blk.sample_rate - meter_fs) > 1.0
                    or blk.channels != meter_ch
                ):
                    meter = AWeightedMeter(blk.sample_rate, blk.channels)
                    meter_fs = blk.sample_rate
                    meter_ch = blk.channels
                    pending_samples = None

                samples = blk.samples
                if pending_samples is not None and pending_samples.shape[1] == samples.shape[1]:
                    pending_samples = np.concatenate([pending_samples, samples], axis=0)
                else:
                    pending_samples = samples

                target_frames = max(1, int(round(meter_fs * 0.1)))
                while pending_samples is not None and pending_samples.shape[0] >= target_frames:
                    chunk = pending_samples[:target_frames]
                    rest = pending_samples[target_frames:]
                    pending_samples = rest if rest.shape[0] > 0 else None

                    rms_a = meter.process(chunk)
                    dbfs = dbfs_sine_ref(rms_a)
                    spl = (
                        None
                        if hid_waiting_first_read
                        else estimate_spl(
                            dbfs,
                            vol_state.volume_db,
                            cfg,
                            muted=effective_muted,
                            hw_vol_db=applied_hw_vol_db,
                            vmax_override=eff_vmax,
                        )
                    )
                    _ingest_block_level(dbfs, spl)

            now_mono = time.monotonic()
            if now_mono - last_audio_ts > 0.35 or effective_muted:
                ema_spl_lin = 0.0
                ema_dbfs_lin = 0.0
                current_dbfs_a = None
                current_spl_dba = None

            # 检测 WASAPI 独占播放（如 Spotify 独占模式绕过混音器时结合 SMTC + TP35 硬件音量估算）
            if cfg.exclusive_mode_detect:
                loopback_silent_s = (
                    (now_mono - last_non_silent_loopback_mono)
                    if last_non_silent_loopback_mono > 0.0
                    else (now_mono - engine_start_mono + 5.0)
                )
                ep_excl_locked, cb_stalled_s = self.capture.exclusive_metrics()
                excl_state = self.exclusive_detector.evaluate(
                    target_device_id=vol_state.device_id,
                    loopback_silent_for_s=loopback_silent_s,
                    loopback_callbacks_stalled_for_s=cb_stalled_s,
                    endpoint_exclusive_locked=ep_excl_locked,
                    base_exclusive_dbfs_a=cfg.exclusive_ref_dbfs_a,
                )
                if excl_state.should_probe_exclusive_lock:
                    self.capture.request_exclusive_probe()
                self.capture.set_yield_for_exclusive(excl_state.should_yield_loopback)
            else:
                excl_state = ExclusivePlaybackState()
                self.capture.set_yield_for_exclusive(False)

            excl_spl: Optional[float] = None
            if excl_state.playing and not hid_waiting_first_read and not hw_muted:
                # WASAPI 独占模式直通声卡，不受 Windows 系统主音量衰减影响 (vol_db=0.0)，仅由硬件衰减决定
                excl_spl = estimate_spl(
                    excl_state.estimated_dbfs_a,
                    0.0,
                    cfg,
                    muted=hw_muted,
                    hw_vol_db=applied_hw_vol_db,
                    vmax_override=eff_vmax,
                )
                if current_spl_dba is None and excl_spl is not None:
                    current_dbfs_a = excl_state.estimated_dbfs_a
                    current_spl_dba = excl_spl

            if now_mono - last_sec_tick >= 1.0:
                last_sec_tick += 1.0
                if now_mono - last_sec_tick > 2.0:
                    last_sec_tick = now_mono

                tick_seq += 1
                now_dt = datetime.now()
                today_str = now_dt.strftime("%Y-%m-%d")
                time_str = now_dt.strftime("%H:%M:%S")
                time_hm = now_dt.strftime("%H:%M")
                cur_hour = now_dt.hour

                if today_str != self._day.date_str:
                    self.logger.upsert_summary(self._day)
                    self._day = DayAccumulator(date_str=today_str)
                    self._prior_6day_niosh = self.logger.get_prior_6day_niosh_pct(today_str)
                    high_level_streak_s = 0
                    continuous_listen_s = 0
                    silence_streak_s = 0
                    window_1min.clear()

                while window_1min and (now_mono - window_1min[0][0]) > 60.0:
                    window_1min.popleft()

                leq_1s = duty_cycle_energy_average_db(sec_spl_values, sec_total_blocks)
                lmax_1s = max(sec_spl_values) if sec_spl_values else None
                dbfs_1s = duty_cycle_energy_average_db(sec_dbfs_values, sec_total_blocks)

                sec_spl_values.clear()
                sec_dbfs_values.clear()
                sec_total_blocks = 0

                used_exclusive_this_sec = False
                if leq_1s is None and excl_state.playing and excl_spl is not None and not hw_muted:
                    leq_1s = excl_spl
                    lmax_1s = excl_spl + 3.0
                    dbfs_1s = excl_state.estimated_dbfs_a
                    used_exclusive_this_sec = True

                active_this_sec = (
                    leq_1s is not None
                    and lmax_1s is not None
                    and dbfs_1s is not None
                    and leq_1s >= cfg.silence_threshold_db_spl
                )

                self._day.device_preset = eff_preset

                if active_this_sec:
                    assert leq_1s is not None and lmax_1s is not None and dbfs_1s is not None
                    silence_streak_s = 0
                    continuous_listen_s += 1
                    if continuous_listen_s > self._day.max_continuous_seconds:
                        self._day.max_continuous_seconds = continuous_listen_s

                    self._day.listening_seconds += 1
                    self._day.niosh_dose_pct += niosh_dose_increment_pct(leq_1s, 1.0)
                    self._day.leq_dba = combine_energy_db(
                        self._day.leq_dba,
                        float(self._day.listening_seconds - 1),
                        leq_1s,
                        1.0,
                    )
                    self._day.lmax_dba = (
                        lmax_1s
                        if self._day.lmax_dba is None
                        else max(self._day.lmax_dba, lmax_1s)
                    )
                    if leq_1s >= 80.0:
                        self._day.seconds_above_80 += 1
                    if leq_1s >= 85.0:
                        self._day.seconds_above_85 += 1
                    if leq_1s >= 90.0:
                        self._day.seconds_above_90 += 1
                    if leq_1s >= 100.0:
                        self._day.seconds_above_100 += 1

                    band_key = classify_spl_band(leq_1s)
                    self._day.bands[band_key] = self._day.bands.get(band_key, 0) + 1
                    if 0 <= cur_hour < 24:
                        self._day.hourly_seconds[cur_hour] += 1

                    window_1min.append((now_mono, leq_1s))
                    leq_1min = energy_average_db(val for _, val in window_1min)

                    if lmax_1s >= cfg.warn_level_db:
                        high_level_streak_s += 1
                    else:
                        high_level_streak_s = 0

                    logged_dev = (
                        f"{dev_display} [{excl_state.app_name} 独占]"
                        if used_exclusive_this_sec
                        else dev_display
                    )
                    logged_win_vol = 0.0 if used_exclusive_this_sec else vol_state.volume_db
                    logged_muted = hw_muted if used_exclusive_this_sec else effective_muted

                    self.logger.append_second_row(
                        date_str=today_str,
                        time_str=time_str,
                        device=logged_dev,
                        volume_db=logged_win_vol,
                        muted=logged_muted,
                        dbfs_a=dbfs_1s,
                        spl_leq_1s_dba=leq_1s,
                        spl_max_dba=lmax_1s,
                        leq_1min_dba=leq_1min,
                        niosh_dose_pct_today=self._day.niosh_dose_pct,
                        output_preset=eff_preset,
                        hw_volume_db=applied_hw_vol_db if hid_active else None,
                    )
                    self.cloud_client.record_active_second(
                        now_epoch=now_dt.timestamp(),
                        date_str=today_str,
                        time_hm=time_hm,
                        leq_1s=leq_1s,
                        lmax_1s=lmax_1s,
                        dbfs_1s=dbfs_1s,
                        hw_vol_db=applied_hw_vol_db if hid_active else None,
                        win_vol_db=logged_win_vol,
                        high_gain=effective_high_gain if hid_active else None,
                        output_preset=eff_preset,
                    )
                    last_leq_1s = leq_1s
                    last_lmax_1s = lmax_1s
                else:
                    high_level_streak_s = 0
                    silence_streak_s += 1
                    # 静音满 3 分钟视为摘下耳机休息，重置单次连续佩戴计时
                    if silence_streak_s >= 180:
                        continuous_listen_s = 0
                    last_leq_1s = None
                    last_lmax_1s = None
                    leq_1min = energy_average_db(val for _, val in window_1min)

                if hasattr(self.tp35_reader, "set_idle_mode"):
                    self.tp35_reader.set_idle_mode(silence_streak_s >= 15)

                if (now_mono - last_summary_flush) >= 60.0:
                    last_summary_flush = now_mono
                    self.logger.upsert_summary(self._day)
            else:
                leq_1min = energy_average_db(val for _, val in window_1min)

            who_pct = self.logger.compute_who_weekly_pct(
                self._day.niosh_dose_pct, self._prior_6day_niosh
            )

            warn_reasons = []
            if high_level_streak_s >= 5:
                warn_reasons.append(f"瞬时声压连续 ≥ {cfg.warn_level_db:.0f} dB(A)")
            if leq_1min is not None and leq_1min >= cfg.warn_leq_1min_db:
                warn_reasons.append(f"1 分钟均值 Leq ≥ {cfg.warn_leq_1min_db:.0f} dB(A)")
            if self._day.niosh_dose_pct >= 100.0:
                warn_reasons.append("今日 NIOSH 噪声剂量已超 100%")

            display_muted = hw_muted if excl_state.playing else effective_muted
            is_silent = (
                current_spl_dba is None
                or display_muted
                or current_spl_dba < cfg.silence_threshold_db_spl
            )

            shown_hw_vol = (
                applied_hw_vol_db
                if hid_active
                else (hid_state.hw_volume_db if hid_state.connected else None)
            )
            shown_high_gain = (
                effective_high_gain
                if hid_active
                else (hid_state.high_gain if hid_state.connected else None)
            )

            live_dict = {
                "audio_device": (
                    f"{dev_display} [{excl_state.app_name} 独占]"
                    if excl_state.playing
                    else dev_display
                ),
                "stream_active": stream_active or excl_state.playing,
                "exclusive_active": excl_state.playing,
                "exclusive_app": excl_state.app_name,
                "is_silent": is_silent,
                "muted": display_muted,
                "win_volume_db": (
                    0.0
                    if excl_state.playing
                    else (vol_state.volume_db if vol_state.available else None)
                ),
                "hw_hid_active": hid_active,
                "hw_hid_connected": hid_state.connected,
                "hw_volume_db": shown_hw_vol,
                "hw_high_gain": shown_high_gain,
                "hw_firmware": hid_state.firmware_version,
                "output_preset": eff_preset,
                "vmax_v": eff_vmax,
                "sens_db_per_v": cfg.sens_db_per_v,
                "impedance_ohm": cfg.impedance_ohm,
                "current_dbfs_a": current_dbfs_a,
                "current_spl_dba": current_spl_dba,
                "leq_1min_dba": leq_1min,
                "spl_max_1s_dba": last_lmax_1s,
                "continuous_listening_seconds": continuous_listen_s,
                "warn_active": bool(warn_reasons),
                "warn_reason": "；".join(warn_reasons),
            }
            self.cloud_client.update_snapshot_state(live_dict, self._day)

            snap = MonitorSnapshot(
                tick_seq=tick_seq,
                timestamp_str=datetime.now().strftime("%H:%M:%S"),
                date_str=self._day.date_str,
                stream_active=stream_active,
                stream_error=stream_err,
                device_name=dev_display,
                volume_available=vol_state.available,
                volume_db=vol_state.volume_db,
                muted=display_muted,
                is_silent=is_silent,
                current_dbfs_a=current_dbfs_a,
                current_spl_dba=current_spl_dba,
                spl_leq_1s_dba=last_leq_1s,
                spl_max_1s_dba=last_lmax_1s,
                leq_1min_dba=leq_1min,
                niosh_dose_pct_today=self._day.niosh_dose_pct,
                who_dose_pct_week=who_pct,
                listening_seconds_today=self._day.listening_seconds,
                continuous_listening_seconds=continuous_listen_s,
                today_leq_dba=self._day.leq_dba,
                today_lmax_dba=self._day.lmax_dba,
                warn_active=bool(warn_reasons),
                warn_reason="；".join(warn_reasons),
                dose_100_reached=self._day.niosh_dose_pct >= 100.0,
                output_preset=eff_preset,
                vmax_v=eff_vmax,
                hw_hid_connected=hid_state.connected,
                hw_hid_active=hid_active,
                hw_volume_db=shown_hw_vol,
                hw_high_gain=shown_high_gain,
                hw_gain_synced=gain_synced,
                hw_firmware=hid_state.firmware_version,
                exclusive_active=excl_state.playing,
                exclusive_app=excl_state.app_name,
                cloud_status=self.cloud_client.status(),
            )
            with self._lock:
                self._snapshot = snap
