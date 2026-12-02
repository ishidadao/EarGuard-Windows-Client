"""声学计权、声压级估算与噪声剂量计算模块。"""

from __future__ import annotations

import math
from typing import Iterable, Optional

import numpy as np
from scipy.signal import bilinear_zpk, sosfilt, sosfreqz, zpk2sos

from .config import AppConfig

# IEC 61672-1 A-计权模拟滤波器极点频率 (Hz)
_A_F1 = 20.598997
_A_F2 = 107.65265
_A_F3 = 737.86223
_A_F4 = 12194.217

_WHO_FROM_NIOSH_FACTOR = (2.0 ** (5.0 / 3.0)) / 5.0


def a_weighting_sos(fs: float) -> np.ndarray:
    """构建在 1 kHz 处增益归一化为 1 的数字 A-计权 SOS 滤波器。"""
    if fs <= 2500.0:
        raise ValueError(f"采样率过低，无法构建 A-计权滤波器: {fs}")
    zeros = np.array([0.0, 0.0, 0.0, 0.0], dtype=np.float64)
    poles = -2.0 * np.pi * np.array(
        [_A_F1, _A_F1, _A_F2, _A_F3, _A_F4, _A_F4], dtype=np.float64
    )
    gain = (2.0 * np.pi * _A_F4) ** 2
    z_d, p_d, k_d = bilinear_zpk(zeros, poles, gain, fs)
    sos = zpk2sos(z_d, p_d, k_d)
    _, h = sosfreqz(sos, worN=[1000.0], fs=fs)
    mag_1k = float(np.abs(h[0]))
    if mag_1k <= 0:
        raise RuntimeError("A-计权滤波器在 1 kHz 处增益无效")
    sos[0, :3] /= mag_1k
    return sos


class AWeightedMeter:
    """保持滤波器状态的实时多声道 A-计权 RMS 测量器。"""

    def __init__(self, fs: float, channels: int = 2) -> None:
        self.fs = float(fs)
        self.channels = max(1, int(channels))
        self.sos = a_weighting_sos(self.fs)
        self._zi = np.zeros((self.sos.shape[0], 2, self.channels), dtype=np.float64)

    def reset(self, channels: Optional[int] = None) -> None:
        if channels is not None:
            self.channels = max(1, int(channels))
        self._zi = np.zeros((self.sos.shape[0], 2, self.channels), dtype=np.float64)

    def process(self, block: np.ndarray) -> float:
        """处理音频块 [frames, channels]，按 ITU-T H.870 返回双耳能量等效 A-计权 RMS。"""
        arr = np.asarray(block, dtype=np.float64)
        if arr.size == 0:
            return 0.0
        if arr.ndim == 1:
            arr = arr[:, np.newaxis]
        if arr.shape[0] == 0:
            return 0.0
        if arr.shape[1] != self.channels:
            self.reset(arr.shape[1])
        filtered, self._zi = sosfilt(self.sos, arr, axis=0, zi=self._zi)
        return float(np.sqrt(np.mean(filtered * filtered)))


def dbfs_sine_ref(rms: Optional[float]) -> Optional[float]:
    """将 RMS 转换为正弦波满量程参考的 dBFS；静音返回 None。"""
    if rms is None or rms < 1e-9:
        return None
    return float(20.0 * math.log10(rms * math.sqrt(2.0)))


def estimate_spl(
    dbfs: Optional[float],
    vol_db: float,
    cfg: AppConfig,
    muted: bool = False,
    hw_vol_db: float = 0.0,
    vmax_override: Optional[float] = None,
) -> Optional[float]:
    """根据数字 A-计权电平、系统音量、DAC 硬件音量与耳机参数估算耳内声压级 dB(A)。"""
    vmax = float(vmax_override) if vmax_override is not None else float(cfg.vmax_v)
    if muted or dbfs is None or vmax <= 0:
        return None
    applied_vol_db = 0.0 if cfg.loopback_post_volume else float(vol_db)
    return float(
        cfg.sens_db_per_v
        + 20.0 * math.log10(vmax)
        + dbfs
        + applied_vol_db
        + float(hw_vol_db)
        + cfg.iem_df_comp_db
        + cfg.calib_offset_db
    )


def energy_average_db(levels_db: Iterable[float]) -> Optional[float]:
    """计算一组分贝值的能量等效平均值 Leq。"""
    vals = [float(x) for x in levels_db]
    if not vals:
        return None
    arr = np.asarray(vals, dtype=np.float64)
    max_val = float(np.max(arr))
    # 平移指数避免极端大值溢出
    mean_lin = float(np.mean(np.power(10.0, (arr - max_val) / 10.0)))
    if mean_lin <= 0:
        return None
    return max_val + 10.0 * math.log10(mean_lin)


def duty_cycle_energy_average_db(
    active_levels_db: Iterable[float], total_blocks: int
) -> Optional[float]:
    """按 IEC 61672-1 完整时间窗占空比计算等效连续声级 Leq（静音块按 0 线性声能计入分母）。"""
    vals = [float(x) for x in active_levels_db]
    if not vals:
        return None
    denom = max(len(vals), int(total_blocks))
    arr = np.asarray(vals, dtype=np.float64)
    max_val = float(np.max(arr))
    sum_lin = float(np.sum(np.power(10.0, (arr - max_val) / 10.0)))
    if sum_lin <= 0:
        return None
    return max_val + 10.0 * math.log10(sum_lin / float(denom))


def combine_energy_db(leq_a: Optional[float], dur_a: float, leq_b: Optional[float], dur_b: float) -> Optional[float]:
    """按时长加权合并两段声压级的能量等效平均值 Leq。"""
    total = dur_a + dur_b
    if total <= 0:
        return None
    if leq_a is None or dur_a <= 0:
        return leq_b if (leq_b is not None and dur_b > 0) else None
    if leq_b is None or dur_b <= 0:
        return leq_a
    ref = max(leq_a, leq_b)
    energy = dur_a * (10.0 ** ((leq_a - ref) / 10.0)) + dur_b * (10.0 ** ((leq_b - ref) / 10.0))
    return ref + 10.0 * math.log10(energy / total)


def niosh_allowed_seconds(spl_dba: float) -> float:
    """NIOSH 标准 (85 dB(A) 基准，3 dB 交换率，每日 8 小时) 允许暴露秒数。"""
    return (8.0 * 3600.0) / (2.0 ** ((spl_dba - 85.0) / 3.0))


def niosh_dose_increment_pct(spl_dba: float, dt_seconds: float) -> float:
    """计算 dt_seconds 内增加的 NIOSH 日剂量百分比。"""
    if dt_seconds <= 0:
        return 0.0
    return 100.0 * dt_seconds / niosh_allowed_seconds(spl_dba)


def who_allowed_seconds(spl_dba: float) -> float:
    """WHO 安全聆听标准 (80 dB(A) 基准，3 dB 交换率，每周 40 小时) 允许暴露秒数。"""
    return (40.0 * 3600.0) / (2.0 ** ((spl_dba - 80.0) / 3.0))


def who_dose_increment_pct(spl_dba: float, dt_seconds: float) -> float:
    """计算 dt_seconds 内增加的 WHO 周剂量百分比。"""
    if dt_seconds <= 0:
        return 0.0
    return 100.0 * dt_seconds / who_allowed_seconds(spl_dba)


def who_dose_from_niosh_pct(niosh_pct: float) -> float:
    """同 3 dB 交换率下将 NIOSH 日剂量百分比换算为 WHO 周剂量百分比。"""
    return float(niosh_pct) * _WHO_FROM_NIOSH_FACTOR
