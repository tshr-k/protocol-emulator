"""Stream records: the record types and their byte format, shared by the model and the host tools.

The chip reports capture edges, PPS, STAMP, LATE and MATCH events as a compressed byte stream that the
host drains with READ_STREAM. Every record type here holds an absolute 48-bit time (OVERFLOW excepted);
the deltas exist only on the wire. Multi-byte fields are big-endian. Every record is a whole number of
16-bit words, the width of the buffer SRAM; the reserved bytes this needs are 0.

    First byte   Record         Bytes  Contents
    0x00-0x7F    short edge     2      delta 0-127, then pins
    0x82/84/86   long edge      4/6/8  low bits = delta byte count n (2, 4 or 6), then pins, then n delta bytes
    0xC0         SYNC           8      reserved byte, 48-bit time
    0xC1         PPS            8      reserved byte, 48-bit time
    0xC2/0xC3    STAMP E0/E1    10     reserved byte, 48-bit time, 16-bit X
    0xC4/0xC5    LATE E0/E1     8      reserved byte, 48-bit time
    0xC6         MATCH          8      reserved byte, 48-bit time
    0xC7         OVERFLOW       4      reserved byte, 16-bit count of dropped records, stopping at 0xFFFF

A delta counts from the previous record's time; records carrying an absolute time reset that base. A
SYNC comes straight after every OVERFLOW, because the dropped records moved the base. The encoder also
puts one in front of the first record and, once SYNC_INTERVAL records have passed since the last SYNC,
in front of the next one. `0x80` is never a record: READ_STREAM sends it when the buffer is empty, and
because records enter the buffer whole it only appears between records. All other first bytes are
reserved.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import IntEnum

from .consts import CAPTURE_PINS, COUNTER_BITS, COUNTER_MASK, DATA_BITS, NUM_ENGINES, SYNC_INTERVAL

# =========================================================================
# Wire format
# =========================================================================


class Tag(IntEnum):
    """First byte of each record with a fixed tag. Edges use the ranges below instead."""

    SYNC = 0xC0
    PPS = 0xC1
    STAMP_E0 = 0xC2
    STAMP_E1 = 0xC3
    LATE_E0 = 0xC4
    LATE_E1 = 0xC5
    MATCH = 0xC6
    OVERFLOW = 0xC7


EMPTY = 0x80             # READ_STREAM's filler byte when the buffer is empty
SHORT_DELTA_MAX = 0x7F   # short edge: the first byte is the delta itself
LONG_EDGE = 0x80         # long edge: 0x80 | n, with n the delta's byte count
LONG_DELTA_BYTES = (2, 4, 6)

HEAD_BYTES = 2           # the first byte, then pins (edges) or a reserved 0 (everything else)
TIME_BYTES = COUNTER_BITS // 8
X_BYTES = DATA_BITS // 8
OVERFLOW_BITS = 16
OVERFLOW_MAX = (1 << OVERFLOW_BITS) - 1


# =========================================================================
# Records
# =========================================================================


def _check_range(name: str, value: int, lo: int, hi: int) -> None:
    if not lo <= value <= hi:
        raise ValueError(f"{name} must be in {lo}..{hi}, got {value}")


def _check_time(time: int) -> None:
    _check_range("time", time, 0, COUNTER_MASK)


def _check_engine(engine: int) -> None:
    _check_range("engine", engine, 0, NUM_ENGINES - 1)


@dataclass(frozen=True)
class EdgeRecord:
    """A masked capture pin changed; `pins` is all of P0-P7 after the change."""

    time: int
    pins: int

    def __post_init__(self) -> None:
        _check_time(self.time)
        _check_range("pins", self.pins, 0, (1 << CAPTURE_PINS) - 1)


@dataclass(frozen=True)
class SyncRecord:
    """Absolute time, so a decoder can (re)establish the delta base."""

    time: int

    def __post_init__(self) -> None:
        _check_time(self.time)


@dataclass(frozen=True)
class PpsRecord:
    time: int  # counter value latched by the PPS edge

    def __post_init__(self) -> None:
        _check_time(self.time)


@dataclass(frozen=True)
class StampRecord:
    """Logged by TIME STAMP."""

    time: int
    x: int
    engine: int = 0

    def __post_init__(self) -> None:
        _check_time(self.time)
        _check_range("x", self.x, 0, (1 << DATA_BITS) - 1)
        _check_engine(self.engine)


@dataclass(frozen=True)
class LateRecord:
    """A `.at` instruction acted after its deadline."""

    time: int  # when the late action happened
    engine: int = 0

    def __post_init__(self) -> None:
        _check_time(self.time)
        _check_engine(self.engine)


@dataclass(frozen=True)
class MatchRecord:
    time: int  # when the matcher fired

    def __post_init__(self) -> None:
        _check_time(self.time)


@dataclass(frozen=True)
class OverflowRecord:
    """The buffer filled and `dropped` records were lost. Carries no time; a SYNC always follows it."""

    dropped: int

    def __post_init__(self) -> None:
        _check_range("dropped", self.dropped, 0, OVERFLOW_MAX)  # the count stops at OVERFLOW_MAX


TimedRecord = EdgeRecord | SyncRecord | PpsRecord | StampRecord | LateRecord | MatchRecord
Record = TimedRecord | OverflowRecord  # OVERFLOW is the only record with no time


class StreamError(ValueError):
    """Bytes that are not a valid stream: a reserved first byte, a nonzero reserved byte, an edge
    with no base, a cut-off record."""


# =========================================================================
# Encoder
# =========================================================================


def _delta_bytes(delta: int) -> int:
    return next(n for n in LONG_DELTA_BYTES if delta < 1 << (8 * n))


class Encoder:
    """Turns records into stream bytes, tracking the delta base and the SYNC schedule.

    One encoder per stream; feed it records in the order they enter the buffer. A SYNC goes in front of
    the first timed record, and in front of the next one once SYNC_INTERVAL records have passed since the
    last SYNC. It takes the time of the record it precedes, so an edge right after it has delta 0. An
    OVERFLOW goes through `overflow()` instead, which follows it straight away with a SYNC.
    """

    def __init__(self) -> None:
        self._base: int | None = None  # None = start of stream, before the first SYNC
        self._since_sync = 0           # records since the last SYNC

    def encode(self, record: TimedRecord) -> bytes:
        if isinstance(record, OverflowRecord):
            raise TypeError("an OVERFLOW needs the time of the SYNC after it: use overflow()")
        out = b""
        if not isinstance(record, SyncRecord) and (
            self._base is None or self._since_sync >= SYNC_INTERVAL
        ):
            out = self._encode_timed(SyncRecord(record.time))
        return out + self._encode_timed(record)

    def overflow(self, dropped: int, time: int) -> bytes:
        """An OVERFLOW for `dropped` lost records, then a SYNC at `time` (the cycle they enter the buffer).

        The count stops at OVERFLOW_MAX rather than wrapping. The dropped records moved the delta base,
        so the SYNC re-establishes it.
        """
        count = OverflowRecord(min(dropped, OVERFLOW_MAX)).dropped
        self._since_sync += 1
        head = bytes([Tag.OVERFLOW, 0]) + count.to_bytes(OVERFLOW_BITS // 8, "big")
        return head + self._encode_timed(SyncRecord(time))

    def _encode_timed(self, record: TimedRecord) -> bytes:
        match record:
            case EdgeRecord(time, pins):
                assert self._base is not None, "encode() puts a SYNC in front of the first edge"
                delta = (time - self._base) & COUNTER_MASK
                if delta <= SHORT_DELTA_MAX:
                    data = bytes([delta, pins])
                else:
                    n = _delta_bytes(delta)
                    data = bytes([LONG_EDGE | n, pins]) + delta.to_bytes(n, "big")
            case SyncRecord(time):
                data = _timed(Tag.SYNC, time)
            case PpsRecord(time):
                data = _timed(Tag.PPS, time)
            case StampRecord(time, x, engine):
                data = _timed(Tag.STAMP_E0 + engine, time) + x.to_bytes(X_BYTES, "big")
            case LateRecord(time, engine):
                data = _timed(Tag.LATE_E0 + engine, time)
            case MatchRecord(time):
                data = _timed(Tag.MATCH, time)
        self._base = record.time
        self._since_sync = 0 if isinstance(record, SyncRecord) else self._since_sync + 1
        return data


def _timed(tag: int, time: int) -> bytes:
    return bytes([tag, 0]) + time.to_bytes(TIME_BYTES, "big")


def encode(records: Iterable[Record]) -> bytes:
    """Encode a whole stream from its start, so that decode(encode(records)) gives the records back.

    Each OverflowRecord must be followed by the SyncRecord that comes with it.
    """
    enc = Encoder()
    out = bytearray()
    it = iter(records)
    for record in it:
        if isinstance(record, OverflowRecord):
            sync = next(it, None)
            if not isinstance(sync, SyncRecord):
                raise ValueError(f"{record} must be followed by its SyncRecord, got {sync}")  # noqa: TRY004
            out += enc.overflow(record.dropped, sync.time)
        else:
            out += enc.encode(record)
    return bytes(out)


# =========================================================================
# Decoder
# =========================================================================


def _is_short_edge(first: int) -> bool:
    return first <= SHORT_DELTA_MAX


def _is_long_edge(first: int) -> bool:
    return first in [LONG_EDGE | n for n in LONG_DELTA_BYTES]


def _is_edge(first: int) -> bool:
    return _is_short_edge(first) or _is_long_edge(first)


def _record_length(first: int) -> int | None:
    """Total bytes of the record starting with `first`; None if `first` is reserved."""
    if _is_short_edge(first):
        return HEAD_BYTES
    if _is_long_edge(first):
        return HEAD_BYTES + (first & ~LONG_EDGE)
    if first in (Tag.STAMP_E0, Tag.STAMP_E1):
        return HEAD_BYTES + TIME_BYTES + X_BYTES
    if first == Tag.OVERFLOW:
        return HEAD_BYTES + OVERFLOW_BITS // 8
    if first in (Tag.SYNC, Tag.PPS, Tag.LATE_E0, Tag.LATE_E1, Tag.MATCH):
        return HEAD_BYTES + TIME_BYTES
    return None


class Decoder:
    """Turns stream bytes back into records. Bytes can arrive in chunks split anywhere.

    Skips EMPTY filler between records. An edge needs a known base, so one that arrives before the
    first absolute-time record, or between an OVERFLOW and the SYNC after it, raises StreamError.
    Long edges with more delta bytes than needed are accepted.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self._base: int | None = None
        self._offset = 0  # stream offset of _buf[0], for error messages

    @property
    def pending(self) -> int:
        """Bytes of a record cut off at the end of the last chunk."""
        return len(self._buf)

    def feed(self, chunk: bytes) -> list[Record]:
        self._buf += chunk
        records: list[Record] = []
        pos = 0
        while pos < len(self._buf):
            first = self._buf[pos]
            if first == EMPTY:
                pos += 1
                continue
            length = _record_length(first)
            if length is None:
                raise StreamError(f"reserved first byte {first:#04x} at offset {self._offset + pos}")
            if pos + length > len(self._buf):
                break
            records.append(self._decode_one(bytes(self._buf[pos : pos + length]), self._offset + pos))
            pos += length
        del self._buf[:pos]
        self._offset += pos
        return records

    def _decode_one(self, data: bytes, offset: int) -> Record:
        first = data[0]
        if _is_edge(first):
            if self._base is None:
                raise StreamError(f"edge at offset {offset} has no time base (no SYNC since start/OVERFLOW)")
            delta = first if _is_short_edge(first) else int.from_bytes(data[HEAD_BYTES:], "big")
            record: Record = EdgeRecord((self._base + delta) & COUNTER_MASK, data[1])
            self._base = record.time
            return record
        if data[1] != 0:
            raise StreamError(f"reserved byte is {data[1]:#04x}, not 0, at offset {offset + 1}")
        if first == Tag.OVERFLOW:
            self._base = None
            return OverflowRecord(int.from_bytes(data[HEAD_BYTES:], "big"))

        time = int.from_bytes(data[HEAD_BYTES : HEAD_BYTES + TIME_BYTES], "big")
        if first == Tag.SYNC:
            record = SyncRecord(time)
        elif first == Tag.PPS:
            record = PpsRecord(time)
        elif first in (Tag.STAMP_E0, Tag.STAMP_E1):
            x = int.from_bytes(data[HEAD_BYTES + TIME_BYTES :], "big")
            record = StampRecord(time, x, first - Tag.STAMP_E0)
        elif first in (Tag.LATE_E0, Tag.LATE_E1):
            record = LateRecord(time, first - Tag.LATE_E0)
        elif first == Tag.MATCH:
            record = MatchRecord(time)
        else:
            raise AssertionError(f"_record_length() accepts {first:#04x} but nothing decodes it")
        self._base = time
        return record


def decode(data: bytes) -> list[Record]:
    """Decode a whole stream from its start. Raises StreamError if it ends partway through a record."""
    dec = Decoder()
    records = dec.feed(data)
    if dec.pending:
        raise StreamError(f"stream ends partway through a record ({dec.pending} bytes left over)")
    return records
