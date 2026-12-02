"""Windows Core Audio 纯只读峰值表采集与端点音量读取模块。

核心架构说明（彻底移除 PortAudio / pyaudiowpatch / IAudioClient 流初始化）：
1. 在 Windows 11 (特别是 24H2/Build 26300+) 上，通过 PortAudio 初始化 WDM-KS / WASAPI Loopback
   在系统现代待机唤醒或独占模式切换瞬间，存在触发 Windows Audiosrv/audiodg.exe 泄漏 RPC 终结点
   (0x800706CC: 终结点重复) 的风险，一旦触发会导致系统所有软件无法出声。
2. 本模块完全改用 Windows MMDevAPI 原生只读共享内存接口 `IAudioMeterInformation::GetPeakValue()`：
   - 不调用 `IAudioClient::Initialize`，不在 `audiodg.exe` 中注册任何音频流或 RPC 终结点；
   - 不加载 `PortAudio` / `WDM-KS` / `MME` 驱动枚举；
   - 从物理机制上 100% 杜绝“耳机无声”、“独占模式冲突”与“偶发音频卡顿”。
"""

from __future__ import annotations

import ctypes
from ctypes import POINTER, cast
from dataclasses import dataclass
import math
import queue
import sys
import threading
import time
from typing import Optional

import comtypes
from comtypes import CLSCTX_ALL
import numpy as np
from pycaw.constants import DEVICE_STATE, EDataFlow, ERole
from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume, IAudioMeterInformation

_THREAD_LOCAL = threading.local()

# 40ms 短窗峰值包络转音乐信号双耳 A-计权等效电平经验校准量 (dB)
_METER_MUSIC_A_OFFSET_DB = -2.5


def ensure_com_initialized() -> None:
    """在后台工作线程以 MTA (COINIT_MULTITHREADED=0) 初始化 COM。"""
    if not getattr(_THREAD_LOCAL, "com_initialized", False):
        if sys.platform == "win32":
            ctypes.windll.ole32.CoInitializeEx(None, 0)
        else:
            comtypes.CoInitialize()
        _THREAD_LOCAL.com_initialized = True


def _get_cached_enumerator():
    """在线程局部缓存 IMMDeviceEnumerator，避免重复创建 COM 实例。"""
    ensure_com_initialized()
    enum = getattr(_THREAD_LOCAL, "device_enumerator", None)
    if enum is None:
        enum = AudioUtilities.GetDeviceEnumerator()
        _THREAD_LOCAL.device_enumerator = enum
    return enum


@dataclass(frozen=True)
class VolumeState:
    available: bool
    device_id: str
    device_name: str
    volume_db: float
    muted: bool


@dataclass
class AudioBlock:
    samples: np.ndarray
    sample_rate: float
    channels: int
    device_name: str
    timestamp: float
    precomputed_dbfs_a: Optional[float] = None
    has_meter_mode: bool = False


def _extract_endpoint_volume(dev):
    """获取 IAudioEndpointVolume 接口。"""
    if hasattr(dev, "EndpointVolume"):
        return dev.EndpointVolume
    raw = getattr(dev, "_dev", dev)
    iface = raw.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(iface, POINTER(IAudioEndpointVolume))


def _extract_meter_information(dev):
    """获取纯只读共享内存峰值表接口 IAudioMeterInformation（不创建任何音频流）。"""
    raw = getattr(dev, "_dev", dev)
    iface = raw.Activate(IAudioMeterInformation._iid_, CLSCTX_ALL, None)
    return cast(iface, POINTER(IAudioMeterInformation))


def _fast_default_render_id() -> tuple[str, object]:
    """仅获取默认多媒体播放端点的 IMMDevice 与 ID 字符串，不触发 OpenPropertyStore。"""
    enum = _get_cached_enumerator()
    imm_dev = enum.GetDefaultAudioEndpoint(EDataFlow.eRender.value, ERole.eMultimedia.value)
    dev_id = str(imm_dev.GetId() or "")
    return dev_id, imm_dev


def _resolve_friendly_name(imm_dev) -> str:
    """仅在设备 ID 首次出现或发生切换时读取一次 FriendlyName。"""
    try:
        wrapped = AudioUtilities.CreateDevice(imm_dev)
        if wrapped is not None and getattr(wrapped, "FriendlyName", None):
            return str(wrapped.FriendlyName)
    except Exception:
        pass
    try:
        spk = AudioUtilities.GetSpeakers()
        if spk is not None and getattr(spk, "FriendlyName", None):
            return str(spk.FriendlyName)
    except Exception:
        pass
    return "默认播放设备"


