"""The capture stream's path to the host: a short queue, the record encoder and the 1 KB buffer.

    events -> queue (one entry per cycle) -> encoder (one 16-bit word per cycle) -> buffer -> READ_STREAM

Several records can land on one cycle and most take several cycles to write, so the queue holds them until
the encoder gets there. If the queue or the buffer fills, everything is dropped and counted until the queue
is empty and OVERFLOW_RESUME_BYTES of the buffer are free. An OVERFLOW and a SYNC then go in, and capture
resumes.
"""

from collections import deque
from collections.abc import Sequence
from copy import copy

from . import stream
from .consts import BUFFER_DEPTH, CAPTURE_QUEUE_DEPTH, DATA_BITS, OVERFLOW_RESUME_BYTES

WORD_BYTES = DATA_BITS // 8
BUFFER_BYTES = BUFFER_DEPTH * WORD_BYTES


class StreamBuffer:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.dropping = False
        self._dropped = 0  # records lost since dropping started
        self._queue: deque[deque[stream.TimedRecord]] = deque()  # each entry holds one cycle's records
        self._writing = b""    # what the encoder is writing; the host can't read it until it's all in
        self._words_left = 0   # words of it still to write
        self._buffer = bytearray()
        self._sram_busy = False  # the host has read a word since the last tick
        self.restart()

    def restart(self) -> None:
        """Start a new stream: a SYNC goes in front of the next record."""
        self._encoder = stream.Encoder()

    @property
    def level(self) -> int:
        """Bytes the host can read."""
        return len(self._buffer)

    @property
    def _free(self) -> int:
        """Free bytes, in whole words: a word half read by the host still takes up its space."""
        return (BUFFER_BYTES - self.level) // WORD_BYTES * WORD_BYTES

    def read(self, n: int) -> bytes:
        """READ_STREAM: take `n` bytes, with EMPTY in place of any that aren't there.

        Reading from the SRAM keeps the encoder from writing on the next cycle. That is one cycle however
        much is read, so for exact timing a call should take at most a word, as SPI does (64 cycles a byte).
        """
        out = bytes(self._buffer[:n])
        # The SRAM is read a word at a time, so an odd level means the next byte has already been fetched
        self._sram_busy |= len(out) > self.level % WORD_BYTES
        del self._buffer[:n]
        return out + bytes([stream.EMPTY]) * (n - len(out))

    def tick(self, time: int, records: Sequence[stream.TimedRecord]) -> None:
        """Advance one clock cycle. `records` are this cycle's events, in stream order."""
        full = len(self._queue) == CAPTURE_QUEUE_DEPTH  # a slot freed on this cycle can be used from the next
        self._encode(time)
        if records:
            if self.dropping or full:
                self._drop(len(records))
            else:
                self._queue.append(deque(records))

    def _encode(self, time: int) -> None:
        """Write one word, starting on the next record if there isn't one in progress."""
        if self._sram_busy:
            self._sram_busy = False
            return
        if not self._words_left and not self._start_next(time):
            return
        self._words_left -= 1
        if self._words_left:
            return
        self._buffer += self._writing
        if self._queue and not self._queue[0]:  # that was the entry's last record
            self._queue.popleft()

    def _start_next(self, time: int) -> bool:
        """Pick what to write next. Returns False if there is nothing to write."""
        if self._queue:
            encoder = copy(self._encoder)  # so that a record that doesn't fit leaves no trace
            data = encoder.encode(self._queue[0][0])  # includes the SYNC in front of it, if one is due
            if len(data) > self._free:
                self._drop(sum(len(entry) for entry in self._queue))
                self._queue.clear()
                return False
            self._encoder = encoder
            self._queue[0].popleft()
        elif self.dropping and self._free >= OVERFLOW_RESUME_BYTES:
            data = self._encoder.overflow(self._dropped, time)
            self.dropping = False
            self._dropped = 0
        else:
            return False
        self._writing = data
        self._words_left = len(data) // WORD_BYTES
        return True

    def _drop(self, count: int) -> None:
        self.dropping = True
        self._dropped += count
