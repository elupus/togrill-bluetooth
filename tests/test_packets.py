from datetime import timedelta

import pytest

from togrill_bluetooth.packets import (
    AlarmType,
    GrillType,
    Packet,
    PacketA0Notify,
    PacketA1Notify,
    PacketA5Notify,
    PacketA5NotifyAck,
    PacketA5Write,
    PacketA6Write,
    PacketA7Write,
    PacketA8Notify,
    PacketA300Write,
    PacketA301Write,
    PacketA303Write,
    PacketACNotify,
    PacketNotify,
    PacketUnknown,
    Taste,
    WirelessProbe,
)


@pytest.mark.parametrize(
    "data,result",
    [
        (
            "a05b000800600501",
            PacketA0Notify(
                battery=91,
                version_major=0,
                version_minor=8,
                function_type=0,
                probe_count=6,
                ambient=False,
                alarm_interval=5,
                alarm_sound=True,
            ),
        ),
        (
            "a1ffffffffffffffffffffffffffff",
            PacketA1Notify(temperatures=[None, None, None, None, None, None, None]),
        ),
        (
            "a1 ffff ffff ffff ffff ffff ffff 01b5",
            PacketA1Notify(temperatures=[None, None, None, None, None, None, 43.7]),
        ),
        (
            "a1 8032 8000 efff f000 0000",
            PacketA1Notify(temperatures=[-5.0, None, None, None, 0.0]),
        ),
        (
            "a8 01 00 03 e8 ff ff 00 05 00 00 00 00",
            PacketA8Notify(
                probe=1, alarm_type=0, temperature_1=100, temperature_2=None, grill_type=5
            ),
        ),
        (
            "a8 02 00 03 e8 03 e9 00 05 00 00 00 00",
            PacketA8Notify(
                probe=2, alarm_type=0, temperature_1=100, temperature_2=100.1, grill_type=5
            ),
        ),
        (
            "a8 01 01 03e8 ffff 00 05 00 00 00 00",
            PacketA8Notify(
                probe=1, alarm_type=AlarmType.TEMPERATURE_TARGET, temperature_1=100, grill_type=5
            ),
        ),
        (
            "a8 01 ff 03e8 ffff 00 05 00 04 00 00",
            PacketA8Notify(
                probe=1,
                alarm_type=None,
                temperature_1=100,
                grill_type=GrillType.TURKEY,
                taste=Taste.MEDIUM_WELL,
            ),
        ),
        (
            "a5 01 05",
            PacketA5Notify(probe=1, message=PacketA5Notify.Message.PROBE_ALARM),
        ),
        (
            "a5 01",
            PacketA5NotifyAck(data=1),
        ),
        (
            "00ffffffffffffffffffffffffffff",
            PacketUnknown(0x00, bytes.fromhex("ffffffffffffffffffffffffffff")),
        ),
    ],
)
def test_decode_packet(data: str, result: Packet):
    packet = PacketNotify.decode(bytes.fromhex(data))
    assert packet == result


@pytest.mark.parametrize(
    "packet,raw",
    [
        (
            PacketA7Write(probe=0, time=timedelta(seconds=16), unknown=1),
            "a700010010",
        ),
        (
            PacketA6Write(temperature_unit=PacketA6Write.Unit.UNIT_CELCIUS, alarm_interval=5),
            "a60005",
        ),
        (
            PacketA6Write(temperature_unit=PacketA6Write.Unit.UNIT_FARENHEIT),
            "a601ff",
        ),
        (
            PacketA6Write(alarm_interval=15),
            "a6ff0f",
        ),
        (
            PacketA7Write(probe=0, time=timedelta(seconds=256), unknown=1),
            "a700010100",
        ),
        (
            PacketA300Write(probe=1, minimum=1.6, maximum=3.2),
            "a3 01 00 0010 0020",
        ),
        (
            PacketA301Write(probe=1, target=1.6),
            "a3 01 01 0010 0000",
        ),
        (
            PacketA303Write(probe=1, grill_type=5),
            "a3 01 03 0005 0000",
        ),
        (
            PacketA5Write(),
            "a505",
        ),
    ],
)
def test_roundtrip_packet(packet: Packet, raw: str):
    raw_bytes = bytes.fromhex(raw)
    packet_bytes = packet.encode()
    assert packet_bytes == raw_bytes
    assert packet == packet.decode(raw_bytes)