def _find_target_render_device(device_name_filter: str = ""):
    """按关键词过滤查找活动播放端点。"""
    filt = (device_name_filter or "").strip().lower()
    if not filt:
        return AudioUtilities.GetSpeakers()

    devices = AudioUtilities.GetAllDevices(
        EDataFlow.eRender.value, DEVICE_STATE.ACTIVE.value
    )
    for dev in devices:
        name = getattr(dev, "FriendlyName", None) or ""
        if filt in name.lower():
            return dev
    return None


def is_any_other_render_device_playing(exclude_device_id: str) -> bool:
    """检查除目标耳机外的其它活动播放设备是否有声音输出（防止将外放误判为耳机独占）。"""
    if not exclude_device_id:
        return False
    ensure_com_initialized()
    try:
        devices = AudioUtilities.GetAllDevices(
            EDataFlow.eRender.value, DEVICE_STATE.ACTIVE.value
        )
        excl_low = exclude_device_id.lower()
        for dev in devices:
            did = str(getattr(dev, "id", "") or "").lower()
            if not did or did == excl_low:
                continue
            try:
                meter = _extract_meter_information(dev)
                if float(meter.GetPeakValue()) > 1e-4:
                    return True
            except Exception:
                continue
    except Exception:
        return False
    return False


class VolumeReader:
    """低开销读取播放端点主音量 (dB) 与静音状态。"""

    def __init__(
        self,
        device_check_interval_s: float = 5.0,
        level_poll_interval_s: float = 0.5,
    ) -> None:
        self._device_check_interval_s = max(1.0, float(device_check_interval_s))
        self._level_poll_interval_s = max(0.1, float(level_poll_interval_s))
        self._cached_filter: str = ""
        self._cached_id: str = ""
        self._cached_name: str = ""
        self._endpoint = None
        self._last_dev_check_ts: float = 0.0
        self._last_level_read_ts: float = 0.0
        self._last_state: Optional[VolumeState] = None

    def _invalidate(self) -> None:
        self._cached_id = ""
        self._cached_name = ""
        self._endpoint = None
        self._last_state = None

    def read(self, device_name_filter: str = "") -> VolumeState:
        filt = (device_name_filter or "").strip()
        now = time.monotonic()

        if filt != self._cached_filter:
            self._cached_filter = filt
            self._invalidate()
            self._last_dev_check_ts = 0.0
            self._last_level_read_ts = 0.0

        if (
            self._last_state is not None
            and self._endpoint is not None
            and (now - self._last_level_read_ts) < self._level_poll_interval_s
            and (now - self._last_dev_check_ts) < self._device_check_interval_s
        ):
            return self._last_state

        ensure_com_initialized()

        need_dev_check = (
            self._endpoint is None
            or (now - self._last_dev_check_ts) >= self._device_check_interval_s
        )
        if need_dev_check:
            self._last_dev_check_ts = now
            try:
                if not filt:
                    dev_id, imm_dev = _fast_default_render_id()
                    if not dev_id:
                        self._invalidate()
                        return VolumeState(False, "", "未检测到播放设备", 0.0, True)
                    if dev_id != self._cached_id or self._endpoint is None:
                        self._cached_name = _resolve_friendly_name(imm_dev)
                        self._endpoint = _extract_endpoint_volume(imm_dev)
                        self._cached_id = dev_id
                else:
                    dev = _find_target_render_device(filt)
                    if dev is None:
                        self._invalidate()
                        return VolumeState(False, "", "未检测到播放设备", 0.0, True)
                    dev_id = str(
                        getattr(dev, "id", None)
                        or (dev.GetId() if hasattr(dev, "GetId") else "")
                        or ""
                    )
                    if dev_id != self._cached_id or self._endpoint is None:
                        self._endpoint = _extract_endpoint_volume(dev)
                        self._cached_id = dev_id
                        self._cached_name = str(
                            getattr(dev, "FriendlyName", None) or "未知播放设备"
                        )
            except Exception:
                self._invalidate()
                return VolumeState(False, "", "未检测到播放设备", 0.0, True)

        try:
            vol_db = float(self._endpoint.GetMasterVolumeLevel())
            muted = bool(self._endpoint.GetMute())
            self._last_level_read_ts = now
            state = VolumeState(
                True, self._cached_id, self._cached_name, vol_db, muted
            )
            self._last_state = state
            return state
        except Exception:
            self._invalidate()
            return VolumeState(False, "", "未检测到播放设备", 0.0, True)


