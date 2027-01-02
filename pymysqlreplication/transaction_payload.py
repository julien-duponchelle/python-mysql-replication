"""MySQL TRANSACTION_PAYLOAD_EVENT framing and bounded decompression."""

import struct

from pymysql.protocol import MysqlPacket

from .constants import BINLOG
from .event import BinLogEvent
from .exceptions import MalformedBinLogEvent


MAX_WINDOW_LOG = 28
MAX_PAYLOAD_SIZE = 1 << MAX_WINDOW_LOG  # 256 MiB
PAYLOAD_SIZE = 1
COMPRESSION_TYPE = 2
UNCOMPRESSED_SIZE = 3
ZSTD = 0
NONE = 255


def _decompress(data, limit):
    try:
        from compression import zstd
    except ImportError:
        try:
            import pyzstd as zstd
        except ImportError as exc:
            raise ImportError(
                "Zstandard binlog transactions require Python 3.14+ with "
                "compression.zstd or pip install 'mysql-replication[zstd]'"
            ) from exc
        decoder = zstd.ZstdDecompressor(
            option={zstd.DParameter.windowLogMax: MAX_WINDOW_LOG}
        )
    else:
        decoder = zstd.ZstdDecompressor(
            options={zstd.DecompressionParameter.window_log_max: MAX_WINDOW_LOG}
        )

    try:
        raw = decoder.decompress(data, limit + 1)
    except zstd.ZstdError as exc:
        raise MalformedBinLogEvent("Invalid Zstandard transaction") from exc
    if not decoder.eof or decoder.unused_data or len(raw) > limit:
        raise MalformedBinLogEvent("Incomplete, trailing or oversized Zstandard data")
    return raw


def _integer(packet):
    try:
        value = packet.read_length_encoded_integer()
    except (IndexError, struct.error) as exc:
        raise MalformedBinLogEvent("Truncated payload integer") from exc
    if value is None:
        raise MalformedBinLogEvent("Invalid payload integer")
    return value


def _decode(body):
    packet = MysqlPacket(body, "binary")
    fields = {}
    while True:
        tag = _integer(packet)
        if tag == 0:
            break
        length = _integer(packet)
        end = packet._position + length
        if end > len(body):
            raise MalformedBinLogEvent("Truncated transaction payload field")
        if tag in (PAYLOAD_SIZE, COMPRESSION_TYPE, UNCOMPRESSED_SIZE):
            if tag in fields:
                raise MalformedBinLogEvent("Duplicate transaction payload field")
            fields[tag] = _integer(packet)
            if packet._position != end:
                raise MalformedBinLogEvent("Invalid transaction payload field length")
        else:
            packet.advance(length)

    data = packet.read_all()
    if fields.get(PAYLOAD_SIZE) != len(data):
        raise MalformedBinLogEvent("Missing or incorrect transaction payload size")
    size = fields.get(UNCOMPRESSED_SIZE)
    if size is not None and size > MAX_PAYLOAD_SIZE:
        raise MalformedBinLogEvent("Transaction exceeds decompression limit")
    codec = fields.get(COMPRESSION_TYPE)
    if codec == ZSTD:
        data = _decompress(data, size if size is not None else MAX_PAYLOAD_SIZE)
    elif codec != NONE:
        raise MalformedBinLogEvent(
            "Unsupported transaction compression type %r" % codec
        )
    if (
        not data
        or len(data) > MAX_PAYLOAD_SIZE
        or (size is not None and size != len(data))
    ):
        raise MalformedBinLogEvent("Invalid uncompressed transaction size")
    return data


class TransactionPayloadEvent(BinLogEvent):
    """Expose one inner packet at a time so row parsing sees earlier table maps."""

    def __init__(self, from_packet, event_size, *args, **kwargs):
        if (
            len(from_packet.get_all_data()) != from_packet.event_size + 1
            or event_size < 0
        ):
            raise MalformedBinLogEvent("Invalid transaction payload event length")
        super().__init__(from_packet, event_size, *args, **kwargs)
        self.data = _decode(from_packet.read(event_size))
        self.offset = 0
        # Check all boundaries before exposing any part of a truncated group.
        offset = 0
        while offset < len(self.data):
            if len(self.data) - offset < 19:
                raise MalformedBinLogEvent("Truncated inner event header")
            kind, size = struct.unpack_from("<B4xI", self.data, offset + 4)
            if size < 19 or size > len(self.data) - offset:
                raise MalformedBinLogEvent("Invalid inner event length")
            if kind in (
                BINLOG.TRANSACTION_PAYLOAD_EVENT,
                BINLOG.ROTATE_EVENT,
                BINLOG.FORMAT_DESCRIPTION_EVENT,
                BINLOG.GTID_LOG_EVENT,
            ):
                raise MalformedBinLogEvent("Invalid event inside transaction payload")
            offset += size

    def next_packet(self):
        size = struct.unpack_from("<I", self.data, self.offset + 9)[0]
        end = self.offset + size
        packet = MysqlPacket(b"\0" + self.data[self.offset : end], self.packet.charset)
        self.offset = end
        return packet, end == len(self.data)
