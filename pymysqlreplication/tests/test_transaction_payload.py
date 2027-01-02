"""Build transaction payloads from wire fields, without a recorded binlog."""

import struct
import zlib
from unittest.mock import Mock

import pytest
from packaging.version import Version
from pymysql.protocol import MysqlPacket

from pymysqlreplication import BinLogStreamReader
from pymysqlreplication.exceptions import MalformedBinLogEvent
from pymysqlreplication.event import QueryEvent, XidEvent
from pymysqlreplication.row_event import (
    TableMapEvent,
    WriteRowsEvent,
    UpdateRowsEvent,
    DeleteRowsEvent,
)
from pymysqlreplication.tests.base import PyMySQLReplicationTestCase

try:
    from compression import zstd
except ImportError:
    zstd = pytest.importorskip("pyzstd")


def event(kind, body, position=0, crc=False):
    size = 19 + len(body) + (4 if crc else 0)
    data = struct.pack("<IBIIIH", 123, kind, 1, size, position, 0) + body
    return data + struct.pack("<I", zlib.crc32(data)) if crc else data


def transaction():
    begin = event(2, bytes(14) + b"BEGIN")
    table = struct.pack("<Q", 7)
    mapping = event(19, table + b"\x01s\0\x01t\0\x01\x03\0\0")
    rows = table + b"\x02\0\x01\x01"
    first = struct.pack("<BI", 0, 10)
    second = struct.pack("<BI", 0, 20)
    return (
        begin
        + mapping
        + event(30, rows + first)
        + mapping
        + event(31, rows + b"\x01" + first + second)
        + mapping
        + event(32, rows + second)
        + event(16, struct.pack("<Q", 42))
    )


def integer(n):
    if n < 251:
        return bytes([n])
    if n <= 65535:
        return b"\xfc" + n.to_bytes(2, "little")
    return b"\xfd" + n.to_bytes(3, "little")


def field(tag, value):
    data = integer(value)
    return integer(tag) + integer(len(data)) + data


def payload(raw, codec=0, extra=b""):
    data = zstd.compress(raw) if codec == 0 else raw
    return (
        extra
        + field(2, codec)
        + field(3, len(raw))
        + field(1, len(data))
        + b"\0"
        + data
    )


def reader(*events, crc=False, **kwargs):
    stream = BinLogStreamReader({}, 22, log_pos=100, **kwargs)
    stream._BinLogStreamReader__connected_stream = True
    stream._BinLogStreamReader__connected_ctl = True
    stream._BinLogStreamReader__use_checksum = crc
    stream._ctl_connection = Mock(charset="utf8")
    stream._ctl_connection._get_dbms.return_value = "mysql"
    stream._stream_connection = Mock()
    stream._stream_connection._read_packet.side_effect = [
        MysqlPacket(b"\0" + data, "utf8") for data in events
    ] + [MysqlPacket(b"\xfe", "utf8")]
    return stream


@pytest.mark.parametrize("crc", [True, False])
def test_transaction(crc):
    stream = reader(
        event(40, payload(transaction()), 500, crc),
        crc=crc,
        verify_checksum=True,
        end_log_pos=500,
    )
    events = list(stream)
    assert list(map(type, events)) == [
        QueryEvent,
        TableMapEvent,
        WriteRowsEvent,
        TableMapEvent,
        UpdateRowsEvent,
        TableMapEvent,
        DeleteRowsEvent,
        XidEvent,
    ]
    assert events[0].query == "BEGIN"
    assert events[-1].xid == 42
    assert all(e._is_event_valid is None for e in events)
    assert list(events[2].rows[0]["values"].values()) == [10]
    assert list(events[4].rows[0]["after_values"].values()) == [20]
    assert list(events[6].rows[0]["values"].values()) == [20]
    assert stream.log_pos == 500
    assert stream._stream_connection._read_packet.call_count == 1


class TestMySQLPayload(PyMySQLReplicationTestCase):
    def test_compressed_dml(self):
        if self.isMariaDB() or Version(self.getMySQLVersion()) < Version("8.0.20"):
            self.skipTest("Requires MySQL 8.0.20+")
        self.execute("CREATE TABLE t (id INT PRIMARY KEY, v TEXT) ENGINE=InnoDB")
        self.execute("SET SESSION binlog_transaction_compression=ON")
        self.execute("BEGIN")
        self.execute("INSERT INTO t VALUES (1, REPEAT('a', 4096))")
        self.execute("UPDATE t SET id=2")
        self.execute("DELETE FROM t")
        self.execute("COMMIT")
        entries = self.execute("SHOW BINLOG EVENTS").fetchall()
        outer = next(entry for entry in entries if entry[2] == "Transaction_payload")
        filename, start, _, _, end, _ = outer
        self.stream.close()
        self.stream = BinLogStreamReader(
            self.database,
            server_id=1024,
            verify_checksum=True,
            only_events=[WriteRowsEvent, UpdateRowsEvent, DeleteRowsEvent, XidEvent],
        )
        assert isinstance(self.stream.fetchone(), WriteRowsEvent)
        assert self.stream.log_pos == start
        self.stream.close()
        self.stream = BinLogStreamReader(
            self.database,
            server_id=1024,
            resume_stream=True,
            log_file=filename,
            log_pos=start,
            end_log_pos=end,
            only_events=[WriteRowsEvent, UpdateRowsEvent, DeleteRowsEvent, XidEvent],
        )
        events = list(self.stream)
        assert self.stream.log_pos == end
        assert list(map(type, events)) == [
            WriteRowsEvent,
            UpdateRowsEvent,
            DeleteRowsEvent,
            XidEvent,
        ]
        assert 2 in events[1].rows[0]["after_values"].values()