class LoopbackCapture:
    """基于纯只读 IAudioMeterInformation 的零侵入电平采集器（保持与原队列接口 100% 兼容）。"""

    def __init__(
        self,
        device_name_filter: str = "",
        queue_maxsize: int = 200,
    ) -> None:
        self._lock = threading.Lock()
        self._device_name_filter = (device_name_filter or "").strip()
        self.queue: queue.Queue[AudioBlock] = queue.Queue(maxsize=queue_maxsize)

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._active_device_name: str = ""
        self._sample_rate: float = 48000.0
        self._channels: int = 2
        self._stream_active: bool = False
        self._last_error: str = ""
        self._last_nonzero_mono: float = 0.0
        self._yield_for_exclusive: bool = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="AudioMeterCapture", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def set_device_filter(self, device_name_filter: str) -> None:
        filt = (device_name_filter or "").strip()
        with self._lock:
            changed = filt != self._device_name_filter
            self._device_name_filter = filt
        if changed:
            self._wake_event.set()

    def set_yield_for_exclusive(self, yield_flag: bool) -> None:
        with self._lock:
            self._yield_for_exclusive = bool(yield_flag)

    def request_exclusive_probe(self) -> None:
        pass

    def exclusive_metrics(self) -> tuple[bool, float]:
        now = time.monotonic()
        with self._lock:
            last_nz = self._last_nonzero_mono
        age = (now - last_nz) if last_nz > 0.0 else 999.0
        return False, max(0.0, age)

    def status(self) -> tuple[bool, str, float, int, str]:
        with self._lock:
            return (
                self._stream_active,
                self._active_device_name,
                self._sample_rate,
                self._channels,
                self._last_error,
            )

    def _set_status(
        self,
        active: bool,
        device_name: str = "",
        sample_rate: float = 48000.0,
        channels: int = 2,
        error: str = "",
    ) -> None:
        with self._lock:
            self._stream_active = active
            self._active_device_name = device_name
            self._sample_rate = sample_rate
            self._channels = channels
            self._last_error = error

    def _push_block(self, block: AudioBlock) -> None:
        try:
            self.queue.put_nowait(block)
        except queue.Full:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.queue.put_nowait(block)
            except queue.Full:
                pass

    def _run(self) -> None:
        ensure_com_initialized()
        meter = None
        current_id = ""
        current_name = ""
        current_filter = ""
        last_dev_check = 0.0
        sub_peaks_sq: list[float] = []
        empty_arr = np.empty((0, 2), dtype=np.float32)

        try:
            while not self._stop_event.is_set():
                now = time.monotonic()
                with self._lock:
                    desired_filter = self._device_name_filter

                if (
                    meter is None
                    or desired_filter != current_filter
                    or (now - last_dev_check) >= 5.0
                ):
                    last_dev_check = now
                    try:
                        if not desired_filter:
                            dev_id, imm_dev = _fast_default_render_id()
                            if not dev_id:
                                raise LookupError("未检测到默认播放设备")
                            if dev_id != current_id or meter is None:
                                current_name = _resolve_friendly_name(imm_dev)
                                meter = _extract_meter_information(imm_dev)
                                current_id = dev_id
                                current_filter = desired_filter
                                self._set_status(True, current_name, 48000.0, 2, "")
                        else:
                            dev = _find_target_render_device(desired_filter)
                            if dev is None:
                                raise LookupError("未找到匹配的播放设备")
                            dev_id = str(
                                getattr(dev, "id", None)
                                or (dev.GetId() if hasattr(dev, "GetId") else "")
                                or ""
                            )
                            if dev_id != current_id or meter is None:
                                current_name = str(
                                    getattr(dev, "FriendlyName", None) or "播放设备"
                                )
                                meter = _extract_meter_information(dev)
                                current_id = dev_id
                                current_filter = desired_filter
                                self._set_status(True, current_name, 48000.0, 2, "")
                    except Exception as exc:
                        meter = None
                        current_id = ""
                        current_name = ""
                        sub_peaks_sq.clear()
                        self._set_status(False, "", 48000.0, 2, str(exc))
                        self._wake_event.wait(2.5)
                        self._wake_event.clear()
                        continue

                try:
                    peak = max(0.0, float(meter.GetPeakValue()))
                    sub_peaks_sq.append(peak * peak)
                    if len(sub_peaks_sq) >= 4:
                        mean_sq = sum(sub_peaks_sq) / len(sub_peaks_sq)
                        sub_peaks_sq.clear()
                        if mean_sq >= 1e-12:
                            with self._lock:
                                self._last_nonzero_mono = now
                            dbfs_a = 10.0 * math.log10(mean_sq) + _METER_MUSIC_A_OFFSET_DB
                        else:
                            dbfs_a = None
                        self._push_block(
                            AudioBlock(
                                samples=empty_arr,
                                sample_rate=48000.0,
                                channels=2,
                                device_name=current_name,
                                timestamp=time.time(),
                                precomputed_dbfs_a=dbfs_a,
                                has_meter_mode=True,
                            )
                        )
                except Exception as exc:
                    meter = None
                    current_id = ""
                    sub_peaks_sq.clear()
                    self._set_status(False, current_name, 48000.0, 2, str(exc))
                    self._wake_event.wait(1.5)
                    self._wake_event.clear()
                    continue

                self._stop_event.wait(0.025)
        finally:
            self._set_status(False, "", 48000.0, 2, "")
