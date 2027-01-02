import struct
import zlib
from types import SimpleNamespace

import pytest
from pymysql.protocol import MysqlPacket

from pymysqlreplication.constants.BINLOG import PREVIOUS_GTIDS_LOG_EVENT
from pymysqlreplication.event import PreviousGtidsEvent
from pymysqlreplication.exceptions import MalformedBinLogEvent
from pymysqlreplication.gtid import GtidSet
from pymysqlreplication.packet import BinLogPacketWrapper


SID = bytes.fromhex("4c9e3dfc9d2511e98d2e0242ac1cfd7e")
UUID = "4c9e3dfc-9d25-11e9-8d2e-0242ac1cfd7e"
SECOND = bytes.fromhex("abcdef0123456789abcdef0123456789")
MAX_END = (1 << 63) - 1


def words(*values):
    return struct.pack(f"<{len(values)}Q", *values)


SINGLE = words(1) + SID + words(1, 1, 6)
MULTIPLE = words(2) + SID + words(3, 1, 6, 8, 9, 11, 14) + SECOND + words(1, 7, 8)


def parse(payload, checksum=False):
    size = 19 + len(payload) + (4 if checksum else 0)
    header = struct.pack("<IBIIIH", 0, PREVIOUS_GTIDS_LOG_EVENT, 1, size, 123, 0)
    data = header + payload
    if checksum:
        data += struct.pack("<I", zlib.crc32(data))
    return BinLogPacketWrapper(
        from_packet=MysqlPacket(b"\0" + data, "utf8"),
        table_map={},
        ctl_connection=SimpleNamespace(charset="utf8", _get_dbms=lambda: "mysql"),
        mysql_version=(8, 0, 0),
        use_checksum=checksum,
        allowed_events={PreviousGtidsEvent},
        only_tables=None,
        ignored_tables=None,
        only_schemas=None,
        ignored_schemas=None,
        freeze_schema=False,
        ignore_decode_errors=False,
        verify_checksum=True,
        optional_meta_data=False,
        enable_logging=False,
    ).event


@pytest.mark.parametrize("checksum", [False, True])
@pytest.mark.parametrize(
    "payload, expected",
    [
        (words(0), ""),
        (SINGLE, f"{UUID}:1-5"),
        (words(1) + SID + words(1, 1, 2), f"{UUID}:1"),
        (
            words(1) + SID + words(1, MAX_END - 1, MAX_END),
            f"{UUID}:9223372036854775806",
        ),
        (MULTIPLE, f"{UUID}:1-5:8:11-13,abcdef01-2345-6789-abcd-ef0123456789:7"),
    ],
)
def test_previous_gtids(payload, expected, checksum, capsys):
    event = parse(payload, checksum)
    assert isinstance(event, PreviousGtidsEvent)
    assert event.packet.read_bytes == len(payload)
    assert event._is_event_valid is (True if checksum else None)
    assert event._previous_gtids == expected
    assert event._gtids == (expected.split(",") if expected else [])
    assert event._n_sid == len(event._gtids)
    assert GtidSet(event._previous_gtids).encoded() == payload
    assert repr(event) == f'<PreviousGtidsEvent "{expected}">'
    event.dump()
    assert f"previous_gtids: {expected}\n" in capsys.readouterr().out


@pytest.mark.parametrize("checksum", [False, True])
def test_truncated_payload(checksum):
    for length in range(len(MULTIPLE)):
        with pytest.raises(MalformedBinLogEvent):
            parse(MULTIPLE[:length], checksum)


@pytest.mark.parametrize(
    "payload",
    [
        words(2**64 - 1),
        words(1) + SID + words(2**64 - 1),
        words(1) + SID + words(0),
        SINGLE + b"\0",
        words(1) + SID + words(1, 0, 1),
        words(1) + SID + words(1, 4, 4),
        words(1) + SID + words(1, 5, 4),
        words(1) + SID + words(1, 1, MAX_END + 1),
        words(1) + SID + words(2, 1, 5, 4, 8),
    ],
)
def test_malformed_payload(payload):
    with pytest.raises(MalformedBinLogEvent):
        parse(payload)
