"""EPZ TP35 Pro (WalkPlay 方案) USB HID 硬件音量与增益只读读取模块。

实机探测验证结论 (VID=0x3302, PID=0x43E6, Report ID=0x4B, 只读方向=0x80):
- 命令 0x03 (GLOBAL_GAIN): bytes[3:7] 为有符号小端序 Q24.8/Q8.8 定点分贝值 (raw / 256.0 dB)，
  实体音量键每按 1 格变化 153 (~0.598 dB ≈ 0.6 dB/格)。
- 命令 0x19 (GAIN_MODE): byte[3] 为硬件增益档位，0x00 = 低增益，0x01 = 高增益。
- 命令 0x0C (VERSION): bytes[3:6] 为 ASCII 固件版本号 (如 '1.5')。

安全保证: 本模块仅发送方向字节为 0x80 的只读查询包，绝不向设备写入任何寄存器。
"""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Optional, Sequence

try:
    import hid  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    hid = None

VENDOR_ID_WALKPLAY = 0x3302
PRODUCT_ID_TP35_PRO = 0x43E6

REPORT_ID = 0x4B
READ_DIR = 0x80

CMD_GLOBAL_GAIN = 0x03
CMD_VERSION = 0x0C
CMD_GAIN_MODE = 0x19

REPORT_LEN = 65  # 1 byte Report ID (0x4B) + 64 bytes payload
HW_MUTE_FLOOR_DB = -95.0


@dataclass(frozen=True)
class TP35HidState:
    connected: bool = False
    product_name: str = ""
    firmware_version: str = ""
    hw_volume_db: float = 0.0
    raw_0x03: int = 0
    high_gain: Optional[bool] = None
    hw_muted: bool = False
    last_error: str = ""


def _strip_report_id(packet: Sequence[int] | bytes) -> bytes:
    raw = bytes(packet)
    if raw and raw[0] == REPORT_ID:
        return raw[1:]
    return raw


def decode_tp35_volume_db(packet: Sequence[int] | bytes) -> Optional[tuple[float, int]]:
    """解析命令 0x03 响应包，返回 (hw_volume_db, raw_q8_8)。"""
    payload = _strip_report_id(packet)
    if len(payload) < 5 or payload[0] != READ_DIR or payload[1] != CMD_GLOBAL_GAIN:
        return None

    # TP35 Pro 固件在 bytes[3:7] 返回 32 位有符号小端 Q24.8 值（高 16 位符号扩展为 FF FF 或 00 00）
    if len(payload) >= 7 and payload[5] == payload[6] and payload[5] in (0x00, 0xFF):
        raw = int.from_bytes(payload[3:7], byteorder="little", signed=True)
    else:
        raw = int.from_bytes(payload[3:5], byteorder="little", signed=True)

    vol_db = float(raw) / 256.0
    # 合理范围保护：WalkPlay 硬件衰减通常在 [-128 dB, +12 dB]
    if not (-130.0 <= vol_db <= 24.0):
        return None
    return vol_db, raw


def decode_tp35_high_gain(packet: Sequence[int] | bytes) -> Optional[bool]:
    """解析命令 0x19 响应包，返回是否处于高增益模式 (False=低增益, True=高增益)。"""
    payload = _strip_report_id(packet)
    if len(payload) < 4 or payload[0] != READ_DIR or payload[1] != CMD_GAIN_MODE:
        return None
    val = payload[3]
    if val in (0, 1):
        return bool(val == 1)
    return None


def decode_tp35_version(packet: Sequence[int] | bytes) -> str:
    """解析命令 0x0C 响应包中的 ASCII 固件版本号。"""
    payload = _strip_report_id(packet)
    if len(payload) < 6 or payload[0] != READ_DIR or payload[1] != CMD_VERSION:
        return ""
    chars = []
    for b in payload[3:10]:
        if b == 0:
            break
        if 32 <= b <= 126:
            chars.append(chr(b))
    return "".join(chars).strip()


def is_tp35_device_name(device_name: str) -> bool:
    """判断当前音频播放端点名称是否对应 TP35 Pro。"""
    low = (device_name or "").lower()
    return "tp35" in low or "walkplay" in low


def resolve_effective_preset_and_vmax(
    configured_preset: str,
    configured_vmax: float,
    auto_gain_enabled: bool,
    high_gain: Optional[bool],
) -> tuple[str, float, bool]:
    """结合配置的耳机插口 (3.5mm/4.4mm) 与 HID 实时高低增益，计算实际生效档位与 Vmax。

    返回: (effective_preset, effective_vmax, gain_synced_by_hid)
    """
    if not auto_gain_enabled or high_gain is None:
        return configured_preset, configured_vmax, False

    if "4.4mm" in configured_preset:
        if high_gain:
            return "4.4mm 平衡 高增益", 4.0, True
        return "4.4mm 平衡 低增益", 2.0, True

    if "3.5mm" in configured_preset:
        if high_gain:
            return "3.5mm 单端 高增益", 2.0, True
        return "3.5mm 单端 低增益", 1.0, True

    # 自定义档位不覆盖用户手动输入的电压
    return configured_preset, configured_vmax, False


