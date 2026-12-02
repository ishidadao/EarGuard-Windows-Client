"""CSV 日志记录、每日汇总持久化与今日状态恢复模块。"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from typing import Dict, List, Optional

from .acoustics import who_dose_from_niosh_pct
from .config import PROJECT_ROOT

DEFAULT_LOGS_DIR = PROJECT_ROOT / "logs"

DAILY_CSV_HEADERS = [
    "time",
    "device",
    "volume_db",
    "hw_volume_db",
    "muted",
    "dbfs_A",
    "spl_leq_1s_dBA",
    "spl_max_dBA",
    "leq_1min_dBA",
    "niosh_dose_pct_today",
    "output_preset",
]

SUMMARY_CSV_HEADERS = [
    "date",
    "listening_minutes",
    "Leq_dBA",
    "Lmax",
    "niosh_dose_pct",
    "minutes_above_85",
    "minutes_above_100",
]


def default_spl_bands() -> Dict[str, int]:
    return {
        "lt60": 0,
        "b60_70": 0,
        "b70_75": 0,
        "b75_80": 0,
        "b80_85": 0,
        "b85_90": 0,
        "ge90": 0,
    }


def classify_spl_band(spl_dba: float) -> str:
    if spl_dba < 60.0:
        return "lt60"
    if spl_dba < 70.0:
        return "b60_70"
    if spl_dba < 75.0:
        return "b70_75"
    if spl_dba < 80.0:
        return "b75_80"
    if spl_dba < 85.0:
        return "b80_85"
    if spl_dba < 90.0:
        return "b85_90"
    return "ge90"


@dataclass
class DayAccumulator:
    date_str: str
    listening_seconds: int = 0
    leq_dba: Optional[float] = None
    lmax_dba: Optional[float] = None
    niosh_dose_pct: float = 0.0
    seconds_above_80: int = 0
    seconds_above_85: int = 0
    seconds_above_90: int = 0
    seconds_above_100: int = 0
    max_continuous_seconds: int = 0
    bands: Dict[str, int] = field(default_factory=default_spl_bands)
    hourly_seconds: List[int] = field(default_factory=lambda: [0] * 24)
    device_preset: str = ""


def _parse_optional_float(val: str) -> Optional[float]:
    txt = (val or "").strip()
    if not txt:
        return None
    try:
        return float(txt)
    except ValueError:
        return None


class EarGuardLogger:
    """管理每秒明细 CSV、每日汇总 summary.csv 与今日累计状态恢复。"""

    def __init__(self, logs_dir: Path = DEFAULT_LOGS_DIR) -> None:
        self.logs_dir = Path(logs_dir)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.summary_path = self.logs_dir / "summary.csv"
        self.state_path = self.logs_dir / "state_today.json"

    def daily_csv_path(self, date_str: str) -> Path:
        return self.logs_dir / f"{date_str}.csv"

    def load_or_init_day(self, date_str: str) -> DayAccumulator:
        """优先从 state_today.json 恢复今日累计数据，否则回退读取 summary.csv。"""
        if self.state_path.exists():
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("date") == date_str:
                    raw_bands = raw.get("bands")
                    bands = default_spl_bands()
                    if isinstance(raw_bands, dict):
                        for k in bands:
                            bands[k] = max(0, int(raw_bands.get(k, 0)))
                    raw_hourly = raw.get("hourly_seconds")
                    if isinstance(raw_hourly, list) and len(raw_hourly) == 24:
                        hourly = [max(0, int(x)) for x in raw_hourly]
                    else:
                        hourly = [0] * 24
                    return DayAccumulator(
                        date_str=date_str,
                        listening_seconds=max(0, int(raw.get("listening_seconds", 0))),
                        leq_dba=raw.get("leq_dba"),
                        lmax_dba=raw.get("lmax_dba"),
                        niosh_dose_pct=max(0.0, float(raw.get("niosh_dose_pct", 0.0))),
                        seconds_above_80=max(0, int(raw.get("seconds_above_80", 0))),
                        seconds_above_85=max(0, int(raw.get("seconds_above_85", 0))),
                        seconds_above_90=max(0, int(raw.get("seconds_above_90", 0))),
                        seconds_above_100=max(0, int(raw.get("seconds_above_100", 0))),
                        max_continuous_seconds=max(0, int(raw.get("max_continuous_seconds", 0))),
                        bands=bands,
                        hourly_seconds=hourly,
                        device_preset=str(raw.get("device_preset", "")),
                    )
            except Exception:
                pass

        rows = self._read_summary_rows()
        row = rows.get(date_str)
        if row is not None:
            try:
                listening_min = float(row.get("listening_minutes") or 0.0)
                min_85 = float(row.get("minutes_above_85") or 0.0)
                min_100 = float(row.get("minutes_above_100") or 0.0)
                return DayAccumulator(
                    date_str=date_str,
                    listening_seconds=max(0, int(round(listening_min * 60.0))),
                    leq_dba=_parse_optional_float(row.get("Leq_dBA", "")),
                    lmax_dba=_parse_optional_float(row.get("Lmax", "")),
                    niosh_dose_pct=max(0.0, float(row.get("niosh_dose_pct") or 0.0)),
                    seconds_above_85=max(0, int(round(min_85 * 60.0))),
                    seconds_above_100=max(0, int(round(min_100 * 60.0))),
                )
            except Exception:
                pass

        return DayAccumulator(date_str=date_str)

    def append_second_row(
        self,
        date_str: str,
        time_str: str,
        device: str,
        volume_db: float,
        muted: bool,
        dbfs_a: float,
        spl_leq_1s_dba: float,
        spl_max_dba: float,
        leq_1min_dba: Optional[float],
        niosh_dose_pct_today: float,
        output_preset: str,
        hw_volume_db: Optional[float] = None,
    ) -> None:
        """在有音频输出时向 logs/YYYY-MM-DD.csv 追加一行记录。"""
        path = self.daily_csv_path(date_str)
        write_header = not path.exists() or path.stat().st_size == 0
        with path.open("a", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            if write_header:
                writer.writerow(DAILY_CSV_HEADERS)
            writer.writerow(
                [
                    time_str,
                    device,
                    f"{volume_db:.2f}",
                    "" if hw_volume_db is None else f"{hw_volume_db:.2f}",
                    "1" if muted else "0",
                    f"{dbfs_a:.2f}",
                    f"{spl_leq_1s_dba:.2f}",
                    f"{spl_max_dba:.2f}",
                    "" if leq_1min_dba is None else f"{leq_1min_dba:.2f}",
                    f"{niosh_dose_pct_today:.4f}",
                    output_preset,
                ]
            )

    def save_state_today(self, acc: DayAccumulator) -> None:
        payload = {
            "date": acc.date_str,
            "listening_seconds": acc.listening_seconds,
            "leq_dba": acc.leq_dba,
            "lmax_dba": acc.lmax_dba,
            "niosh_dose_pct": acc.niosh_dose_pct,
            "seconds_above_80": acc.seconds_above_80,
            "seconds_above_85": acc.seconds_above_85,
            "seconds_above_90": acc.seconds_above_90,
            "seconds_above_100": acc.seconds_above_100,
            "max_continuous_seconds": acc.max_continuous_seconds,
            "bands": acc.bands,
            "hourly_seconds": acc.hourly_seconds,
            "device_preset": acc.device_preset,
        }
        self.state_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _read_summary_rows(self) -> Dict[str, Dict[str, str]]:
        if not self.summary_path.exists():
            return {}
        rows: Dict[str, Dict[str, str]] = {}
        try:
            with self.summary_path.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    d = (row.get("date") or "").strip()
                    if d:
                        rows[d] = row
        except Exception:
            return {}
        return rows

    def upsert_summary(self, acc: DayAccumulator) -> None:
        """更新或插入当日 summary.csv 汇总记录，并保存今日状态快照。"""
        self.save_state_today(acc)
        rows = self._read_summary_rows()
        rows[acc.date_str] = {
            "date": acc.date_str,
            "listening_minutes": f"{acc.listening_seconds / 60.0:.2f}",
            "Leq_dBA": "" if acc.leq_dba is None else f"{acc.leq_dba:.2f}",
            "Lmax": "" if acc.lmax_dba is None else f"{acc.lmax_dba:.2f}",
            "niosh_dose_pct": f"{acc.niosh_dose_pct:.4f}",
            "minutes_above_85": f"{acc.seconds_above_85 / 60.0:.2f}",
            "minutes_above_100": f"{acc.seconds_above_100 / 60.0:.2f}",
        }

        ordered_dates = sorted(rows.keys())
        with self.summary_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=SUMMARY_CSV_HEADERS)
            writer.writeheader()
            for d in ordered_dates:
                row = rows[d]
                writer.writerow({k: row.get(k, "") for k in SUMMARY_CSV_HEADERS})

    def get_prior_6day_niosh_pct(self, today_str: str) -> float:
        """读取今天之前 6 天在 summary.csv 中的 NIOSH 日剂量总和，用于计算 7 天 WHO 周剂量。"""
        try:
            today_dt = datetime.strptime(today_str, "%Y-%m-%d").date()
        except ValueError:
            today_dt = date.today()
        valid_dates = {
            (today_dt - timedelta(days=offset)).strftime("%Y-%m-%d")
            for offset in range(1, 7)
        }
        rows = self._read_summary_rows()
        total = 0.0
        for d in valid_dates:
            row = rows.get(d)
            if row:
                val = _parse_optional_float(row.get("niosh_dose_pct", ""))
                if val is not None:
                    total += max(0.0, val)
        return total

    def compute_who_weekly_pct(
        self, today_niosh_pct: float, prior_6day_niosh_pct: float
    ) -> float:
        """计算含今天在内的近 7 天 WHO 周剂量百分比 (80 dB(A) / 40h)。"""
        return who_dose_from_niosh_pct(max(0.0, today_niosh_pct) + max(0.0, prior_6day_niosh_pct))
