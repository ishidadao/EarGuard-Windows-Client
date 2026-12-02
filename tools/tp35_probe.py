"""EPZ TP35 Pro 只读 HID 与 Windows DeviceTopology 硬件音量探测工具。

安全原则：
1. 本工具严格只读，绝不发送任何首字节不是 0x80 的 HID 写入/修改命令。
2. 在 Windows Core Audio DeviceTopology 中绝不调用任何 Set* / Connect / Disconnect 方法。
"""

from __future__ import annotations

import argparse
from ctypes import POINTER, byref, c_float, HRESULT
from ctypes.wintypes import BOOL, DWORD, LPWSTR, UINT
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

import comtypes
from comtypes import CLSCTX_ALL, COMMETHOD, GUID, IUnknown
import hid
from pycaw.constants import DEVICE_STATE, EDataFlow
from pycaw.pycaw import AudioUtilities

VENDOR_ID_WALKPLAY = 0x3302
PRODUCT_ID_TP35_PRO = 0x43E6

REPORT_ID = 0x4B
READ_DIR = 0x80

KNOWN_READ_COMMANDS: Dict[int, str] = {
    0x02: "MIC_GAIN",
    0x03: "GLOBAL_GAIN",
    0x09: "PEQ_VALUES/SLOT",
    0x0C: "VERSION",
    0x0E: "READ_VERSION_ALT",
    0x0F: "GET_SLOT",
    0x11: "DAC_FILTER",
    0x16: "DAC_BALANCE",
    0x19: "FILTER_OUTPUT_GAIN",
    0x1B: "DENOISE",
    0x1D: "DAC_WORK_MODE",
    0x25: "SOUND_SOURCE_ANGLE",
}

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = PROJECT_ROOT / "tools"


# ---------------------------------------------------------------------------
# DeviceTopology COM 接口定义（严格按 Windows devicetopology.h vtable 顺序）
# ---------------------------------------------------------------------------

class IDeviceTopology(IUnknown):
    _iid_ = GUID("{2A07407E-6497-4A18-9787-32F79BD0D98F}")


class IConnector(IUnknown):
    _iid_ = GUID("{9C2C4058-23F5-41DE-877A-DF3AF236A09E}")


class IPart(IUnknown):
    _iid_ = GUID("{AE2DE0E4-5BCA-4F2D-AA46-5D13F8FDB3A9}")


class IPartsList(IUnknown):
    _iid_ = GUID("{6DAA848C-5EB0-45CC-AEA5-998A2CDA1FFB}")


class IAudioVolumeLevel(IUnknown):
    _iid_ = GUID("{7FB7B48F-531D-44A2-BCB3-5AD5A134B3DC}")
    _methods_ = (
        COMMETHOD([], HRESULT, "GetChannelCount", (["out"], POINTER(UINT), "pcChannels")),
        COMMETHOD(
            [],
            HRESULT,
            "GetLevelRange",
            (["in"], UINT, "nChannel"),
            (["out"], POINTER(c_float), "pfMinLevelDB"),
            (["out"], POINTER(c_float), "pfMaxLevelDB"),
            (["out"], POINTER(c_float), "pfSteppingDB"),
        ),
        COMMETHOD(
            [],
            HRESULT,
            "GetLevel",
            (["in"], UINT, "nChannel"),
            (["out"], POINTER(c_float), "pfLevelDB"),
        ),
        # 以下 Set* 方法仅用于保持 vtable 对齐，本工具绝不调用
        COMMETHOD(
            [],
            HRESULT,
            "SetLevel",
            (["in"], UINT, "nChannel"),
            (["in"], c_float, "fLevelDB"),
            (["in"], POINTER(GUID), "pguidEventContext"),
        ),
        COMMETHOD(
            [],
            HRESULT,
            "SetLevelUniform",
            (["in"], c_float, "fLevelDB"),
            (["in"], POINTER(GUID), "pguidEventContext"),
        ),
        COMMETHOD(
            [],
            HRESULT,
            "SetLevelAllChannels",
            (["in"], POINTER(c_float), "aLevelsDB"),
            (["in"], UINT, "cChannels"),
            (["in"], POINTER(GUID), "pguidEventContext"),
        ),
    )


class IAudioMute(IUnknown):
    _iid_ = GUID("{DF45AEEA-B74A-4B6B-AFAD-2366B6AA012E}")
    _methods_ = (
        # SetMute 仅用于 vtable 对齐，绝不调用
        COMMETHOD(
            [],
            HRESULT,
            "SetMute",
            (["in"], BOOL, "bMute"),
            (["in"], POINTER(GUID), "pguidEventContext"),
        ),
        COMMETHOD([], HRESULT, "GetMute", (["out"], POINTER(BOOL), "pbMute")),
    )


