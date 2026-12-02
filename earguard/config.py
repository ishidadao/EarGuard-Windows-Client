"""配置管理与耳机/耳放参数预设。"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
import sys
from typing import Dict, Optional

if getattr(sys, "frozen", False):
    PROJECT_ROOT = Path(sys.executable).resolve().parent
else:
    PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"
DEFAULT_CLOUD_API_URL = ""

# EPZ TP35 Pro 输出电平预设 (0 dBFS 满量程 Vrms)
TP35_PRO_PRESETS: Dict[str, Optional[float]] = {
    "3.5mm 单端 低增益": 1.0,
    "3.5mm 单端 高增益": 2.0,
    "4.4mm 平衡 低增益": 2.0,
    "4.4mm 平衡 高增益": 4.0,
    "自定义": None,
}

# Tanchjim Kasier 默认参数
KASIER_SENS_DB_PER_V = 121.0
KASIER_IMPEDANCE_OHM = 16.0

# ISO 11904-2 / ITU-T H.870 入耳式耳塞 711 耦合腔 DRP 灵敏度转自由/扩散场等效 (-6.0 dB)
# 叠加日常硅胶耳套在真人耳道内的等效腔体容积与组织顺性相比刚性金属耦合腔修正 (-2.5 dB)
DEFAULT_IEM_DF_COMP_DB = -8.5


def db_per_mw_to_db_per_v(db_per_mw: float, impedance_ohm: float) -> float:
    """将灵敏度从 dB/mW 换算为 dB/Vrms。"""
    if impedance_ohm <= 0:
        raise ValueError("阻抗必须大于 0")
    return db_per_mw + 10.0 * math.log10(1000.0 / impedance_ohm)


def db_per_v_to_db_per_mw(db_per_v: float, impedance_ohm: float) -> float:
    """将灵敏度从 dB/Vrms 换算为 dB/mW。"""
    if impedance_ohm <= 0:
        raise ValueError("阻抗必须大于 0")
    return db_per_v - 10.0 * math.log10(1000.0 / impedance_ohm)


@dataclass
class AppConfig:
    output_preset: str = "3.5mm 单端 低增益"
    vmax_v: float = 1.0
    sens_db_per_v: float = KASIER_SENS_DB_PER_V
    impedance_ohm: float = KASIER_IMPEDANCE_OHM
    iem_df_comp_db: float = DEFAULT_IEM_DF_COMP_DB
    calib_offset_db: float = 0.0
    loopback_post_volume: bool = False
    tp35_hid_enabled: bool = True
    tp35_auto_gain: bool = True
    exclusive_mode_detect: bool = True
    exclusive_ref_dbfs_a: float = -16.5
    auto_start: bool = True
    close_to_tray: bool = True
    cloud_sync_enabled: bool = False
    cloud_api_url: str = DEFAULT_CLOUD_API_URL
    cloud_api_token: str = ""
    cloud_sync_interval_s: int = 30
    device_label: str = "TP35 Pro + Tanchjim Kasier"
    warn_level_db: float = 100.0
    warn_leq_1min_db: float = 85.0
    silence_threshold_db_spl: float = 40.0
    device_name_filter: str = ""
    first_run: bool = True

    def normalized(self) -> "AppConfig":
        """确保预设与数值在合理范围内。"""
        preset_v = TP35_PRO_PRESETS.get(self.output_preset)
        if preset_v is not None:
            self.vmax_v = preset_v
        elif self.output_preset not in TP35_PRO_PRESETS:
            self.output_preset = "自定义"
        self.vmax_v = max(0.01, float(self.vmax_v))
        self.impedance_ohm = max(1.0, float(self.impedance_ohm))
        self.sens_db_per_v = float(self.sens_db_per_v)
        self.iem_df_comp_db = float(self.iem_df_comp_db)
        self.calib_offset_db = float(self.calib_offset_db)
        self.loopback_post_volume = bool(self.loopback_post_volume)
        self.tp35_hid_enabled = bool(self.tp35_hid_enabled)
        self.tp35_auto_gain = bool(self.tp35_auto_gain)
        self.exclusive_mode_detect = bool(self.exclusive_mode_detect)
        self.exclusive_ref_dbfs_a = max(-45.0, min(0.0, float(self.exclusive_ref_dbfs_a)))
        self.auto_start = bool(self.auto_start)
        self.close_to_tray = bool(self.close_to_tray)
        self.cloud_sync_enabled = bool(self.cloud_sync_enabled)
        self.cloud_api_url = str(self.cloud_api_url or DEFAULT_CLOUD_API_URL).strip()
        self.cloud_api_token = str(self.cloud_api_token or "").strip()
        self.cloud_sync_interval_s = max(10, min(3600, int(self.cloud_sync_interval_s or 30)))
        self.device_label = str(self.device_label or "TP35 Pro + Tanchjim Kasier").strip()
        self.warn_level_db = float(self.warn_level_db)
        self.warn_leq_1min_db = float(self.warn_leq_1min_db)
        self.silence_threshold_db_spl = float(self.silence_threshold_db_spl)
        self.device_name_filter = str(self.device_name_filter or "").strip()
        self.first_run = bool(self.first_run)
        return self


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> AppConfig:
    """从 JSON 文件加载配置；不存在或损坏时回退到默认值。"""
    if not path.exists():
        return AppConfig().normalized()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return AppConfig().normalized()
        defaults = asdict(AppConfig())
        merged = {k: raw.get(k, v) for k, v in defaults.items()}
        return AppConfig(**merged).normalized()
    except Exception:
        return AppConfig().normalized()


def save_config(cfg: AppConfig, path: Path = DEFAULT_CONFIG_PATH) -> None:
    """将配置保存为 UTF-8 JSON 文件。"""
    cfg.normalized()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(asdict(cfg), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
