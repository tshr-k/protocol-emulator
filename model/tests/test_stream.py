import random

import pytest

from model import stream
from model.consts import COUNTER_MASK, SYNC_INTERVAL

BASE = 1000
BASE_SYNC = bytes.fromhex("c0 00 0000000003e8")  # SYNC at BASE


def _sync(time: int) -> bytes:
    return bytes([stream.Tag.SYNC, 0]) + time.to_bytes(6, "big")


# =========================================================================
# Byte format
# =========================================================================


@pytest.mark.parametrize(
    ("record", "wire"),
    [
        # Short edges: the first byte is the delta
        (stream.EdgeRecord(BASE, 0x5A), "00 5a"),            # delta 0: same cycle as the SYNC
        (stream.EdgeRecord(BASE + 1, 0x01), "01 01"),
        (stream.EdgeRecord(BASE + 127, 0xFF), "7f ff"),      # largest short delta
        # Long edges: 0x80 | byte count, then pins, then the delta
        (stream.EdgeRecord(BASE + 128, 0x00), "82 00 0080"),   # smallest long delta
        (stream.EdgeRecord(BASE + 255, 0x80), "82 80 00ff"),
        (stream.EdgeRecord(BASE + 256, 0x01), "82 01 0100"),
        (stream.EdgeRecord(BASE + 0xFFFF, 0x02), "82 02 ffff"),
        (stream.EdgeRecord(BASE + 0x10000, 0x02), "84 02 00010000"),
        (stream.EdgeRecord(BASE + 0xFFFFFFFF, 0x02), "84 02 ffffffff"),
        (stream.EdgeRecord(BASE + 0x100000000, 0x02), "86 02 000100000000"),
        (stream.EdgeRecord((BASE + COUNTER_MASK) & COUNTER_MASK, 0x03), "86 03 ffffffffffff"),  # max delta
        # Absolute-time records
        (stream.SyncRecord(0x0102030405AB), "c0 00 0102030405ab"),
        (stream.PpsRecord(0xFFFFFFFFFFFF), "c1 00 ffffffffffff"),
        (stream.StampRecord(0x10, 0xBEEF, engine=0), "c2 00 000000000010 beef"),
        (stream.StampRecord(0x10, 0x0001, engine=1), "c3 00 000000000010 0001"),
        (stream.LateRecord(0x2000, engine=0), "c4 00 000000002000"),
        (stream.LateRecord(0x2000, engine=1), "c5 00 000000002000"),
        (stream.MatchRecord(0x0A0B0C), "c6 00 0000000a0b0c"),
    ],
)
def test_reference_encodings(record, wire):
    data = BASE_SYNC + bytes.fromhex(wire)
    assert stream.encode([stream.SyncRecord(BASE), record]) == data
    assert stream.decode(data) == [stream.SyncRecord(BASE), record]


def test_delta_counts_from_previous_record():
    records = [
        stream.SyncRecord(BASE),
        stream.EdgeRecord(BASE + 10, 1),
        stream.StampRecord(BASE + 50, 7),  # absolute time: resets the base
        stream.EdgeRecord(BASE + 60, 2),
        stream.EdgeRecord(BASE + 60 + 200, 3),
    ]
    data = stream.encode(records)
    assert data == BASE_SYNC + bytes.fromhex("0a 01  c2 00 00000000041a 0007  0a 02  82 03 00c8")
    assert stream.decode(data) == records


def test_delta_wraps_with_counter():
    records = [stream.SyncRecord(COUNTER_MASK - 1), stream.EdgeRecord(3, 0x11)]
    data = stream.encode(records)
    assert data == _sync(COUNTER_MASK - 1) + bytes.fromhex("05 11")
    assert stream.decode(data) == records


# =========================================================================
# SYNC schedule
# =========================================================================


@pytest.mark.parametrize(
    "first", [stream.EdgeRecord(500, 1), stream.StampRecord(500, 2), stream.PpsRecord(500)]
)
def test_sync_at_start(first):
    data = stream.encode([first])
    assert data[:8] == _sync(500)
    assert stream.decode(data) == [stream.SyncRecord(500), first]


def test_no_extra_sync_when_stream_starts_with_one():
    assert stream.encode([stream.SyncRecord(BASE)]) == BASE_SYNC


