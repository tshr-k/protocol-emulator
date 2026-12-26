import random

import pytest

from model import stream
from model.capture import BUFFER_BYTES, StreamBuffer
from model.consts import CAPTURE_QUEUE_DEPTH, OVERFLOW_RESUME_BYTES, SYNC_INTERVAL


class Bench:
    """A StreamBuffer with a clock."""

    def __init__(self) -> None:
        self.buf = StreamBuffer()
        self.time = 0
        self._decoder = stream.Decoder()

    def tick(self, *records: stream.TimedRecord) -> None:
        self.buf.tick(self.time, records)
        self.time += 1

    def idle(self, n: int) -> None:
        for _ in range(n):
            self.tick()

    def edge(self, pins: int = 0) -> None:
        self.tick(stream.EdgeRecord(self.time, pins))

    def stamp(self) -> None:
        self.tick(stream.StampRecord(self.time, 0))

    def fill(self, free: int) -> None:
        """Fill the buffer with short edges until `free` bytes are left."""
        while BUFFER_BYTES - self.buf.level > free:
            self.edge()
            self.idle(5)
        assert BUFFER_BYTES - self.buf.level == free

    def drain(self) -> list[stream.Record]:
        return self._decoder.feed(self.buf.read(self.buf.level))


def warm() -> Bench:
    """Past the first SYNC, with an empty queue and buffer."""
    b = Bench()
    b.edge()
    b.idle(10)
    b.drain()
    b.idle(1)  # the SRAM is free again
    return b


# =========================================================================
# Write timing
# =========================================================================


