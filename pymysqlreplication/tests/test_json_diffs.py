import io
import struct
from types import SimpleNamespace

import pytest
from pymysql.protocol import MysqlPacket

from pymysqlreplication.column import Column
from pymysqlreplication.constants import BINLOG, FIELD_TYPE, NONE_SOURCE
from pymysqlreplication.json_binary import JsonDiff, JsonDiffOperation
from pymysqlreplication.packet import BinLogPacketWrapper
from pymysqlreplication.row_event import PartialUpdateRowsEvent
from pymysqlreplication.table import Table

REPLACE = b"\x00\x03$.a\x03\x05\x2a\x00"  # 42
INSERT = b"\x01\x03$.b\x02\x04\x00"  # JSON null
REMOVE = b"\x02\x03$.a"
ARRAY = b"\x02\x01\x00\x07\x00\x05\x07\x00"  # [7]


def column(data):
    return struct.pack("<I", len(data)) + data


def packet(body, table_map=None):
    header = struct.pack(
        "<BIBIIIH", 0, 0, BINLOG.PARTIAL_UPDATE_ROWS_EVENT, 1, 19 + len(body), 0, 0
    )
    return BinLogPacketWrapper(
        MysqlPacket(header + body, "utf8"),
        table_map=table_map,
        ctl_connection=SimpleNamespace(charset="utf8", _get_dbms=lambda: "mysql"),
        mysql_version=(8, 0, 30),
        use_checksum=False,
        allowed_events=[PartialUpdateRowsEvent] if table_map else [],
        only_tables=None,
        ignored_tables=None,
        only_schemas=None,
        ignored_schemas=None,
        freeze_schema=False,
        ignore_decode_errors=False,
        verify_checksum=False,
        optional_meta_data=False,
        enable_logging=False,
    )


def decode(data):
    return packet(column(data)).read_binary_json(4, True)


def test_order_and_repeated_paths():
    diffs = decode(REPLACE + INSERT + REMOVE + b"\x02\x03$.b")
    assert [(d.op, d.path, d.value) for d in diffs] == [
        (JsonDiffOperation.Replace, b"$.a", 42),
        (JsonDiffOperation.Insert, b"$.b", None),
        (JsonDiffOperation.Remove, b"$.a", None),
        (JsonDiffOperation.Remove, b"$.b", None),
    ]
    assert "$.a" in repr(diffs)
    assert "42" in str(diffs[0])


@pytest.mark.parametrize(
    "data, op, value",
    [
        (REPLACE, JsonDiffOperation.Replace, 42),
        (INSERT, JsonDiffOperation.Insert, None),
        (REMOVE, JsonDiffOperation.Remove, None),
    ],
)
def test_single_diff(data, op, value):
    diff = decode(data)
    assert isinstance(diff, JsonDiff)
    assert (diff.op, diff.path, diff.value) == (op, data[2:5], value)


@pytest.mark.parametrize("prefix, width", [(252, 2), (253, 3), (254, 8)])
def test_length_encoded_fields(prefix, width):
    path = b"$." + b"x" * 250
    value = b"\x0c\xfa\x01" + b"y" * 250

    def field(data):
        return bytes([prefix]) + len(data).to_bytes(width, "little") + data

    diff, last = decode(b"\x01" + field(path) + field(value) + REMOVE)
    assert (diff.path, diff.value) == (path, b"y" * 250)
    assert last.op == JsonDiffOperation.Remove


@pytest.mark.parametrize(
    "invalid",
    [
        b"\x03",
        b"\x02",
        b"\x02\xfb",
        b"\x02\xff",
        b"\x02\xfc\x01",
        b"\x02\xfd\x01",
        b"\x02\xfe\x01",
        REMOVE[:-1],
        REPLACE[:5],
        REPLACE[:5] + b"\x00",
        REPLACE[:5] + b"\xfb",
        REPLACE[:-1],
    ],
)
def test_invalid_trailing_diff(invalid):
    reader = packet(column(REPLACE + invalid) + column(REMOVE))
    with pytest.raises(ValueError):
        reader.read_binary_json(4, True)
    assert reader.read_binary_json(4, True).op == JsonDiffOperation.Remove


def test_short_column_read():
    reader = packet(b"")
    reader.packet = io.BytesIO(column(REPLACE + REMOVE)[:-1])
    with pytest.raises(ValueError, match="Truncated JSON diff vector"):
        reader.read_binary_json(4, True)


def test_partial_rows_preserve_column_and_row_boundaries():
    columns = [
        Column(name=name, type=FIELD_TYPE.JSON, unsigned=False, length_size=4)
        for name in ("a", "b", "c")
    ]
    table = Table(1, "db", "t", columns, primary_key="")
    # Table ID, flags, extra data length, column count and both column bitmaps.
    header = struct.pack("<QHBBB", 1, 2, 3, 7, 7)
    before = b"\x00" + column(ARRAY) * 3
    nested = b"\x00\x03$.x\x08" + ARRAY
    # All columns partial, third SQL NULL. Second column has an empty vector.
    first = b"\x01\x07\x04" + column(nested + REMOVE) + column(b"")
    # Only the middle column is partial.
    second = b"\x01\x02\x00" + column(ARRAY) + column(INSERT + REPLACE) + column(ARRAY)
    reader = packet(header + before + first + before + second, {1: table})
    row1, row2 = reader.event.rows
    assert row1["after_values"]["a"][0].value == [7]
    assert row1["after_values"]["b"] is row1["after_values"]["c"] is None
    assert row1["after_none_sources"] == {
        "b": NONE_SOURCE.JSON_PARTIAL_UPDATE,
        "c": NONE_SOURCE.NULL,
    }
    assert row2["before_values"] == {"a": [7], "b": [7], "c": [7]}
    assert row2["after_values"]["a"] == row2["after_values"]["c"] == [7]
    assert [d.path for d in row2["after_values"]["b"]] == [b"$.b", b"$.a"]
    assert reader.read_bytes == reader.event.event_size
