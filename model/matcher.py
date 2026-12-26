"""Match-and-act: watches the words one engine pushes to RX and acts when a bit pattern goes by.

Timing, for a word pushed on cycle T:

    T      the word shifts into the window
    T + 1  the window is checked; on a match, the MATCH record gets this time
    T + 2  TRIG, the engines' MATCH flags and the shared events all show the match (MATCH_TRIG_LATENCY)
"""

from dataclasses import dataclass
from enum import IntEnum

from .consts import MATCH_WINDOW_BITS, NUM_ENGINES, NUM_EVENTS

WINDOW_MASK = (1 << MATCH_WINDOW_BITS) - 1
MAX_TRIG_WIDTH = 1 << 16  # the register holds the width - 1 in 16 bits


class Trig(IntEnum):
    """What a match does to the TRIG pin."""

    OFF = 0  # TRIG stays low
    PULSE = 1
    TOGGLE = 2


@dataclass(frozen=True)
class MatchConfig:
    """MATCH_PATTERN, MATCH_MASK and MATCH_CFG."""

    pattern: int = 0  # the newest bits are lowest
    mask: int = 0     # 1 = compare this bit
    engine: int = 0   # whose RX path to watch
    rearm: bool = False  # keep matching after the first match
    trig: Trig = Trig.OFF
    trig_width: int = 1  # pulse width in cycles
    set_match: bool = False  # set MATCH in both engines
    log: bool = False  # log a MATCH record
    events: int = 0    # shared events to raise

    def __post_init__(self) -> None:
        for name, value, lo, hi in (
            ("pattern", self.pattern, 0, WINDOW_MASK),
            ("mask", self.mask, 0, WINDOW_MASK),
            ("engine", self.engine, 0, NUM_ENGINES - 1),
            ("trig_width", self.trig_width, 1, MAX_TRIG_WIDTH),
            ("events", self.events, 0, (1 << NUM_EVENTS) - 1),
        ):
            if not lo <= value <= hi:
                raise ValueError(f"{name} must be in {lo}..{hi}, got {value}")


class Matcher:
    """The chip calls `check()` and then `push()` once per cycle; the other methods are the host's."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.config = MatchConfig()
        self.enabled = False
        self.trig = False  # the TRIG pin's level
        self._pulse_left = 0  # cycles until a pulse ends
        self._window = 0
        self._unchecked = False  # a word arrived on the previous cycle

    # Host interface ----------------------------------------------------

    def configure(self, config: MatchConfig) -> None:
        """Write the config registers. The window and any pulse in progress carry on, except that turning
        TRIG off drives it low at once."""
        self.config = config
        if config.trig is Trig.OFF:
            self.trig, self._pulse_left = False, 0

    def enable(self) -> None:
        """Start matching with an empty window. Does nothing if already enabled."""
        if not self.enabled:
            self.enabled = True
            self._window, self._unchecked = 0, False

    def disable(self) -> None:
        """Stop matching. A pulse in progress still runs to its full width."""
        self.enabled = False

    # One cycle ---------------------------------------------------------

    def check(self) -> bool:
        """Check the word pushed on the previous cycle, and update TRIG for the next. True on a match."""
        cfg = self.config
        fired = self.enabled and self._unchecked and not (self._window ^ cfg.pattern) & cfg.mask
        self._unchecked = False

        if self._pulse_left:
            self._pulse_left -= 1
            self.trig = self._pulse_left > 0
        if fired:
            if cfg.trig is Trig.PULSE:  # a match during a pulse restarts it
                self.trig, self._pulse_left = True, cfg.trig_width
            elif cfg.trig is Trig.TOGGLE:
                self.trig, self._pulse_left = not self.trig, 0
            self.enabled = cfg.rearm
        return fired

    def push(self, word: int, bits: int) -> None:
        """The watched engine pushed a word of `bits` bits to RX (0 if it pushed nothing)."""
        if self.enabled and bits:
            self._window = (self._window << bits | word) & WINDOW_MASK
            self._unchecked = True