IDeviceTopology._methods_ = (
    COMMETHOD([], HRESULT, "GetConnectorCount", (["out"], POINTER(UINT), "pCount")),
    COMMETHOD(
        [],
        HRESULT,
        "GetConnector",
        (["in"], UINT, "nIndex"),
        (["out"], POINTER(POINTER(IConnector)), "ppConnector"),
    ),
    COMMETHOD([], HRESULT, "GetSubunitCount", (["out"], POINTER(UINT), "pCount")),
    COMMETHOD(
        [],
        HRESULT,
        "GetSubunit",
        (["in"], UINT, "nIndex"),
        (["out"], POINTER(POINTER(IUnknown)), "ppSubunit"),
    ),
    COMMETHOD(
        [],
        HRESULT,
        "GetPartById",
        (["in"], UINT, "nId"),
        (["out"], POINTER(POINTER(IPart)), "ppPart"),
    ),
    COMMETHOD([], HRESULT, "GetDeviceId", (["out"], POINTER(LPWSTR), "ppwstrDeviceId")),
    COMMETHOD(
        [],
        HRESULT,
        "GetSignalPath",
        (["in"], POINTER(IPart), "pIPartFrom"),
        (["in"], POINTER(IPart), "pIPartTo"),
        (["in"], BOOL, "bRejectMixedPaths"),
        (["out"], POINTER(POINTER(IPartsList)), "ppParts"),
    ),
)

IConnector._methods_ = (
    COMMETHOD([], HRESULT, "GetType", (["out"], POINTER(comtypes.c_int), "pType")),
    COMMETHOD([], HRESULT, "GetDataFlow", (["out"], POINTER(comtypes.c_int), "pFlow")),
    COMMETHOD([], HRESULT, "ConnectTo", (["in"], POINTER(IConnector), "pConnectTo")),
    COMMETHOD([], HRESULT, "Disconnect"),
    COMMETHOD([], HRESULT, "IsConnected", (["out"], POINTER(BOOL), "pbConnected")),
    COMMETHOD([], HRESULT, "GetConnectedTo", (["out"], POINTER(POINTER(IConnector)), "ppConTo")),
    COMMETHOD([], HRESULT, "GetConnectorIdConnectedTo", (["out"], POINTER(LPWSTR), "ppwstrConnectorId")),
    COMMETHOD([], HRESULT, "GetDeviceIdConnectedTo", (["out"], POINTER(LPWSTR), "ppwstrDeviceId")),
)

IPart._methods_ = (
    COMMETHOD([], HRESULT, "GetName", (["out"], POINTER(LPWSTR), "ppwstrName")),
    COMMETHOD([], HRESULT, "GetLocalId", (["out"], POINTER(UINT), "pnId")),
    COMMETHOD([], HRESULT, "GetGlobalId", (["out"], POINTER(LPWSTR), "ppwstrGlobalId")),
    COMMETHOD([], HRESULT, "GetPartType", (["out"], POINTER(comtypes.c_int), "pPartType")),
    COMMETHOD([], HRESULT, "GetSubType", (["out"], POINTER(GUID), "pSubType")),
    COMMETHOD([], HRESULT, "GetControlInterfaceCount", (["out"], POINTER(UINT), "pCount")),
    COMMETHOD(
        [],
        HRESULT,
        "GetControlInterface",
        (["in"], UINT, "nIndex"),
        (["out"], POINTER(POINTER(IUnknown)), "ppInterfaceDesc"),
    ),
    COMMETHOD([], HRESULT, "EnumPartsIncoming", (["out"], POINTER(POINTER(IPartsList)), "ppParts")),
    COMMETHOD([], HRESULT, "EnumPartsOutgoing", (["out"], POINTER(POINTER(IPartsList)), "ppParts")),
    COMMETHOD([], HRESULT, "GetTopologyObject", (["out"], POINTER(POINTER(IDeviceTopology)), "ppTopology")),
    COMMETHOD(
        [],
        HRESULT,
        "Activate",
        (["in"], DWORD, "dwClsContext"),
        (["in"], POINTER(GUID), "refiid"),
        (["out"], POINTER(POINTER(IUnknown)), "ppvObject"),
    ),
    COMMETHOD(
        [],
        HRESULT,
        "RegisterControlChangeCallback",
        (["in"], POINTER(GUID), "riid"),
        (["in"], POINTER(IUnknown), "pNotify"),
    ),
    COMMETHOD([], HRESULT, "UnregisterControlChangeCallback", (["in"], POINTER(IUnknown), "pNotify")),
)

IPartsList._methods_ = (
    COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(UINT), "pCount")),
    COMMETHOD(
        [],
        HRESULT,
        "GetPart",
        (["in"], UINT, "nIndex"),
        (["out"], POINTER(POINTER(IPart)), "ppPart"),
    ),
)


