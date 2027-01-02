"""Exercise the MariaDB dump request and reconnect through the packet parser."""

import struct
from unittest.mock import Mock, patch

import pymysql
import pytest
from pymysql.protocol import MysqlPacket

from pymysqlreplication import BinLogStreamReader
from pymysqlreplication.constants import BINLOG
from pymysqlreplication.event import XidEvent
from pymysqlreplication.row_event import WriteRowsEvent
from .base import PyMySQLReplicationTestCase


def packet(kind, payload, server=1, position=0):
    header = struct.pack("<BIBIIIH", 0, 1, kind, server, 19 + len(payload), position, 0)
    return MysqlPacket(header + payload, "utf8")


def gtid(seq, domain=0, server=1, flags=0):
    return packet(
        BINLOG.MARIADB_GTID_EVENT, struct.pack("<QIB", seq, domain, flags), server
    )


def query(sql):
    return packet(BINLOG.QUERY_EVENT, bytes(14) + sql.encode())


def xid(value, position=0):
    return packet(BINLOG.XID_EVENT, struct.pack("<Q", value), position=position)


def lost():
    return pymysql.OperationalError(2013, "connection lost")


def stream(packets, **options):
    connection = Mock()
    connection.get_server_info.return_value = "10.11-MariaDB"
    connection.cursor.return_value.fetchone.return_value = None
    connection._read_packet.side_effect = packets + [MysqlPacket(b"\xfe", "utf8")]
    reader = BinLogStreamReader(
        {},
        server_id=123,
        is_mariadb=True,
        only_events=[XidEvent],
        pymysql_wrapper=Mock(return_value=connection),
        **options,
    )
    returned = [event.xid for event in reader]
    requests = [call[0][0] for call in connection._write_bytes.call_args_list]
    states = [
        call[0][1][0]
        for call in connection.cursor.return_value.execute.call_args_list
        if call[0][0] == "SET @slave_connect_state = %s"
    ]
    return returned, requests, states


def dump(name="", position=4, flags=1):
    filename = name.encode()
    return (
        (11 + len(filename)).to_bytes(3, "little")
        + b"\x00\x12"  # sequence ID and COM_BINLOG_DUMP
        + position.to_bytes(4, "little")
        + flags.to_bytes(2, "little")
        + (123).to_bytes(4, "little")
        + filename
    )


def test_resume_across_rotation_and_disconnect():
    name = "mysqld-bin.000003"
    new_name = "mysqld-bin.000004"
    rotate = packet(BINLOG.ROTATE_EVENT, struct.pack("<Q", 4) + new_name.encode())
    events, requests, states = stream(
        [xid(1, 1200), lost(), rotate, lost(), xid(2, 300), lost()],
        resume_stream=True,
        log_file=name,
        log_pos=1146,
    )
    assert events == [1, 2]
    assert requests == [
        dump(name, 1146),
        dump(name, 1200),
        dump(new_name),
        dump(new_name, 300),
    ]
    assert states == []


@pytest.mark.parametrize(
    "blocking,annotate,flags",
    [(True, False, 0), (False, False, 1), (True, True, 2), (False, True, 3)],
)
def test_encoded_filename_length_and_flags(blocking, annotate, flags):
    _, requests, _ = stream(
        [],
        resume_stream=True,
        log_file="bin-é",
        log_pos=2**32 - 1,
        blocking=blocking,
        annotate_rows_event=annotate,
    )
    assert requests == [dump("bin-é", 2**32 - 1, flags)]


def test_default_start_and_disabled_resume():
    assert stream([])[1] == [dump()]
    assert stream([], log_file="bin", log_pos=123)[1] == [dump("bin")]


def test_empty_gtid_start_takes_precedence_over_file_after_rotate():
    rotate = packet(BINLOG.ROTATE_EVENT, struct.pack("<Q", 4) + b"new-bin")
    _, requests, states = stream(
        [gtid(1), xid(1), rotate, lost()],
        auto_position="",
        resume_stream=True,
        log_file="ignored",
        log_pos=123,
    )
    assert requests == [dump(), dump()]
    assert states == ["", "0-1-1"]


def test_filtered_groups_and_domain_server_change():
    events, requests, states = stream(
        [
            gtid(6),
            xid(1),
            lost(),
            gtid(7, server=2),
            query("INSERT INTO t VALUES (1)"),
            lost(),
            gtid(7, server=2),
            xid(2),
            gtid(9, domain=3, flags=0x29),
            query("CREATE TABLE t (id INT)"),
            lost(),
            gtid(10, domain=3),
            lost(),
        ],
        auto_position="0-1-5,2-1-8",
        resume_stream=True,
        log_file="ignored",
        log_pos=123,
    )
    assert events == [1, 2]
    assert requests == [dump()] * 5
    assert states == [
        "0-1-5,2-1-8",
        "0-1-6,2-1-8",
        "0-1-6,2-1-8",
        "0-2-7,2-1-8,3-1-9",
        "0-2-7,2-1-8,3-1-9",
    ]


@pytest.mark.parametrize("end", ["COMMIT", "ROLLBACK"])
def test_implicit_transaction_and_savepoint(end):
    _, _, states = stream(
        [
            gtid(6, flags=4),
            query("ROLLBACK TO SAVEPOINT s"),
            lost(),
            gtid(6, flags=4),
            query(end),
            lost(),
        ],
        auto_position="0-1-5",
    )
    assert states == ["0-1-5", "0-1-5", "0-1-6"]


class TestMariaDBResume(PyMySQLReplicationTestCase):
    def setUp(self):
        super().setUp()
        if not self.isMariaDB():
            self.conn_control.close()
            self.skipTest("MariaDB replication protocol")
        self.execute("CREATE TABLE t (id INT PRIMARY KEY) ENGINE=InnoDB")
        self.execute("INSERT INTO t VALUES (1)")
        self.conn_control.commit()

    def insert(self, value):
        self.execute_with_args("INSERT INTO t VALUES (%s)", (value,))
        self.conn_control.commit()

    def read_id(self):
        event = self.stream.fetchone()
        self.assertIsInstance(event, WriteRowsEvent)
        return next(iter(event.rows[0]["values"].values()))

    def test_file_position(self):
        name, pos = self.execute("SHOW MASTER STATUS").fetchone()[:2]
        self.insert(2)
        self.execute("FLUSH LOGS")
        self.insert(3)
        self.stream = BinLogStreamReader(
            self.database,
            server_id=1024,
            is_mariadb=True,
            only_events=[WriteRowsEvent],
            resume_stream=True,
            log_file=name,
            log_pos=pos,
        )
        self.assertEqual(self.read_id(), 2)
        self.assertEqual(self.read_id(), 3)
        self.assertNotEqual(self.stream.log_file, name)
        self.assertIsNone(self.stream.fetchone())

    def test_gtid_replays_only_unfinished_group(self):
        start = self.execute("SELECT @@global.gtid_binlog_pos").fetchone()[0]
        self.insert(2)
        self.insert(3)
        self.stream = BinLogStreamReader(
            self.database,
            server_id=1024,
            is_mariadb=True,
            auto_position=start,
            only_events=[WriteRowsEvent],
        )
        self.assertEqual(self.read_id(), 2)
        self.assertEqual(self.read_id(), 3)
        # Break the stream after the row but before its XID.
        with patch.object(
            self.stream._stream_connection, "_read_packet", side_effect=lost()
        ):
            self.assertEqual(self.read_id(), 3)
        self.assertIsNone(self.stream.fetchone())
