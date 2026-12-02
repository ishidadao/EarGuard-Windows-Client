"""TP35 Pro USB HID 只读协议解析与增益自动匹配单元测试。"""

from __future__ import annotations

import pytest

from earguard.tp35_hid import (
    READ_DIR,
    REPORT_ID,
    REPORT_LEN,
    _build_readonly_Packet,
    decode_tp35_high_gain,
    decode_tp35_version,
    decode_tp35_volume_db,
    is_tp35_device_name,
    resolve_effective_preset_and_vmax,
)


def test_decode_tp35_volume_from_real_probe_packets() -> None:
    # 实机探测基线 A1: 80 03 02 CC CC FF FF ... -> raw=-13108 (-51.203125 dB)
    pkt_a1 = bytes.fromhex("80 03 02 CC CC FF FF") + bytes(56)
    res_a1 = decode_tp35_volume_db(pkt_a1)
    assert res_a1 is not None
    db_a1, raw_a1 = res_a1
    assert raw_a1 == -13108
    assert db_a1 == pytest.approx(-13108 / 256.0)

    # 实机按音量+ 10次 (B): 80 03 02 C6 D2 FF FF -> raw=-11578 (+1530, +5.9765625 dB)
    pkt_b = bytes([REPORT_ID]) + bytes.fromhex("80 03 02 C6 D2 FF FF") + bytes(56)
    res_b = decode_tp35_volume_db(pkt_b)
    assert res_b is not None
    db_b, raw_b = res_b
    assert raw_b - raw_a1 == 1530
    assert (db_b - db_a1) == pytest.approx(1530 / 256.0)

    # 实机按音量- 5次 (C): 80 03 02 C9 CF FF FF -> raw=-12343 (-765, -2.98828125 dB)
    pkt_c = bytes.fromhex("80 03 02 C9 CF FF FF") + bytes(56)
    res_c = decode_tp35_volume_db(pkt_c)
    assert res_c is not None
    db_c, raw_c = res_c
    assert raw_c - raw_b == -765
    assert (db_c - db_b) == pytest.approx(-765 / 256.0)

    # 抓包样本 Ex12 (-7.00 dB): 80 03 02 00 F9 FF FF
    pkt_ex12 = bytes.fromhex("80 03 02 00 F9 FF FF") + bytes(56)
    res_ex12 = decode_tp35_volume_db(pkt_ex12)
    assert res_ex12 is not None
    assert res_ex12[0] == pytest.approx(-7.0)


def test_decode_tp35_high_gain_and_version() -> None:
    pkt_low = bytes.fromhex("80 19 00 00 00 00")
    pkt_high = bytes([REPORT_ID]) + bytes.fromhex("80 19 00 01 00 00")
    assert decode_tp35_high_gain(pkt_low) is False
    assert decode_tp35_high_gain(pkt_high) is True
    assert decode_tp35_high_gain(bytes.fromhex("80 03 02 CC CC")) is None

    pkt_ver = bytes([REPORT_ID]) + bytes.fromhex("80 0C 00 31 2E 35 00 00")
    assert decode_tp35_version(pkt_ver) == "1.5"


def test_resolve_effective_preset_and_vmax() -> None:
    preset, vmax, synced = resolve_effective_preset_and_vmax(
        "3.5mm 单端 低增益", 1.0, True, True
    )
    assert preset == "3.5mm 单端 高增益"
    assert vmax == pytest.approx(2.0)
    assert synced is True

    preset2, vmax2, synced2 = resolve_effective_preset_and_vmax(
        "4.4mm 平衡 高增益", 4.0, True, False
    )
    assert preset2 == "4.4mm 平衡 低增益"
    assert vmax2 == pytest.approx(2.0)
    assert synced2 is True

    preset_custom, vmax_custom, synced_custom = resolve_effective_preset_and_vmax(
        "自定义", 1.5, True, True
    )
    assert preset_custom == "自定义"
    assert vmax_custom == pytest.approx(1.5)
    assert synced_custom is False


def test_readonly_packet_safety_and_device_matching() -> None:
    pkt = _build_readonly_Packet(0x03)
    assert len(pkt) == REPORT_LEN
    assert pkt[0] == REPORT_ID
    assert pkt[1] == READ_DIR == 0x80
    assert pkt[2] == 0x03

    assert is_tp35_device_name("耳机 (TP35 Pro)") is True
    assert is_tp35_device_name("扬声器 (Realtek(R) Audio)") is False