@pytest.mark.parametrize(
    ("make", "size"),
    [
        (lambda t: stream.EdgeRecord(t, 0), 2),
        (lambda t: stream.PpsRecord(t), 8),
        (lambda t: stream.StampRecord(t, 0), 10),
    ],
)
def test_record_is_written_one_word_per_cycle_and_appears_whole(make, size):
    b = warm()
    b.tick(make(b.time))
    for _ in range(size // 2):
        assert b.buf.level == 0
        b.tick()
    assert b.buf.level == size


def test_short_edges_on_every_cycle_keep_up():
    b = warm()
    for _ in range(300):
        b.edge()
    b.idle(1)
    assert b.buf.level == 600
    assert not b.buf.dropping


def test_host_read_takes_one_write_cycle_per_word():
    b = warm()
    b.edge()
    b.edge()
    b.idle(1)
    assert b.buf.level == 4

    def written_after_reading(n: int) -> bool:
        """Read n bytes on the cycle a queued edge would be written."""
        b.edge()
        before = b.buf.level
        b.buf.read(n)
        b.tick()
        return b.buf.level == before - n + 2

    assert not written_after_reading(1)  # fetches a word
    b.idle(3)
    assert written_after_reading(1)      # its second byte needs no fetch


def test_reading_empty_buffer_gives_filler_and_does_not_block_writes():
    b = warm()
    b.edge()
    assert b.buf.read(2) == bytes([stream.EMPTY] * 2)
    b.tick()
    assert b.buf.level == 2


def test_record_being_written_is_not_readable():
    b = warm()
    b.stamp()
    b.idle(4)  # four of its five words are in
    assert b.buf.read(1) == bytes([stream.EMPTY])


# =========================================================================
# Overflow
# =========================================================================


def test_queue_holds_its_depth_then_drops():
    b = warm()
    records = [stream.LateRecord(b.time, 0), stream.StampRecord(b.time, 0, 0), stream.LateRecord(b.time, 1)]
    b.tick(*records)  # 13 words, so this entry stays at the front throughout
    for _ in range(CAPTURE_QUEUE_DEPTH - 1):
        b.edge()
    assert not b.buf.dropping
    b.edge()
    assert b.buf.dropping


def test_queue_overflow_keeps_queued_records_and_counts_the_rest():
    b = warm()
    start = b.time
    b.tick(stream.PpsRecord(start), stream.StampRecord(start, 1, 0), stream.StampRecord(start, 2, 1))
    for _ in range(6):
        b.edge()  # three fit in the queue and three are dropped
    b.idle(50)
    records = b.drain()
    assert records[:6] == [
        stream.PpsRecord(start),
        stream.StampRecord(start, 1, 0),
        stream.StampRecord(start, 2, 1),
        *[stream.EdgeRecord(start + i, 0) for i in (1, 2, 3)],
    ]
    assert records[6] == stream.OverflowRecord(3)
    # 14 words for the first entry and 3 for the edges, from the cycle after the first push
    assert records[7:] == [stream.SyncRecord(start + 1 + 14 + 3)]


def test_record_that_does_not_fit_is_dropped_whole_with_everything_after_it():
    b = warm()
    b.fill(free=8)
    b.stamp()  # 10 bytes
    b.idle(3)
    assert b.buf.dropping
    b.edge()  # would fit, but comes after the lost record
    b.idle(3)
    assert b.buf.level == BUFFER_BYTES - 8
    b.drain()
    b.idle(10)
    assert b.drain()[0] == stream.OverflowRecord(2)


def test_buffer_can_fill_completely():
    b = warm()
    b.fill(free=2)
    b.edge()
    b.idle(3)
    assert b.buf.level == BUFFER_BYTES
    assert not b.buf.dropping


def test_capture_resumes_once_enough_is_free():
    b = warm()
    b.fill(free=0)
    b.edge()
    b.idle(3)
    b.buf.read(OVERFLOW_RESUME_BYTES - 1)
    b.idle(3)
    assert b.buf.dropping
    b.buf.read(1)
    b.idle(3)
    assert not b.buf.dropping


def test_records_after_overflow_count_from_its_sync():
    b = warm()
    b.fill(free=0)
    b.edge()
    b.idle(3)
    b.drain()
    b.idle(20)
    later = b.time
    b.edge(5)
    b.idle(5)
    overflow, sync, edge = b.drain()
    assert overflow == stream.OverflowRecord(1)
    assert isinstance(sync, stream.SyncRecord)
    assert edge == stream.EdgeRecord(later, 5)


# =========================================================================
# Whole streams
# =========================================================================


def test_sync_interval():
    b = warm()
    kinds = []
    for _ in range(SYNC_INTERVAL + 10):
        b.edge()
        b.idle(5)
        kinds += [type(r) for r in b.drain()]
        b.idle(1)
    assert kinds.count(stream.SyncRecord) == 1
    assert kinds.index(stream.SyncRecord) == SYNC_INTERVAL - 1  # warm() logged the interval's first edge


@pytest.mark.parametrize("seed", range(20))
def test_every_record_is_delivered_in_order_or_counted(seed):
    """Random traffic and random host reads: what arrives is what was logged, less the gaps OVERFLOW counts."""
    rng = random.Random(seed)
    b = Bench()
    logged: list[stream.TimedRecord] = []
    data = bytearray()
    busy = quick = False
    for _ in range(20_000):
        if rng.random() < 0.002:
            busy, quick = rng.random() < 0.5, rng.random() < 0.5
        records: list[stream.TimedRecord] = []
        if rng.random() < (0.05 if busy else 0.005):
            records.append(stream.StampRecord(b.time, rng.randrange(1 << 16), rng.randrange(2)))
        if rng.random() < (0.5 if busy else 0.02):
            records.append(stream.EdgeRecord(b.time, rng.randrange(256)))
        logged += records
        b.tick(*records)
        if rng.random() < (0.5 if quick else 0.01):
            data += b.buf.read(rng.randrange(1, 3))
    while b.buf.level or b.buf.dropping:
        b.idle(200)
        data += b.buf.read(BUFFER_BYTES)

    pos = overflows = 0
    for record in stream.decode(bytes(data)):
        if isinstance(record, stream.OverflowRecord):
            pos += record.dropped
            overflows += 1
        elif not isinstance(record, stream.SyncRecord):
            assert record == logged[pos]
            pos += 1
    assert pos == len(logged)
    assert overflows > 0
