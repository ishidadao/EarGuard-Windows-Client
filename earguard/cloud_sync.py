"""EarGuard 云端工作台定时同步模块（HTTPS Bearer Token + 离线重试队列）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
import socket
import threading
import time
from typing import Dict, List, Optional
import urllib.error
import urllib.request

from .acoustics import combine_energy_db, who_dose_from_niosh_pct
from .config import AppConfig
from .logger import DayAccumulator


@dataclass(frozen=True)
class CloudSyncStatus:
    enabled: bool = False
    configured: bool = False
    last_sync_ok: Optional[bool] = None
    last_sync_time_str: str = ""
    pending_minutes: int = 0
    last_error: str = ""


@dataclass
class _MinuteBucket:
    ts_minute: int
    date: str
    time_hm: str
    listening_sec: int = 0
    leq_dba: Optional[float] = None
    lmax_dba: Optional[float] = None
    dbfs_a: Optional[float] = None
    hw_volume_db: Optional[float] = None
    win_volume_db: Optional[float] = None
    high_gain: Optional[bool] = None
    output_preset: str = ""

    def add_second(
        self,
        leq_1s: float,
        lmax_1s: float,
        dbfs_1s: float,
        hw_vol_db: Optional[float],
        win_vol_db: float,
        high_gain: Optional[bool],
        output_preset: str,
    ) -> None:
        prev_sec = float(self.listening_sec)
        self.leq_dba = combine_energy_db(self.leq_dba, prev_sec, leq_1s, 1.0)
        self.dbfs_a = combine_energy_db(self.dbfs_a, prev_sec, dbfs_1s, 1.0)
        self.lmax_dba = lmax_1s if self.lmax_dba is None else max(self.lmax_dba, lmax_1s)
        self.listening_sec += 1
        self.hw_volume_db = hw_vol_db
        self.win_volume_db = win_vol_db
        self.high_gain = high_gain
        self.output_preset = output_preset

    def to_dict(self) -> dict:
        return {
            "ts_minute": self.ts_minute,
            "date": self.date,
            "time_hm": self.time_hm,
            "listening_sec": self.listening_sec,
            "leq_dba": None if self.leq_dba is None else round(self.leq_dba, 2),
            "lmax_dba": None if self.lmax_dba is None else round(self.lmax_dba, 2),
            "dbfs_a": None if self.dbfs_a is None else round(self.dbfs_a, 2),
            "hw_volume_db": None if self.hw_volume_db is None else round(self.hw_volume_db, 2),
            "win_volume_db": None if self.win_volume_db is None else round(self.win_volume_db, 2),
            "high_gain": self.high_gain,
            "output_preset": self.output_preset,
        }


def _post_json_with_fallback(url: str, token: str, payload: dict, timeout_s: float = 8.0) -> dict:
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Bearer {token}",
        "User-Agent": "EarGuard-Desktop/2.0",
    }

    # 优先直连（绕过本机代理避免偶发 TLS 握手中断），若直连网络不通再回退系统代理
    openers = [
        urllib.request.build_opener(urllib.request.ProxyHandler({})),
        urllib.request.build_opener(),
    ]
    last_exc: Optional[Exception] = None
    for idx, opener in enumerate(openers):
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {"ok": True}
        except urllib.error.HTTPError as http_err:
            # HTTP 4xx/5xx 说明已到达服务端，无需换代理重试
            err_txt = http_err.read().decode("utf-8", errors="replace")
            try:
                msg = json.loads(err_txt).get("error") or f"HTTP {http_err.code}"
            except Exception:
                msg = f"HTTP {http_err.code}"
            raise RuntimeError(str(msg)) from http_err
        except Exception as exc:
            last_exc = exc
            if idx == len(openers) - 1:
                break
    raise RuntimeError(f"连接失败: {last_exc}")


class CloudSyncClient:
    """后台云端上报客户端：聚合分钟样本并按设定间隔推送至 Solid 2 控制台。"""

    def __init__(self, cfg: AppConfig, logs_dir: Path) -> None:
        self._lock = threading.Lock()
        self._cfg = AppConfig(**cfg.__dict__)
        self._pending_path = Path(logs_dir) / "pending_cloud_samples.json"
        self._client_id = f"pc-{socket.gethostname().lower()[:32]}"

        self._completed_buckets: Dict[int, dict] = self._load_pending()
        self._current_bucket: Optional[_MinuteBucket] = None
        self._latest_live: dict = {}
        self._latest_day: Optional[dict] = None

        self._status = self._make_status()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _make_status(
        self,
        last_ok: Optional[bool] = None,
        last_time: str = "",
        last_err: str = "",
    ) -> CloudSyncStatus:
        configured = bool(self._cfg.cloud_api_url and self._cfg.cloud_api_token)
        pending_cnt = len(self._completed_buckets) + (1 if self._current_bucket else 0)
        return CloudSyncStatus(
            enabled=bool(self._cfg.cloud_sync_enabled),
            configured=configured,
            last_sync_ok=last_ok,
            last_sync_time_str=last_time,
            pending_minutes=pending_cnt,
            last_error=last_err,
        )

    def _load_pending(self) -> Dict[int, dict]:
        if not self._pending_path.exists():
            return {}
        try:
            raw = json.loads(self._pending_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                out: Dict[int, dict] = {}
                for item in raw[-720:]:
                    if isinstance(item, dict) and "ts_minute" in item:
                        out[int(item["ts_minute"])] = item
                return out
        except Exception:
            pass
        return {}

    def _save_pending_locked(self) -> None:
        try:
            items = [self._completed_buckets[k] for k in sorted(self._completed_buckets.keys())[-720:]]
            self._pending_path.parent.mkdir(parents=True, exist_ok=True)
            self._pending_path.write_text(
                json.dumps(items, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass

    def status(self) -> CloudSyncStatus:
        with self._lock:
            return self._status

    def update_config(self, new_cfg: AppConfig) -> None:
        with self._lock:
            self._cfg = AppConfig(**new_cfg.__dict__)
            self._status = CloudSyncStatus(
                enabled=bool(self._cfg.cloud_sync_enabled),
                configured=bool(self._cfg.cloud_api_url and self._cfg.cloud_api_token),
                last_sync_ok=self._status.last_sync_ok,
                last_sync_time_str=self._status.last_sync_time_str,
                pending_minutes=len(self._completed_buckets) + (1 if self._current_bucket else 0),
                last_error=self._status.last_error,
            )
        self._wake_event.set()

    def record_active_second(
        self,
        now_epoch: float,
        date_str: str,
        time_hm: str,
        leq_1s: float,
        lmax_1s: float,
        dbfs_1s: float,
        hw_vol_db: Optional[float],
        win_vol_db: float,
        high_gain: Optional[bool],
        output_preset: str,
    ) -> None:
        ts_min = int(now_epoch // 60)
        with self._lock:
            if self._current_bucket is not None and self._current_bucket.ts_minute != ts_min:
                self._completed_buckets[self._current_bucket.ts_minute] = (
                    self._current_bucket.to_dict()
                )
                if len(self._completed_buckets) > 720:
                    oldest = sorted(self._completed_buckets.keys())[:-720]
                    for k in oldest:
                        self._completed_buckets.pop(k, None)
                self._save_pending_locked()
                self._current_bucket = None

            if self._current_bucket is None:
                self._current_bucket = _MinuteBucket(
                    ts_minute=ts_min, date=date_str, time_hm=time_hm
                )

            self._current_bucket.add_second(
                leq_1s=leq_1s,
                lmax_1s=lmax_1s,
                dbfs_1s=dbfs_1s,
                hw_vol_db=hw_vol_db,
                win_vol_db=win_vol_db,
                high_gain=high_gain,
                output_preset=output_preset,
            )

    def update_snapshot_state(
        self,
        live_dict: dict,
        day_acc: DayAccumulator,
    ) -> None:
        day_payload = {
            "date": day_acc.date_str,
            "listening_seconds": day_acc.listening_seconds,
            "leq_dba": None if day_acc.leq_dba is None else round(day_acc.leq_dba, 2),
            "lmax_dba": None if day_acc.lmax_dba is None else round(day_acc.lmax_dba, 2),
            "niosh_dose_pct": round(day_acc.niosh_dose_pct, 4),
            "who_dose_pct": round(who_dose_from_niosh_pct(day_acc.niosh_dose_pct), 4),
            "seconds_above_80": day_acc.seconds_above_80,
            "seconds_above_85": day_acc.seconds_above_85,
            "seconds_above_90": day_acc.seconds_above_90,
            "seconds_above_100": day_acc.seconds_above_100,
            "max_continuous_seconds": day_acc.max_continuous_seconds,
            "bands": dict(day_acc.bands),
            "hourly_seconds": list(day_acc.hourly_seconds),
            "device_preset": day_acc.device_preset,
        }
        with self._lock:
            self._latest_live = dict(live_dict)
            self._latest_day = day_payload

    def trigger_now(self) -> None:
        self._wake_event.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="EarGuardCloudSync", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        # 退出前尝试最后一次快速上报（标记静音离线前的完整累计数据）
        self.flush_once(timeout_s=2.5)

    def flush_once(self, timeout_s: float = 8.0) -> bool:
        with self._lock:
            cfg = AppConfig(**self._cfg.__dict__)
            if not cfg.cloud_sync_enabled or not cfg.cloud_api_url or not cfg.cloud_api_token:
                self._status = self._make_status(
                    last_ok=self._status.last_sync_ok,
                    last_time=self._status.last_sync_time_str,
                    last_err=self._status.last_error,
                )
                return False

            sent_completed_keys = sorted(self._completed_buckets.keys())[:240]
            samples_to_send: List[dict] = [self._completed_buckets[k] for k in sent_completed_keys]
            if self._current_bucket is not None and self._current_bucket.listening_sec > 0:
                samples_to_send.append(self._current_bucket.to_dict())

            payload = {
                "client_id": self._client_id,
                "device_label": cfg.device_label,
                "reported_at": datetime.now().isoformat(timespec="seconds"),
                "live": dict(self._latest_live) if self._latest_live else None,
                "day_summary": dict(self._latest_day) if self._latest_day else None,
                "samples": samples_to_send,
            }

        try:
            _post_json_with_fallback(
                cfg.cloud_api_url, cfg.cloud_api_token, payload, timeout_s=timeout_s
            )
            now_str = datetime.now().strftime("%H:%M:%S")
            with self._lock:
                for k in sent_completed_keys:
                    self._completed_buckets.pop(k, None)
                self._save_pending_locked()
                self._status = self._make_status(
                    last_ok=True, last_time=now_str, last_err=""
                )
            return True
        except Exception as exc:
            with self._lock:
                self._status = self._make_status(
                    last_ok=False,
                    last_time=self._status.last_sync_time_str,
                    last_err=str(exc)[:120],
                )
            return False

    def _run(self) -> None:
        # 启动后等待 2 秒拿到首个完整硬件快照即做首次上报
        self._wake_event.wait(2.0)
        self._wake_event.clear()

        while not self._stop_event.is_set():
            self.flush_once(timeout_s=8.0)
            with self._lock:
                interval = max(10, int(self._cfg.cloud_sync_interval_s))
            self._wake_event.wait(float(interval))
            self._wake_event.clear()