def test_overflow_is_followed_straight_away_by_sync():
    enc = stream.Encoder()
    assert enc.encode(stream.EdgeRecord(5, 1)) == _sync(5) + bytes.fromhex("00 01")
    assert enc.overflow(0x1234, 900) == bytes.fromhex("c7 00 1234") + _sync(900)
    assert enc.encode(stream.EdgeRecord(910, 2)) == bytes.fromhex("0a 02")  # delta from the SYNC


@pytest.mark.parametrize(
    ("dropped", "wire"), [(1, "0001"), (0xFFFF, "ffff"), (0x10000, "ffff"), (10**6, "ffff")]
)
def test_overflow_count_stops_at_max(dropped, wire):
    assert stream.Encoder().overflow(dropped, 0)[:4] == bytes.fromhex("c7 00" + wire)


def test_overflow_record_round_trip():
    records = [
        stream.SyncRecord(BASE),
        stream.EdgeRecord(BASE + 1, 1),
        stream.OverflowRecord(3),
        stream.SyncRecord(BASE + 500),
        stream.EdgeRecord(BASE + 500, 2),
    ]
    data = stream.encode(records)
    assert data == BASE_SYNC + bytes.fromhex("01 01  c7 00 0003") + _sync(BASE + 500) + bytes.fromhex("00 02")
    assert stream.decode(data) == records


def test_overflow_needs_sync():
    with pytest.raises(TypeError, match="overflow"):
        stream.Encoder().encode(stream.OverflowRecord(1)) # type: ignore
    with pytest.raises(ValueError, match="followed by its SyncRecord"):
        stream.encode([stream.OverflowRecord(1), stream.EdgeRecord(0, 0)])
    with pytest.raises(ValueError, match="followed by its SyncRecord"):
        stream.encode([stream.OverflowRecord(1)])


def test_sync_every_interval():
    edges = [stream.EdgeRecord(t, t & 0xFF) for t in range(2 * SYNC_INTERVAL + 1)]
    decoded = stream.decode(stream.encode(edges))
    sync_positions = [i for i, r in enumerate(decoded) if isinstance(r, stream.SyncRecord)]
    # SYNC, then SYNC_INTERVAL records, then the next SYNC
    assert sync_positions == [0, SYNC_INTERVAL + 1, 2 * (SYNC_INTERVAL + 1)]
    assert [r for r in decoded if not isinstance(r, stream.SyncRecord)] == edges


def test_explicit_sync_restarts_interval():
    enc = stream.Encoder()
    enc.encode(stream.EdgeRecord(0, 0))
    for t in range(1, SYNC_INTERVAL):
        enc.encode(stream.EdgeRecord(t, 0))
    enc.encode(stream.SyncRecord(SYNC_INTERVAL))
    for t in range(SYNC_INTERVAL + 1, 2 * SYNC_INTERVAL + 1):
        assert len(enc.encode(stream.EdgeRecord(t, 0))) == 2  # no SYNC inserted


# =========================================================================
# Decoder
# =========================================================================


def test_empty_filler_between_records_is_skipped():
    data = b"\x80\x80" + BASE_SYNC + b"\x80" + bytes.fromhex("05 01") + b"\x80\x80\x80"
    assert stream.decode(data) == [stream.SyncRecord(BASE), stream.EdgeRecord(BASE + 5, 1)]
    assert stream.decode(b"\x80" * 10) == []


def test_0x80_inside_record_is_data():
    records = [stream.SyncRecord(0x808080808080), stream.EdgeRecord(0x808080808080 + 0x80, 0x80)]
    data = stream.encode(records)
    assert data == bytes.fromhex("c0 00 808080808080  82 80 0080")
    assert stream.decode(data) == records


def test_long_edge_with_extra_delta_bytes_is_accepted():
    assert stream.decode(BASE_SYNC + bytes.fromhex("84 07 00000005")) == [
        stream.SyncRecord(BASE),
        stream.EdgeRecord(BASE + 5, 7),
    ]


def test_decoder_holds_cut_off_record():
    dec = stream.Decoder()
    assert dec.feed(BASE_SYNC[:4]) == []
    assert dec.pending == 4
    assert dec.feed(BASE_SYNC[4:] + bytes.fromhex("84 09 12")) == [stream.SyncRecord(BASE)]
    assert dec.pending == 3
    assert dec.feed(bytes.fromhex("345678")) == [stream.EdgeRecord(BASE + 0x12345678, 9)]
    assert dec.pending == 0