def _build_readonly_Packet(cmd: int) -> list[int]:
    """构造严格只读的 65 字节 WalkPlay HID 查询包。"""
    direction = READ_DIR
    if direction != 0x80:  # pragma: no cover
        raise ValueError("安全拦截：禁止发送非只读 HID 数据包")
    if not (0 <= cmd <= 0xFF):
        raise ValueError(f"无效的命令字节: {cmd}")
    pkt = [REPORT_ID, direction, cmd, 0x00]
    pkt.extend([0x00] * (REPORT_LEN - len(pkt)))
    return pkt


class TP35HidReader:
    """后台线程定时只读轮询 TP35 Pro 的硬件音量 (0x03) 与增益状态 (0x19)。"""

    def __init__(
        self,
        enabled: bool = True,
        poll_interval_s: float = 2.0,
        idle_poll_interval_s: float = 4.5,
        reconnect_interval_s: float = 3.0,
    ) -> None:
        self._lock = threading.Lock()
        self._enabled = bool(enabled)
        self._idle_mode = False
        self._poll_interval_s = max(0.3, float(poll_interval_s))
        self._idle_poll_interval_s = max(self._poll_interval_s, float(idle_poll_interval_s))
        self._reconnect_interval_s = max(1.0, float(reconnect_interval_s))

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state = TP35HidState()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="TP35HidReader", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def set_enabled(self, enabled: bool) -> None:
        flag = bool(enabled)
        with self._lock:
            changed = flag != self._enabled
            self._enabled = flag
        if changed:
            self._wake_event.set()

    def set_idle_mode(self, idle: bool) -> None:
        """静音待机时进一步拉长 HID 查询间隔，播放恢复时立即唤醒切回常规间隔。"""
        flag = bool(idle)
        with self._lock:
            was_idle = self._idle_mode
            self._idle_mode = flag
        if was_idle and not flag:
            self._wake_event.set()

    def state(self) -> TP35HidState:
        with self._lock:
            return self._state

    def _set_state(self, new_state: TP35HidState) -> None:
        with self._lock:
            self._state = new_state

    @staticmethod
    def _find_candidate_Hid_infos() -> list[dict]:
        if hid is None:
            return []
        try:
            all_devs = hid.enumerate(VENDOR_ID_WALKPLAY, 0) or []
        except Exception:
            return []
        # 优先匹配 PID=0x43E6 (TP35 Pro) 且 interface_number=0 的控制接口
        def _sort_key(d: dict) -> tuple[int, int]:
            is_tp35 = 0 if d.get("product_id") == PRODUCT_ID_TP35_PRO else 1
            iface_pref = 0 if d.get("interface_number") == 0 else 1
            return (is_tp35, iface_pref)

        return sorted(all_devs, key=_sort_key)

    @staticmethod
    def _drain_initial(dev) -> None:
        """首次打开控制接口后快速排空可能残留的旧响应包（轮询期间不再反复切换 nonblocking）。"""
        try:
            for _ in range(4):
                raw = dev.read(REPORT_LEN, 5)
                if not raw:
                    break
        except Exception:
            pass

    @staticmethod
    def _query_command(dev, cmd: int, timeout_s: float = 0.22) -> Optional[bytes]:
        pkt = _build_readonly_Packet(cmd)
        written = dev.write(pkt)
        if written < 0:
            raise OSError("HID write 返回错误")

        wait_ms = max(60, int(round(timeout_s * 1000.0)))
        deadline = time.monotonic() + timeout_s + 0.05
        for _ in range(4):
            if time.monotonic() >= deadline:
                break
            raw = dev.read(REPORT_LEN, wait_ms)
            if not raw:
                break
            payload = _strip_report_id(raw)
            if len(payload) >= 4 and payload[0] == READ_DIR and payload[1] == cmd:
                return payload
            # 若读到上一条查询延迟到达的其它命令包，则短超时继续读取目标包
            wait_ms = 60
        return None

    @staticmethod
    def _safe_close(dev) -> None:
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass

    def _open_control_device(self) -> tuple[Optional[object], str, str, str]:
        """打开并验证响应 0x0C 版本查询的 TP35 Pro HID 接口。"""
        if hid is None:
            return None, "", "", "未安装 hidapi"

        infos = self._find_candidate_Hid_infos()
        if not infos:
            return None, "", "", ""

        last_err = ""
        for info in infos:
            path = info.get("path")
            if not path:
                continue
            dev = None
            try:
                dev = hid.device()
                dev.open_path(path)
                dev.set_nonblocking(0)
                self._drain_initial(dev)
                ver_resp = self._query_command(dev, CMD_VERSION, timeout_s=0.22)
                if ver_resp is not None:
                    fw = decode_tp35_version(ver_resp)
                    pname = str(info.get("product_string") or "TP35 Pro").strip()
                    return dev, pname, fw, ""
                self._safe_close(dev)
            except Exception as exc:
                last_err = str(exc)
                self._safe_close(dev)

        return None, "", "", last_err

    def _run(self) -> None:
        dev = None
        pname = ""
        fw = ""
        consecutive_failures = 0
        poll_cycle = 0

        try:
            while not self._stop_event.is_set():
                with self._lock:
                    enabled = self._enabled

                if not enabled:
                    if dev is not None:
                        self._safe_close(dev)
                        dev = None
                    consecutive_failures = 0
                    poll_cycle = 0
                    self._set_state(TP35HidState(connected=False))
                    self._wake_event.wait(0.5)
                    self._wake_event.clear()
                    continue

                if dev is None:
                    dev, pname, fw, err = self._open_control_device()
                    if dev is None:
                        prev = self.state()
                        self._set_state(
                            TP35HidState(
                                connected=False,
                                hw_volume_db=prev.hw_volume_db,
                                raw_0x03=prev.raw_0x03,
                                high_gain=prev.high_gain,
                                hw_muted=prev.hw_muted,
                                last_error=err,
                            )
                        )
                        self._wake_event.wait(self._reconnect_interval_s)
                        self._wake_event.clear()
                        continue
                    consecutive_failures = 0
                    poll_cycle = 0

                try:
                    resp_vol = self._query_command(dev, CMD_GLOBAL_GAIN, timeout_s=0.22)
                    if resp_vol is None:
                        raise TimeoutError("读取 TP35 Pro 硬件音量超时")

                    decoded_vol = decode_tp35_volume_db(resp_vol)
                    if decoded_vol is None:
                        raise ValueError("TP35 Pro 0x03 响应格式异常")

                    vol_db, raw_0x03 = decoded_vol

                    # 首次连接或每 6 个轮询周期 (~12s) 同步一次高低增益，最小化对 96kHz USB 音频的 MCU 中断干扰
                    prev_gain = self.state().high_gain
                    if prev_gain is None or (poll_cycle % 6 == 0):
                        resp_gain = self._query_command(dev, CMD_GAIN_MODE, timeout_s=0.20)
                        high_gain = (
                            decode_tp35_high_gain(resp_gain)
                            if resp_gain is not None
                            else prev_gain
                        )
                    else:
                        high_gain = prev_gain

                    poll_cycle += 1
                    consecutive_failures = 0
                    hw_muted = vol_db <= HW_MUTE_FLOOR_DB

                    self._set_state(
                        TP35HidState(
                            connected=True,
                            product_name=pname or "TP35 Pro",
                            firmware_version=fw,
                            hw_volume_db=vol_db,
                            raw_0x03=raw_0x03,
                            high_gain=high_gain,
                            hw_muted=hw_muted,
                            last_error="",
                        )
                    )
                except Exception as exc:
                    consecutive_failures += 1
                    prev = self.state()
                    # 单次或偶发超时保持上一次有效衰减值，绝不立刻置为未连接以免触发 +30dB 假尖峰
                    if consecutive_failures < 6 and prev.connected:
                        self._set_state(
                            TP35HidState(
                                connected=True,
                                product_name=prev.product_name,
                                firmware_version=prev.firmware_version,
                                hw_volume_db=prev.hw_volume_db,
                                raw_0x03=prev.raw_0x03,
                                high_gain=prev.high_gain,
                                hw_muted=prev.hw_muted,
                                last_error=str(exc),
                            )
                        )
                        self._wake_event.wait(0.15)
                        self._wake_event.clear()
                        continue

                    self._safe_close(dev)
                    dev = None
                    consecutive_failures = 0
                    self._set_state(
                        TP35HidState(
                            connected=False,
                            hw_volume_db=prev.hw_volume_db,
                            raw_0x03=prev.raw_0x03,
                            high_gain=prev.high_gain,
                            hw_muted=prev.hw_muted,
                            last_error=str(exc),
                        )
                    )
                    self._wake_event.wait(self._reconnect_interval_s)
                    self._wake_event.clear()
                    continue

                with self._lock:
                    sleep_s = (
                        self._idle_poll_interval_s
                        if self._idle_mode
                        else self._poll_interval_s
                    )
                self._wake_event.wait(sleep_s)
                self._wake_event.clear()
        finally:
            self._safe_close(dev)
            self._set_state(TP35HidState(connected=False))
