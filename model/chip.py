"""The whole chip: the cycle counter, both engines, the pins they share, the matcher and the
capture stream.

`Chip.tick()` advances one clock cycle. Each cycle runs in a fixed order:

1. The input synchronisers and glitch filter move on, giving both engines the same view of the pins, PPS
   and events.
2. The matcher checks the word pushed on the previous cycle.
3. Both engines run.
4. Their pin and event writes are merged. These take effect at the end of the cycle, so the result never
   depends on which engine ran first.
5. Everything logged on this cycle goes to the capture stream.
"""

from collections import deque
from dataclasses import dataclass

from . import stream
from .capture import StreamBuffer
from .consts import (
    BIDIR_PINS,
    CAPTURE_PINS,
    COUNTER_MASK,
    GLITCH_FILTER_SAMPLES,
    INPUT_LATENCY,
    INPUT_ONLY_PINS,
    NUM_ENGINES,
    NUM_PINS,
    OUTPUT_ONLY_PINS,
)
from .engine import Engine, EngineIn, EngineOut, next_events
from .matcher import Matcher

_CAPTURE_MASK = (1 << CAPTURE_PINS) - 1


@dataclass(frozen=True)
class ChipIn:
    """What the outside world drives on one cycle."""

    pins: int = 0  # P0-P11. A P0-P7 bit matters only while the chip isn't driving that pin
    pps: bool = False


@dataclass(frozen=True)
class ChipOut:
    """What the chip drives on one cycle."""

    pins: int  # levels on the driven pins; 0 for the others
    enabled: int  # which pins the chip drives; an undriven P0-P7 pin is left to the outside world
    trig: bool = False


class Chip:
    def __init__(self) -> None:
        self.engines = tuple(Engine(i) for i in range(NUM_ENGINES))
        self.matcher = Matcher()
        self.stream = StreamBuffer()
        self.reset()

    def reset(self) -> None:
        for engine in self.engines:
            engine.reset()
        self.counter = 0
        self.events = 0
        self._pin_values = 0  # the last value written to each pin
        self._pin_dirs = 0  # P0-P7: 1 = output
        # Inputs on their way through the synchronisers, oldest first
        self._sync = deque([ChipIn()] * INPUT_LATENCY)
        # What came out of them on the last few cycles, for the glitch filter
        self._samples = deque([ChipIn()] * GLITCH_FILTER_SAMPLES, maxlen=GLITCH_FILTER_SAMPLES)
        self.glitch_filter = False  # host config; changing it mid-capture can log an edge that isn't real
        self._seen = ChipIn()  # what the engines saw on the previous cycle, to find edges
        self.capture_enabled = False
        self.capture_mask = 0
        self.pps_last = 0
        self.pps_count = 0
        self.matcher.reset()
        self.stream.reset()

    # Host interface ----------------------------------------------------

    def set_capture(self, enabled: bool, mask: int = 0) -> None:
        """Turn the capture stream on or off. While it's off nothing is logged, whatever the source.

        `mask` picks which of P0-P7 log their edges. Turning the stream on starts it afresh with a SYNC;
        turning it off still writes out what is queued.
        """
        if enabled and not self.capture_enabled:
            self.stream.restart()
        self.capture_enabled = enabled
        self.capture_mask = mask & _CAPTURE_MASK

    def read_stream(self, n: int) -> bytes:
        """READ_STREAM: the next `n` bytes, with 0x80 in place of any that aren't there yet."""
        return self.stream.read(n)

    # One cycle ---------------------------------------------------------

    def outputs(self) -> ChipOut:
        """What the chip drives on the coming cycle. Fixed by earlier cycles, so it's known before `tick()`."""
        open_drain = 0
        for engine in self.engines:
            open_drain |= engine.config.od_mask
        released = open_drain & self._pin_values  # an open-drain pin only ever drives low
        enabled = (self._pin_dirs & ~released) | OUTPUT_ONLY_PINS
        return ChipOut(self._pin_values & enabled, enabled, self.matcher.trig)

    def tick(self, inp: ChipIn = ChipIn()) -> ChipOut:
        """Advance one clock cycle. Returns what the chip drove during it."""
        out = self.outputs()

        # A pin the chip drives reads back its own level; otherwise the outside world sets it. P12-P15 also
        # go through the synchroniser so that a program's timing doesn't depend on which pins it uses.
        pads = (inp.pins & ~out.enabled) | out.pins
        self._sync.append(ChipIn(pads, inp.pps))
        self._samples.append(self._sync.popleft())
        seen = self._majority() if self.glitch_filter else self._samples[-1]

        match = self.matcher.config
        matched = self.matcher.check()
        if matched and match.set_match:
            for engine in self.engines:
                engine.set_match()

        engine_in = EngineIn(self.counter, seen.pins, seen.pps, self.events)
        outs = [engine.tick(engine_in) for engine in self.engines]

        self._write_pins(outs)
        self.events = next_events(self.events, outs, match.events if matched else 0)
        self.matcher.push(outs[match.engine].rx_push, outs[match.engine].rx_bits)
        records = self._log(seen, outs, matched and match.log)
        self.stream.tick(self.counter, records if self.capture_enabled else [])
        self.counter = (self.counter + 1) & COUNTER_MASK
        return out

    def _majority(self) -> ChipIn:
        """The glitch filter: each input takes the value that most of its last few samples had."""
        need = len(self._samples) // 2 + 1
        pins = 0
        for pin in range(NUM_PINS):
            if sum(s.pins >> pin & 1 for s in self._samples) >= need:
                pins |= 1 << pin
        return ChipIn(pins, sum(s.pps for s in self._samples) >= need)

    def _write_pins(self, outs: list[EngineOut]) -> None:
        """Merge both engines' writes. E0 goes last, so it wins where both write the same pin."""
        for out in reversed(outs):
            values, dirs = out.pin_mask & ~INPUT_ONLY_PINS, out.dir_mask & BIDIR_PINS
            self._pin_values = (self._pin_values & ~values) | (out.pin_values & values)
            self._pin_dirs = (self._pin_dirs & ~dirs) | (out.dir_values & dirs)

    def _log(self, seen: ChipIn, outs: list[EngineOut], matched: bool) -> list[stream.TimedRecord]:
        """This cycle's records, in stream order.

        The edge goes last: any record before it moves the delta base to this cycle, so its delta is 0
        and it takes the short form.
        """
        records: list[stream.TimedRecord] = []
        if seen.pps and not self._seen.pps:
            self.pps_last = self.counter
            self.pps_count = (self.pps_count + 1) & 0xFFFFFFFF
            records.append(stream.PpsRecord(self.counter))
        for out in outs:
            records += out.records
        if matched:
            records.append(stream.MatchRecord(self.counter))
        if (seen.pins ^ self._seen.pins) & self.capture_mask:
            records.append(stream.EdgeRecord(self.counter, seen.pins & _CAPTURE_MASK))
        self._seen = seen
        return records