@pytest.mark.parametrize("first", [0x81, 0x83, 0x85, *range(0x87, 0xC0), *range(0xC8, 0x100)])
def test_reserved_first_byte(first):
    with pytest.raises(stream.StreamError, match="reserved"):
        stream.decode(BASE_SYNC + bytes([first, 0, 0, 0, 0, 0, 0, 0, 0]))


@pytest.mark.parametrize("tag", list(stream.Tag))
def test_reserved_byte_must_be_zero(tag):
    with pytest.raises(stream.StreamError, match="reserved byte"):
        stream.decode(bytes([tag, 1]) + bytes(8))


def test_edge_before_any_sync():
    with pytest.raises(stream.StreamError, match="no time base"):
        stream.decode(bytes.fromhex("05 01"))


def test_edge_between_overflow_and_sync():
    with pytest.raises(stream.StreamError, match="no time base"):
        stream.decode(BASE_SYNC + bytes.fromhex("c7 00 0001  05 01"))


@pytest.mark.parametrize("cut", range(1, 8))
def test_truncated_stream(cut):
    with pytest.raises(stream.StreamError, match="partway"):
        stream.decode(BASE_SYNC[:cut])


# =========================================================================
# Record validation
# =========================================================================


@pytest.mark.parametrize(
    "make",
    [
        lambda: stream.EdgeRecord(0, 0x100),
        lambda: stream.EdgeRecord(-1, 0),
        lambda: stream.SyncRecord(COUNTER_MASK + 1),
        lambda: stream.StampRecord(0, 0x10000),
        lambda: stream.StampRecord(0, 0, engine=2),
        lambda: stream.LateRecord(0, engine=-1),
        lambda: stream.OverflowRecord(0x10000),
    ],
)
def test_out_of_range_fields(make):
    with pytest.raises(ValueError):
        make()


# =========================================================================
# Round trip
# =========================================================================


def _random_gap(rng: random.Random) -> int:
    return rng.choice(
        [
            0,
            1,
            127,
            128,
            rng.randrange(128),
            rng.randrange(1 << 16),
            rng.randrange(1 << 32),
            rng.randrange(1 << 48),  # sometimes wraps the counter
        ]
    )


def _random_records(rng: random.Random, n: int) -> list[stream.Record]:
    records: list[stream.Record] = []
    time = rng.randrange(1 << 48)
    for _ in range(n):
        time = (time + _random_gap(rng)) & COUNTER_MASK
        kind = rng.choices(["edge", "pps", "stamp", "late", "match", "overflow"], [20, 1, 2, 1, 1, 1])[0]
        match kind:
            case "edge":
                records.append(stream.EdgeRecord(time, rng.randrange(256)))
            case "pps":
                records.append(stream.PpsRecord(time))
            case "stamp":
                records.append(stream.StampRecord(time, rng.randrange(1 << 16), rng.randrange(2)))
            case "late":
                records.append(stream.LateRecord(time, rng.randrange(2)))
            case "match":
                records.append(stream.MatchRecord(time))
            case "overflow":
                records.append(stream.OverflowRecord(rng.randrange(1 << 16)))
                records.append(stream.SyncRecord(time))
    return records


@pytest.mark.parametrize("seed", range(20))
def test_round_trip(seed):
    rng = random.Random(seed)
    records = _random_records(rng, 2000)

    # Encode record by record, with EMPTY filler between some records
    enc = stream.Encoder()
    data = bytearray()
    it = iter(records)
    for record in it:
        assert len(data) % 2 == 0  # every record is a whole number of 16-bit words
        if isinstance(record, stream.OverflowRecord):
            sync = next(it)
            assert isinstance(sync, stream.SyncRecord)
            data += enc.overflow(record.dropped, sync.time)
        else:
            data += enc.encode(record)
        if rng.random() < 0.1:
            data += bytes([stream.EMPTY]) * rng.choice([2, 4])

    # Decode in chunks split at random points
    dec = stream.Decoder()
    decoded: list[stream.Record] = []
    pos = 0
    while pos < len(data):
        step = rng.randrange(1, 20)
        decoded += dec.feed(bytes(data[pos : pos + step]))
        pos += step
    assert dec.pending == 0

    # The encoder only adds SYNCs
    assert [r for r in decoded if not isinstance(r, stream.SyncRecord)] == [
        r for r in records if not isinstance(r, stream.SyncRecord)
    ]
    assert decoded == stream.decode(bytes(data)) == stream.decode(stream.encode(records))