def test_filtered_checkpoint_and_gtid():
    sid = "11111111-1111-1111-1111-111111111111"
    gtid = event(33, b"\0" + b"\x11" * 16 + struct.pack("<QB", 2, 2), 105)
    group = event(40, payload(transaction()), 500)
    stream = reader(
        gtid,
        group,
        auto_position=sid + ":1",
        only_events=[UpdateRowsEvent],
        end_log_pos=200,
    )
    row = stream.fetchone()
    assert row.table == "t"
    assert row.packet.log_pos == stream.log_pos == 105
    assert stream._executed_gtids is None
    assert stream.fetchone() is None
    assert stream.log_pos == 500
    stream._refresh_auto_position()
    assert stream.auto_position == sid + ":1-2"


def test_resume_and_continue():
    group = event(40, payload(transaction()), 500)
    stream = reader(group, only_events=[WriteRowsEvent])
    assert stream.fetchone().table == "t"
    stream.close()
    assert stream.log_pos == 100
    resumed = reader(
        group,
        event(16, struct.pack("<Q", 99), 600),
        ignored_events=[QueryEvent, TableMapEvent],
    )
    events = list(resumed)
    assert [e.packet.log_pos for e in events] == [100, 100, 100, 500, 600]
    assert [e.xid for e in events[-2:]] == [42, 99]


@pytest.mark.parametrize(
    "filters",
    [
        {"only_tables": ["other"]},
        {"ignored_schemas": ["s"]},
        {"skip_to_timestamp": 124},
    ],
)
def test_filtered_rows(filters):
    stream = reader(
        event(40, payload(transaction()), 500), only_events=[WriteRowsEvent], **filters
    )
    assert list(stream) == []
    assert stream.log_pos == 500


@pytest.mark.parametrize("size", [250, 251, 65535, 65536])
def test_length_boundaries_and_unknown_fields(size):
    raw = event(2, bytes(14) + b"x" * (size - 33))
    unknown = integer(256) + integer(251) + bytes(251)
    group = payload(raw, codec=255, extra=unknown)
    assert len(reader(event(40, group)).fetchone().query) == size - 33


def test_eight_byte_length_and_value():
    raw = transaction()
    data = zstd.compress(raw)
    size = b"\x01\xfe" + struct.pack("<Q", 9) + b"\xfe" + struct.pack("<Q", len(data))
    group = size + field(2, 0) + b"\0" + data
    assert len(list(reader(event(40, group)))) == 8


def test_optional_size_and_crc(caplog):
    data = zstd.compress(transaction())
    body = field(2, 0) + field(1, len(data)) + b"\0" + data
    packet = event(40, body, 500, True)
    damaged = packet[:-4] + bytes(4)
    stream = reader(damaged, crc=True, verify_checksum=True)
    assert len(list(stream)) == 8
    assert "CRC32 has failed for the event type 40" in caplog.text


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"\xfc",
        b"\xfb",
        b"\xff",
        b"\x01\x02\x01\0",
        b"\x01\x01\xfe",
        b"\x04\xfd\xff\xff\xff",
        field(1, 1) + b"\0x",
        field(2, 0) + b"\0x",
        field(2, 0) + payload(transaction()),
        payload(transaction())[:-1],
        payload(transaction(), codec=17),
        payload(b""),
        payload(bytes(18)),
        payload(bytes(19)),
        payload(event(40, b"")),
        payload(event(16, bytes(7))),
        payload(transaction()[:-1]),
        payload(transaction() + bytes(5)),
    ],
)
def test_malformed(body):
    stream = reader(event(40, body, 500))
    with pytest.raises(MalformedBinLogEvent):
        stream.fetchone()
    assert stream.log_pos == 100
    stream._stream_connection.close.assert_called_once()


@pytest.mark.parametrize(
    "change", ["truncate", "trailing", "corrupt", "small", "large"]
)
def test_bad_frame_or_size(change):
    raw = transaction()
    data = zstd.compress(raw)
    size = len(raw)
    if change == "truncate":
        data = data[:-1]
    elif change == "trailing":
        data += b"x"
    elif change == "corrupt":
        data = b"bad!"
    else:
        size += 1 if change == "large" else -1
    body = field(2, 0) + field(3, size) + field(1, len(data)) + b"\0" + data
    with pytest.raises(MalformedBinLogEvent):
        reader(event(40, body)).fetchone()


def test_output_limit(monkeypatch):
    monkeypatch.setattr("pymysqlreplication.transaction_payload.MAX_PAYLOAD_SIZE", 128)
    data = zstd.compress(bytes(100000))
    body = field(2, 0) + field(1, len(data)) + b"\0" + data
    for header in (b"", field(3, 100000)):
        with pytest.raises(MalformedBinLogEvent):
            reader(event(40, header + body)).fetchone()


def test_outer_truncation():
    with pytest.raises(MalformedBinLogEvent):
        reader(
            event(40, payload(transaction()), 500, True)[:-1],
            crc=True,
            verify_checksum=True,
        ).fetchone()


def test_no_decoder(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "compression", None)
    monkeypatch.setitem(sys.modules, "pyzstd", None)
    assert reader(event(16, bytes(8))).fetchone().xid == 0
    with pytest.raises(ImportError, match="mysql-replication"):
        reader(event(40, payload(transaction()))).fetchone()