@pytest.mark.parametrize(
    "data,probes",
    [
        pytest.param(
            "ac0100f88000620200fa800064191a",
            [
                WirelessProbe(
                    probe=1, temperature=24.8, ambient=None, battery=98, chip_temperature=25
                ),
                WirelessProbe(
                    probe=2, temperature=25.0, ambient=None, battery=100, chip_temperature=26
                ),
            ],
            id="ambient_below_range",
        ),
        pytest.param(
            "ac01ffffffffff0200fa800064ff1a",
            [
                WirelessProbe(
                    probe=1, temperature=None, ambient=None, battery=None, chip_temperature=None
                ),
                WirelessProbe(
                    probe=2, temperature=25.0, ambient=None, battery=100, chip_temperature=26
                ),
            ],
            id="probe_disconnected",
        ),
        pytest.param(
            "ac0101f404e2630280328015641e00",
            [
                WirelessProbe(
                    probe=1, temperature=50.0, ambient=125.0, battery=99, chip_temperature=30
                ),
                WirelessProbe(
                    probe=2, temperature=-5.0, ambient=-2.1, battery=100, chip_temperature=None
                ),
            ],
            id="ambient_and_negative",
        ),
        pytest.param(
            "ac01f000efff630200fa000064ff1a",
            [
                WirelessProbe(
                    probe=1, temperature=None, ambient=None, battery=99, chip_temperature=None
                ),
                WirelessProbe(
                    probe=2, temperature=25.0, ambient=0.0, battery=100, chip_temperature=26
                ),
            ],
            id="error_values",
        ),
    ],
)
def test_packet_ac_decode(data: str, probes: list[WirelessProbe]):
    assert PacketNotify.decode(bytes.fromhex(data)) == PacketACNotify(probes=probes)


@pytest.mark.parametrize(
    "data",
    [
        "ac",
        "ac0100f8800062",
        "ac0100f88000620200fa800064",
        "ac0100f88000620200fa8000640300fa800064191a1b",
    ],
)
def test_packet_ac_invalid_length(data: str):
    with pytest.raises(ExceptionGroup):
        PacketNotify.decode(bytes.fromhex(data))


ACCU_PRO = "ac0100f880006219020100800064ff"


def test_packet_ac_accu_pro():
    assert PacketNotify.decode(bytes.fromhex(ACCU_PRO), "ACCU-PRO") == PacketACNotify(
        probes=[
            WirelessProbe(probe=1, temperature=24.8, ambient=None, battery=98, chip_temperature=25),
            WirelessProbe(
                probe=2, temperature=25.6, ambient=None, battery=100, chip_temperature=None
            ),
        ]
    )


@pytest.mark.parametrize("model", [None, "WP03B"])
def test_packet_ac_accu_pro_layout_only_for_accu_pro(model: str | None):
    packet = PacketNotify.decode(bytes.fromhex(ACCU_PRO), model)
    assert packet.probes[1].probe == 0x19


def test_packet_ac_accu_pro_invalid_length():
    with pytest.raises(ExceptionGroup):
        PacketNotify.decode(bytes.fromhex("ac0100f8800062"), "ACCU-PRO")


def test_packet_model_falls_back_to_common_layout():
    packet = PacketNotify.decode(bytes.fromhex("a1 00f8 ffff".replace(" ", "")), "ACCU-PRO")
    assert packet == PacketA1Notify(temperatures=[24.8, None])