class ReportLogger:
    """同时输出到控制台并记录到内存/报告文件。"""

    def __init__(self, report_path: Optional[Path] = None) -> None:
        self.report_path = report_path
        self._lines: List[str] = []

    def log(self, text: str = "") -> None:
        print(text, flush=True)
        self._lines.append(text)

    def save(self) -> Optional[Path]:
        if self.report_path is None:
            return None
        self.report_path.parent.mkdir(parents=True, exist_ok=True)
        self.report_path.write_text("\n".join(self._lines) + "\n", encoding="utf-8")
        return self.report_path


def _hex(data: List[int] | bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


def _format_path(path_val) -> str:
    if isinstance(path_val, bytes):
        return path_val.decode("utf-8", errors="replace")
    return str(path_val)


def read_device_topology(logger: Optional[ReportLogger] = None) -> Tuple[str, Dict[str, dict]]:
    """只读遍历 Windows Core Audio DeviceTopology，提取所有音量与静音节点。"""
    comtypes.CoInitialize()
    levels: Dict[str, dict] = {}
    endpoint_name = ""

    def _emit(msg: str) -> None:
        if logger is not None:
            logger.log(msg)

    try:
        render_devs = AudioUtilities.GetAllDevices(
            EDataFlow.eRender.value, DEVICE_STATE.ACTIVE.value
        )
        target = None
        for dev in render_devs:
            fname = getattr(dev, "FriendlyName", None) or ""
            if "tp35" in fname.lower():
                target = dev
                break
        if target is None:
            target = AudioUtilities.GetSpeakers()

        if target is None or getattr(target, "_dev", None) is None:
            _emit("[拓扑] 当前无可用活动播放端点。")
            return "", levels

        endpoint_name = str(getattr(target, "FriendlyName", None) or "未知播放端点")
        imm_dev = target._dev
        topo_unk = imm_dev.Activate(byref(IDeviceTopology._iid_), CLSCTX_ALL, None)
        topo = topo_unk.QueryInterface(IDeviceTopology)

        conn_count = topo.GetConnectorCount()
        if conn_count < 1:
            _emit(f"[拓扑] 端点 {endpoint_name} 无连接器。")
            return endpoint_name, levels

        visited = set()

        def _walk_part(part: IPart) -> None:
            try:
                gid = str(part.GetGlobalId() or "")
            except Exception:
                gid = ""
            try:
                lid = int(part.GetLocalId())
            except Exception:
                lid = -1
            try:
                pname = str(part.GetName() or "")
            except Exception:
                pname = "(无名称)"

            dedupe_key = gid or f"{pname}#{lid}"
            if dedupe_key in visited:
                return
            visited.add(dedupe_key)

            # 读取 IAudioVolumeLevel
            try:
                vol_unk = part.Activate(CLSCTX_ALL, byref(IAudioVolumeLevel._iid_))
                vol = vol_unk.QueryInterface(IAudioVolumeLevel)
                ch_cnt = int(vol.GetChannelCount())
                ch_info = []
                for ch in range(ch_cnt):
                    db_val = float(vol.GetLevel(ch))
                    min_db, max_db, step_db = vol.GetLevelRange(ch)
                    ch_info.append(
                        {
                            "ch": ch,
                            "db": db_val,
                            "min_db": float(min_db),
                            "max_db": float(max_db),
                            "step_db": float(step_db),
                        }
                    )
                levels[dedupe_key] = {
                    "name": pname,
                    "local_id": lid,
                    "global_id": gid,
                    "channels": ch_info,
                }
            except Exception:
                pass

            # 读取 IAudioMute
            try:
                mute_unk = part.Activate(CLSCTX_ALL, byref(IAudioMute._iid_))
                mute_iface = mute_unk.QueryInterface(IAudioMute)
                muted = bool(mute_iface.GetMute())
                entry = levels.setdefault(
                    dedupe_key,
                    {"name": pname, "local_id": lid, "global_id": gid, "channels": []},
                )
                entry["muted"] = muted
            except Exception:
                pass

            for enum_fn_name in ("EnumPartsIncoming", "EnumPartsOutgoing"):
                try:
                    plist = getattr(part, enum_fn_name)()
                    if plist:
                        cnt = int(plist.GetCount())
                        for idx in range(cnt):
                            try:
                                child = plist.GetPart(idx)
                                if child:
                                    _walk_part(child)
                            except Exception:
                                pass
                except Exception:
                    pass

        for c_idx in range(conn_count):
            try:
                conn = topo.GetConnector(c_idx)
                peer = conn.GetConnectedTo()
                part = peer.QueryInterface(IPart)
                _walk_part(part)
            except Exception:
                pass

        return endpoint_name, levels
    except Exception as exc:
        _emit(f"拓扑读取失败: {exc!r}")
        return endpoint_name, levels


# ---------------------------------------------------------------------------
# HID 通信与只读探测
# ---------------------------------------------------------------------------

def _assert_read_only(payload: List[int]) -> None:
    if not payload or payload[0] != READ_DIR:
        raise ValueError(f"只读安全保护触发：拒绝发送非 0x80 命令 {payload!r}")


def _strip_report_id(raw: List[int]) -> List[int]:
    if raw and raw[0] == REPORT_ID:
        return raw[1:]
    return list(raw)


def _drain_input(dev: hid.device, max_reads: int = 200) -> List[List[int]]:
    drained: List[List[int]] = []
    for _ in range(max_reads):
        pkt = dev.read(65, 0)
        if not pkt:
            break
        drained.append(pkt)
    return drained


def _write_padded(dev: hid.device, payload: List[int], report_len: int) -> int:
    _assert_read_only(payload)
    buf = [REPORT_ID] + list(payload)
    if len(buf) > report_len:
        raise ValueError(f"命令长度 {len(buf)} 超过目标报告长度 {report_len}")
    buf.extend([0] * (report_len - len(buf)))
    return int(dev.write(buf))


def send_read_command(
    dev: hid.device,
    payload: List[int],
    report_len: int,
    timeout_ms: int = 300,
) -> Tuple[Optional[List[int]], List[List[int]]]:
    """发送只读命令 (byte0==0x80)，返回 (匹配响应体[去0x4B], 所有收到的原始包)。"""
    _assert_read_only(payload)
    cmd = payload[1] if len(payload) > 1 else -1

    _drain_input(dev)
    written = _write_padded(dev, payload, report_len)
    if written < 0:
        return None, []

    deadline = time.monotonic() + (timeout_ms / 1000.0)
    matched: Optional[List[int]] = None
    all_raw: List[List[int]] = []

    while time.monotonic() < deadline:
        pkt = dev.read(65, 20)
        if pkt:
            all_raw.append(pkt)
            body = _strip_report_id(pkt)
            if matched is None and len(body) >= 2 and body[0] == READ_DIR and body[1] == cmd:
                matched = body
                # 再短暂等待 15ms 以收集紧随其后的附带报告
                deadline = min(deadline, time.monotonic() + 0.015)
        else:
            time.sleep(0.005)

    return matched, all_raw


@dataclass
class VendorInterface:
    info: dict
    report_len: int
    version_resp: List[int]
    version_text: str


def find_walkplay_interfaces() -> List[dict]:
    return list(hid.enumerate(VENDOR_ID_WALKPLAY, 0))


def probe_vendor_interface(interfaces: List[dict], logger: ReportLogger) -> Optional[VendorInterface]:
    """遍历所有 VID 0x3302 接口，用 [0x80, 0x0C, 0x00] 识别 WalkPlay 厂商控制接口。"""
    for info in interfaces:
        path = info["path"]
        dev = hid.device()
        try:
            dev.open_path(path)
            dev.set_nonblocking(1)
        except Exception as exc:
            logger.log(
                f"  [跳过接口] usage_page=0x{info.get('usage_page', 0):04X} "
                f"usage=0x{info.get('usage', 0):04X} iface={info.get('interface_number')}: 打开失败 ({exc})"
            )
            try:
                dev.close()
            except Exception:
                pass
            continue

        try:
            for rlen in (65, 64, 33):
                try:
                    matched, raw_list = send_read_command(dev, [0x80, 0x0C, 0x00], rlen, timeout_ms=300)
                except Exception:
                    matched, raw_list = None, []
                if raw_list:
                    logger.log(
                        f"  [探测尝试] iface={info.get('interface_number')} len={rlen} 收到 {len(raw_list)} 包: "
                        + " | ".join(_hex(r) for r in raw_list)
                    )
                if matched is not None:
                    ver_bytes = bytes(b for b in matched[3:15] if 32 <= b <= 126)
                    ver_str = ver_bytes.decode("ascii", errors="replace").strip()
                    return VendorInterface(
                        info=info,
                        report_len=rlen,
                        version_resp=matched,
                        version_text=ver_str or "(未知)",
                    )
        finally:
            try:
                dev.close()
            except Exception:
                pass
    return None


@dataclass
class Snapshot:
    label: str
    commands: Dict[int, List[int]] = field(default_factory=dict)
    extra_packets: List[Tuple[int, str]] = field(default_factory=list)
    topology_endpoint: str = ""
    topology_levels: Dict[str, dict] = field(default_factory=dict)


def take_snapshot(
    vendor: VendorInterface,
    label: str,
    logger: ReportLogger,
    quiet: bool = False,
) -> Snapshot:
    """执行一次完整的只读命令扫描 (0x00..0x3F) 与 DeviceTopology 采样。"""
    snap = Snapshot(label=label)
    dev = hid.device()
    dev.open_path(vendor.info["path"])
    dev.set_nonblocking(1)
    try:
        for cmd in range(0x00, 0x40):
            matched, all_raw = send_read_command(
                dev, [READ_DIR, cmd, 0x00], vendor.report_len, timeout_ms=200
            )
            for raw in all_raw:
                body = _strip_report_id(raw)
                if matched is None or body != matched:
                    snap.extra_packets.append((cmd, _hex(raw)))
                    # 若固件响应滞后一拍，将滞后返回的 0x80 包一并记录
                    if len(body) >= 2 and body[0] == READ_DIR and body[1] not in snap.commands:
                        snap.commands[body[1]] = body
            if matched is not None:
                snap.commands[cmd] = matched
                if not quiet:
                    tag = KNOWN_READ_COMMANDS.get(cmd, "未知")
                    logger.log(f"  [0x{cmd:02X} {tag}] {_hex(matched)}")
            elif all_raw and not quiet:
                logger.log(
                    f"  [0x{cmd:02X} 未匹配但收到包] "
                    + " | ".join(_hex(r) for r in all_raw)
                )
    finally:
        dev.close()

    ep_name, topo_levels = read_device_topology(logger)
    snap.topology_endpoint = ep_name
    snap.topology_levels = topo_levels
    return snap


class PassiveListener:
    """后台非阻塞线程，同时监听所有可打开的 0x3302 HID 接口输入报告。"""

    def __init__(self, interfaces: List[dict]) -> None:
        self._interfaces = interfaces
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._handles: List[Tuple[str, hid.device]] = []
        self.events: List[Tuple[str, str, str]] = []
        self.open_errors: List[str] = []

    def start(self) -> None:
        self._stop.clear()
        for info in self._interfaces:
            desc = (
                f"iface={info.get('interface_number')} "
                f"up=0x{info.get('usage_page', 0):04X} u=0x{info.get('usage', 0):04X}"
            )
            d = hid.device()
            try:
                d.open_path(info["path"])
                d.set_nonblocking(1)
                self._handles.append((desc, d))
            except Exception as exc:
                self.open_errors.append(f"{desc}: {exc}")
                try:
                    d.close()
                except Exception:
                    pass
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            for desc, d in self._handles:
                try:
                    while True:
                        pkt = d.read(65, 0)
                        if not pkt:
                            break
                        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                        self.events.append((ts, desc, _hex(pkt)))
                except Exception:
                    pass
            time.sleep(0.02)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        for _, d in self._handles:
            try:
                d.close()
            except Exception:
                pass
        self._handles.clear()


# ---------------------------------------------------------------------------
# 差异与启发式分析
# ---------------------------------------------------------------------------

def _to_int8(b: int) -> int:
    return b - 256 if b >= 128 else b


def _analyze_snapshots(
    snaps: Dict[str, Snapshot],
    passive_logs: Dict[str, List[Tuple[str, str, str]]],
    logger: ReportLogger,
) -> None:
    logger.log("\n==================== 探测差异分析 ====================")
    required = ["A1", "A2", "B", "C", "D", "E"]
    if not all(k in snaps for k in required):
        logger.log("快照不完整（可能中途中断），将按已采集数据输出。")

    keys = [k for k in required if k in snaps]
    all_cmds = sorted({cmd for s in snaps.values() for cmd in s.commands})

    vol_candidates: List[str] = []
    gain_candidates: List[str] = []

    for cmd in all_cmds:
        tag = KNOWN_READ_COMMANDS.get(cmd, "未知命令")
        arrays = {k: snaps[k].commands.get(cmd, []) for k in keys}
        max_len = max((len(a) for a in arrays.values()), default=0)
        if max_len == 0:
            continue

        noisy_indices = set()
        if "A1" in arrays and "A2" in arrays:
            a1, a2 = arrays["A1"], arrays["A2"]
            for idx in range(min(len(a1), len(a2))):
                if a1[idx] != a2[idx]:
                    noisy_indices.add(idx)

        changed_indices = []
        for idx in range(max_len):
            if idx in noisy_indices:
                continue
            vals = [arrays[k][idx] if idx < len(arrays[k]) else None for k in keys]
            if len({v for v in vals if v is not None}) > 1:
                changed_indices.append(idx)

        if not changed_indices and not noisy_indices:
            continue

        logger.log(f"\n[命令 0x{cmd:02X} ({tag})]")
        if noisy_indices:
            logger.log(f"  噪声字节（A1 != A2，已忽略）: {sorted(noisy_indices)}")

        for idx in changed_indices:
            parts = []
            for k in keys:
                arr = arrays[k]
                if idx < len(arr):
                    v = arr[idx]
                    parts.append(f"{k}={v}(0x{v:02X})")
                else:
                    parts.append(f"{k}=--")
            flags = []
            if all(k in arrays and idx < len(arrays[k]) for k in ("A1", "B", "C", "D")):
                va, vb, vc, vd = arrays["A1"][idx], arrays["B"][idx], arrays["C"][idx], arrays["D"][idx]
                dab = vb - va
                dbc = vc - vb
                if (
                    abs(vd - vc) <= 1
                    and dab * dbc < 0
                    and (
                        (abs(abs(dab) - 10) <= 2 and abs(abs(dbc) - 5) <= 1)
                        or (abs(abs(dab) - 20) <= 2 and abs(abs(dbc) - 10) <= 2)
                    )
                ):
                    flags.append("★疑似音量字段")
                    vol_candidates.append(f"0x{cmd:02X}[{idx}] ({' '.join(parts)})")
            if all(k in arrays and idx < len(arrays[k]) for k in ("C", "D", "E")):
                vc, vd, ve = arrays["C"][idx], arrays["D"][idx], arrays["E"][idx]
                if vd != vc and ve == vc:
                    flags.append("★疑似增益字段")
                    gain_candidates.append(f"0x{cmd:02X}[{idx}] ({' '.join(parts)})")

            flag_str = f"  <-- {' | '.join(flags)}" if flags else ""
            logger.log(f"  byte[{idx:02d}]: {' | '.join(parts)}{flag_str}")

        # 相邻字节 16-bit LE / BE 解释
        pair_starts = sorted({i for i in changed_indices} | {i - 1 for i in changed_indices if i > 0})
        for idx in pair_starts:
            if idx in noisy_indices or (idx + 1) in noisy_indices:
                continue
            if not all(idx + 1 < len(arrays[k]) for k in keys):
                continue
            le_parts = []
            be_parts = []
            le_vals = {}
            be_vals = {}
            for k in keys:
                lo, hi = arrays[k][idx], arrays[k][idx + 1]
                le = lo | (hi << 8)
                be = (lo << 8) | hi
                le_vals[k] = le
                be_vals[k] = be
                le_parts.append(f"{k}={le}(0x{le:04X})")
                be_parts.append(f"{k}={be}(0x{be:04X})")

            for endian_name, val_map, p_list in (("16LE", le_vals, le_parts), ("16BE", be_vals, be_parts)):
                flags16 = []
                if all(k in val_map for k in ("A1", "B", "C", "D")):
                    def _s16(u: int) -> int:
                        return u - 65536 if u >= 32768 else u

                    dab = _s16(val_map["B"]) - _s16(val_map["A1"])
                    dbc = _s16(val_map["C"]) - _s16(val_map["B"])
                    if (
                        abs(_s16(val_map["D"]) - _s16(val_map["C"])) <= 2
                        and dab * dbc < 0
                        and (
                            (abs(abs(dab) - 10) <= 2 and abs(abs(dbc) - 5) <= 1)
                            or (abs(abs(dab) - 20) <= 2 and abs(abs(dbc) - 10) <= 2)
                            or abs(dab + 2 * dbc) <= 4  # 如 Q8.8 定点步进 (+1530 / -765)
                        )
                    ):
                        flags16.append(
                            f"★疑似音量字段(16位, ΔB={dab:+d}/{dab/256:+.2f}dB, ΔC={dbc:+d}/{dbc/256:+.2f}dB)"
                        )
                        vol_candidates.append(f"0x{cmd:02X}[{idx}:{idx+1} {endian_name}]")
                if all(k in val_map for k in ("C", "D", "E")):
                    if val_map["D"] != val_map["C"] and val_map["E"] == val_map["C"]:
                        flags16.append("★疑似增益字段(16位)")
                        gain_candidates.append(f"0x{cmd:02X}[{idx}:{idx+1} {endian_name}]")
                if flags16:
                    logger.log(f"  bytes[{idx:02d}:{idx+1:02d}] {endian_name}: {' | '.join(p_list)}  <-- {' | '.join(flags16)}")

    # DeviceTopology dB 电平分析
    logger.log("\n--- Windows DeviceTopology 音量节点变化 ---")
    all_topo_keys = sorted({tk for s in snaps.values() for tk in s.topology_levels})
    topo_any_change = False
    for tk in all_topo_keys:
        max_ch = max(
            (len(snaps[k].topology_levels.get(tk, {}).get("channels", [])) for k in keys),
            default=0,
        )
        node_name = next(
            (snaps[k].topology_levels[tk]["name"] for k in keys if tk in snaps[k].topology_levels),
            tk,
        )
        for ch in range(max_ch):
            vals = {}
            for k in keys:
                chs = snaps[k].topology_levels.get(tk, {}).get("channels", [])
                if ch < len(chs):
                    vals[k] = chs[ch]["db"]
            if len({round(v, 3) for v in vals.values()}) > 1:
                topo_any_change = True
                row = " | ".join(f"{k}={vals[k]:.2f} dB" for k in keys if k in vals)
                logger.log(f"  节点[{node_name}] ch{ch}: {row}")
    if not topo_any_change:
        logger.log("  各拓扑节点的 dB 电平在步骤间未发生变化（或未读取到节点）。")

    # 被动监听输入报告汇总
    logger.log("\n--- 被动监听 HID 输入报告汇总 ---")
    for step_name, evs in passive_logs.items():
        unique_hex = sorted({f"[{desc}] {hx}" for _, desc, hx in evs})
        logger.log(f"  步骤 {step_name}: 共收到 {len(evs)} 条报告，去重 {len(unique_hex)} 种:")
        for item in unique_hex[:20]:
            logger.log(f"    {item}")
        if len(unique_hex) > 20:
            logger.log(f"    ...（另有 {len(unique_hex) - 20} 种已省略）")

    logger.log("\n--- 结论摘要 ---")
    logger.log("疑似音量字段: " + (", ".join(vol_candidates) if vol_candidates else "未自动匹配到明显模式，请结合上方字节差异人工核对"))
    logger.log("疑似增益字段: " + (", ".join(gain_candidates) if gain_candidates else "未自动匹配到明显模式，请结合上方字节差异人工核对"))


# ---------------------------------------------------------------------------
# 命令模式入口
# ---------------------------------------------------------------------------

def cmd_list(logger: ReportLogger) -> int:
    logger.log("=== HID 设备枚举 (VID=0x3302) ===")
    ifaces = find_walkplay_interfaces()
    if not ifaces:
        logger.log("未检测到 TP35 Pro，请插入后重试")
    else:
        for i, info in enumerate(ifaces):
            pid = info.get("product_id", 0)
            flag = " [TP35 Pro]" if pid == PRODUCT_ID_TP35_PRO else ""
            logger.log(
                f"  [{i}] VID=0x{info.get('vendor_id', 0):04X} PID=0x{pid:04X}{flag} "
                f"iface={info.get('interface_number')} "
                f"usage_page=0x{info.get('usage_page', 0):04X} usage=0x{info.get('usage', 0):04X} "
                f"name={info.get('product_string')!r} path={_format_path(info.get('path'))}"
            )

    logger.log("\n=== 活动音频播放端点 (pycaw) ===")
    comtypes.CoInitialize()
    try:
        devs = AudioUtilities.GetAllDevices(
            EDataFlow.eRender.value, DEVICE_STATE.ACTIVE.value
        )
        if not devs:
            logger.log("  (无活动播放端点)")
        for d in devs:
            logger.log(f"  - {getattr(d, 'FriendlyName', None) or '(未知)'}  id={getattr(d, 'id', '')}")
    except Exception as exc:
        logger.log(f"  枚举失败: {exc!r}")

    logger.log("\n=== DeviceTopology 节点转储 ===")
    ep_name, topo = read_device_topology(logger)
    if ep_name:
        logger.log(f"  目标端点: {ep_name} (共 {len(topo)} 个控制节点)")
        for key, info in topo.items():
            ch_txt = ", ".join(
                f"ch{c['ch']}={c['db']:.2f}dB [{c['min_db']:.1f}..{c['max_db']:.1f}, step={c['step_db']:.2f}]"
                for c in info.get("channels", [])
            )
            mute_txt = f" muted={info['muted']}" if "muted" in info else ""
            logger.log(f"  * {info['name']} (local_id={info['local_id']}): {ch_txt}{mute_txt}")

    return 0


def cmd_snapshot(logger: ReportLogger) -> int:
    ifaces = find_walkplay_interfaces()
    if not ifaces:
        logger.log("未检测到 TP35 Pro，请插入后重试")
        return 0
    logger.log(f"检测到 {len(ifaces)} 个 VID 0x3302 HID 接口，正在查找 WalkPlay 控制接口...")
    vendor = probe_vendor_interface(ifaces, logger)
    if vendor is None:
        logger.log("未找到响应 WalkPlay 版本读取命令 (0x80 0x0C) 的 HID 接口。")
        return 1
    logger.log(
        f"已识别控制接口: iface={vendor.info.get('interface_number')} "
        f"report_len={vendor.report_len} 固件版本={vendor.version_text!r}"
    )
    snap = take_snapshot(vendor, "SNAPSHOT", logger, quiet=False)
    logger.log(f"快照完成：共 {len(snap.commands)} 条命令有响应，拓扑节点 {len(snap.topology_levels)} 个。")
    return 0


def cmd_interactive(logger: ReportLogger) -> int:
    ifaces = find_walkplay_interfaces()
    if not ifaces:
        logger.log("未检测到 TP35 Pro，请插入后重试")
        return 0

    logger.log("==================================================")
    logger.log("TP35 Pro 只读硬件音量/增益协议探测工具")
    logger.log("安全提示：测试期间请取下耳机、暂停音乐（按键会改变音量）")
    logger.log("==================================================")

    vendor = probe_vendor_interface(ifaces, logger)
    if vendor is None:
        logger.log("未找到响应 WalkPlay 版本读取命令 (0x80 0x0C) 的 HID 接口。")
        return 1

    pid = vendor.info.get("product_id", 0)
    logger.log(
        f"已连接设备: PID=0x{pid:04X} ({vendor.info.get('product_string') or 'TP35 Pro'}) | "
        f"接口={vendor.info.get('interface_number')} | 报告长度={vendor.report_len} | "
        f"固件版本={vendor.version_text!r} | 原始版本包={_hex(vendor.version_resp)}"
    )

    snaps: Dict[str, Snapshot] = {}
    passive_logs: Dict[str, List[Tuple[str, str, str]]] = {}

    try:
        input("\n[步骤 1/4] 请将 TP35 Pro 音量调到较低位置，记下屏幕/指示（如有）后按回车...")
        logger.log("\n>>> 采集基线快照 A1...")
        snaps["A1"] = take_snapshot(vendor, "A1", logger, quiet=False)
        logger.log("\n>>> 立即采集重复快照 A2（用于排除随机噪声字节）...")
        snaps["A2"] = take_snapshot(vendor, "A2", logger, quiet=True)

        # 步骤 2：音量+ 10次
        listener_b = PassiveListener(ifaces)
        listener_b.start()
        try:
            input("\n[步骤 2/4] 请短按『音量+』10 次，完成后按回车...")
        finally:
            listener_b.stop()
        passive_logs["B(音量+10次)"] = listener_b.events
        if listener_b.open_errors:
            logger.log("  监听打开失败接口: " + "; ".join(listener_b.open_errors))
        logger.log("\n>>> 采集快照 B...")
        snaps["B"] = take_snapshot(vendor, "B", logger, quiet=True)

        # 步骤 3：音量- 5次
        listener_c = PassiveListener(ifaces)
        listener_c.start()
        try:
            input("\n[步骤 3/4] 请短按『音量−』5 次，按回车...")
        finally:
            listener_c.stop()
        passive_logs["C(音量-5次)"] = listener_c.events
        logger.log("\n>>> 采集快照 C...")
        snaps["C"] = take_snapshot(vendor, "C", logger, quiet=True)

        # 步骤 4：切换增益两次
        listener_d = PassiveListener(ifaces)
        listener_d.start()
        try:
            input("\n[步骤 4/4 - 第1次] 请同时按两个按键切换一次增益，按回车...")
        finally:
            listener_d.stop()
        passive_logs["D(切换增益)"] = listener_d.events
        logger.log("\n>>> 采集快照 D...")
        snaps["D"] = take_snapshot(vendor, "D", logger, quiet=True)

        listener_e = PassiveListener(ifaces)
        listener_e.start()
        try:
            input("\n[步骤 4/4 - 第2次] 请再次同时按两键切换回原来的增益，按回车...")
        finally:
            listener_e.stop()
        passive_logs["E(恢复增益)"] = listener_e.events
        logger.log("\n>>> 采集快照 E...")
        snaps["E"] = take_snapshot(vendor, "E", logger, quiet=True)

        _analyze_snapshots(snaps, passive_logs, logger)
    except KeyboardInterrupt:
        logger.log("\n[中断] 用户中止探测，正在保存已采集到的部分报告...")
        if snaps:
            _analyze_snapshots(snaps, passive_logs, logger)
    finally:
        saved = logger.save()
        if saved is not None:
            print(f"\n报告已保存到 {saved}，请把这个文件发给我", flush=True)

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="TP35 Pro 只读 HID 与 DeviceTopology 硬件音量探测工具"
    )
    parser.add_argument("--list", action="store_true", help="列出 VID 0x3302 HID 接口与音频拓扑")
    parser.add_argument("--snapshot", action="store_true", help="执行单次只读快照扫描并退出")
    args = parser.parse_args()

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = TOOLS_DIR / f"tp35_probe_report_{ts}.txt"

    if args.list:
        logger = ReportLogger(report_path=None)
        return cmd_list(logger)
    if args.snapshot:
        logger = ReportLogger(report_path=report_path)
        try:
            return cmd_snapshot(logger)
        finally:
            if find_walkplay_interfaces():
                logger.save()
    logger = ReportLogger(report_path=report_path)
    return cmd_interactive(logger)


if __name__ == "__main__":
    raise SystemExit(main())
