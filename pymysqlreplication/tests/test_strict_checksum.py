"""Exercise checksum handling with real PyMySQL packets and event decoders."""

import struct
import zlib
from unittest.mock import Mock

import pytest
from pymysql.protocol import MysqlPacket

from pymysqlreplication import BinLogStreamReader, constants, exceptions
from pymysqlreplication.event import XidEvent


XID = struct.pack("<Q", 42)
ROTATE = struct.pack("<Q", 4) + b"mysql-bin.000002"
FDE = struct.pack("<H50sIB", 4, b"8.0.35", 0, 19) + b"\x00\x0d\x01"
SID = "11111111-2222-3333-4444-555555555555"
GTID = struct.pack("<B16sQB", 1, bytes.fromhex(SID.replace("-", "")), 6, 2)


def packet(kind=constants.XID_EVENT, body=XID, pos=100, damage=None):
    size = 19 + len(body) + (0 if damage == "absent" else 4)
    data = struct.pack("<IBIIIH", 0, kind, 1, size, pos, 0) + body
    if damage != "absent":
        data += struct.pack("<I", zlib.crc32(data))
    if damage == "truncated":
        data = data[:-4]
    elif damage == "payload":
        data = data[:19] + bytes([data[19] ^ 1]) + data[20:]
    elif damage == "footer":
        data = data[:-1] + bytes([data[-1] ^ 1])
    elif damage == "extra":
        data += b"x"
    return MysqlPacket(b"\0" + data, "utf8")


@pytest.fixture
def reader():
    streams = []

    def make(*packets, mode="strict", enabled=True, **kwargs):
        stream = BinLogStreamReader(
            {},
            server_id=1,
            log_file="mysql-bin.000001",
            log_pos=4,
            verify_checksum=mode,
            **kwargs,
        )
        stream._stream_connection = Mock()
        stream._stream_connection._read_packet.side_effect = [
            *packets,
            MysqlPacket(b"\xfe", "utf8"),
        ]
        stream._ctl_connection = Mock(charset="utf8")
        stream._ctl_connection._get_dbms.return_value = "mysql"
        stream._BinLogStreamReader__connected_stream = True
        stream._BinLogStreamReader__connected_ctl = True
        stream._BinLogStreamReader__use_checksum = enabled
        streams.append(stream)
        return stream

    yield make
    for stream in streams:
        stream.close()


@pytest.mark.parametrize("mode, valid", [(False, None), (True, False)])
def test_boolean_modes_still_return_corrupt_event(reader, mode, valid):
    stream = reader(packet(damage="footer"), mode=mode)
    event = stream.fetchone()
    assert event.xid == 42
    assert event._is_event_valid is valid
    assert stream.log_pos == 100


def test_disabled_server_checksum(reader):
    event = reader(packet(damage="absent"), enabled=False).fetchone()
    assert event.xid == 42
    assert event._is_event_valid is None


@pytest.mark.parametrize(
    "damage", ["payload", "footer", "absent", "truncated", "extra"]
)
def test_failure_stops_reader_before_next_packet(reader, damage):
    stream = reader(packet(damage=damage), packet(pos=200), end_log_pos=100)
    with pytest.raises(exceptions.BinLogChecksumError, match="CRC32"):
        stream.fetchone()
    assert stream.log_pos == 4
    assert not stream.is_past_end_log_pos
    with pytest.raises(exceptions.BinLogChecksumError):
        stream.fetchone()
    stream.close()
    with pytest.raises(exceptions.BinLogChecksumError):
        next(iter(stream))
    assert stream._stream_connection._read_packet.call_count == 1


def test_header_without_footer(reader):
    stream = reader(packet(constants.STOP_EVENT, b"", damage="absent"))
    with pytest.raises(exceptions.BinLogChecksumError):
        stream.fetchone()
    assert stream.log_pos == 4


def test_filtered_event_still_checked(reader):
    stream = reader(
        packet(constants.QUERY_EVENT, b"invalid", damage="footer"),
        packet(),
        only_events=[XidEvent],
    )
    with pytest.raises(exceptions.BinLogChecksumError):
        stream.fetchone()
    assert stream.log_pos == 4


@pytest.mark.parametrize(
    "kind, body",
    [
        (constants.FORMAT_DESCRIPTION_EVENT, FDE),
        (constants.ROTATE_EVENT, ROTATE),
        (constants.TABLE_MAP_EVENT, b"invalid"),
    ],
)
def test_corrupt_metadata_rejected_before_decoding(reader, kind, body):
    stream = reader(packet(kind, body, damage="footer"))
    stream.table_map[1] = "old"
    with pytest.raises(exceptions.BinLogChecksumError):
        stream.fetchone()
    assert stream.table_map == {1: "old"}
    assert stream.mysql_version == (0, 0, 0)
    assert stream._BinLogStreamReader__post_header_lengths is None
    assert (stream.log_file, stream.log_pos) == ("mysql-bin.000001", 4)
    stream._ctl_connection._get_dbms.assert_not_called()


def test_valid_metadata_and_commit(reader):
    stream = reader(
        packet(constants.ROTATE_EVENT, ROTATE),
        packet(constants.FORMAT_DESCRIPTION_EVENT, FDE),
        packet(pos=200),
    )
    stream.table_map[1] = "old"
    assert stream.fetchone().next_binlog == "mysql-bin.000002"
    assert stream.table_map == {}
    assert stream.fetchone().checksum_algorithm == 1
    assert stream.mysql_version == (8, 0, 35)
    event = stream.fetchone()
    assert event.xid == 42
    assert event._is_event_valid is True
    assert stream.log_pos == 200


def test_replay_from_committed_gtids_after_corrupt_commit(reader):
    def transaction(damage):
        return reader(
            packet(constants.GTID_LOG_EVENT, GTID),
            packet(pos=200, damage=damage),
            only_events=[XidEvent],
            auto_position=f"{SID}:1-5",
        )

    stream = transaction("footer")
    with pytest.raises(exceptions.BinLogChecksumError):
        stream.fetchone()
    assert stream.log_pos == 100
    assert stream._pending_gtid == f"{SID}:6"
    assert stream._executed_gtids is None
    assert stream.auto_position == f"{SID}:1-5"
    stream.close()

    restarted = transaction(None)
    assert restarted.fetchone().xid == 42
    assert restarted._pending_gtid is None
    assert str(restarted._executed_gtids) == f"{SID}:1-6"
