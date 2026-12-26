"""One engine: its architectural state and a step of exactly one clock cycle.

The engine sees the chip only through `EngineIn` (the counter, synchronised pins, PPS and a snapshot of
the shared events) and answers through `EngineOut` (pin and direction writes, event writes, IRQ, stream
records and the word pushed to RX, which the matcher watches). The chip owns everything shared:

- It applies INPUT_LATENCY before pins reach `EngineIn`, and OUTPUT_LATENCY and open-drain after pin
  writes leave `EngineOut`.
- It merges both engines' event writes at the end of the cycle. Each engine reads the events as they
  were at the start of the cycle, so the result never depends on which engine is stepped first.

Every instruction is atomic: on each cycle it either stalls with no effect at all, or acts in full. All
stall conditions (a `.at` deadline, a FIFO, a WAIT condition) are checked before anything changes, and an
instruction that waits on both a deadline and a FIFO acts on the first cycle where both allow (timing
contract, item 2).
"""

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field

from . import isa, stream
from .consts import (
    BIDIR_PINS,
    CRC_BITS,
    DATA_BITS,
    DATA_MASK,
    DEADLINE_HORIZON,
    DEADLINE_MASK,
    FIFO_DEPTH,
    INPUT_ONLY_PINS,
    ISSUE_CYCLES,
    NUM_PINS,
    P_MASK,
    PC_CHANGE_CYCLES,
    PROG_DEPTH,
    SCALE_MAX,
)

# FLAGS bits, as MOV source FLAGS reads them
EVENTS_MASK = 0x0F    # [3:0] the shared events, in the same bit order as the EVT mask
FLAG_LATE = 1 << 4
FLAG_TIMEOUT = 1 << 5
FLAG_MATCH = 1 << 6   # [7] reads 0

CRC_MASK = (1 << CRC_BITS) - 1
PC_MASK = PROG_DEPTH - 1

# ERR bits: sticky until the host writes 1 to clear them; any set bit can raise the host IRQ
ERR_ILLEGAL = 1 << 0             # reserved opcode or field value; the engine halts
ERR_TX_OVERFLOW = 1 << 1         # PUSH_TX to a full TX FIFO; the word is dropped
ERR_RX_UNDERFLOW = 1 << 2        # POP_RX from an empty RX FIFO; it reads 0
ERR_LOAD_WHILE_RUNNING = 1 << 3  # LOAD_PROG while the engine runs; the write is ignored
ERR_BAD_PINCFG = 1 << 4          # an OUT or SET window touches the input-only P8-P11


def _mask(bits: int) -> int:
    return (1 << bits) - 1


def _decode(word: int) -> isa.Instr | None:
    try:
        return isa.decode(word)
    except isa.IllegalInstruction:
        return None


# =========================================================================
# Config and the chip-facing interface
# =========================================================================


@dataclass(frozen=True)
class EngineConfig:
    """Per-engine host config. The assembler fills it from a program's directives."""

    period: int = 0
    out_pins: tuple[int, int] | None = None  # (base, count); None = the program doesn't use it
    set_pins: tuple[int, int] | None = None
    in_pins: tuple[int, int] | None = None
    jmp_pin: int | None = None
    od_mask: int = 0
    out_shift_right: bool = True  # LSB first
    in_shift_right: bool = True
    autopull: int | None = None  # threshold in bits; None = off
    autopush: int | None = None
    late_halt: bool = False
    scale: int = 0

    def __post_init__(self) -> None:
        # Reject only what the config registers can't hold. Legal but wrong configs are allowed, as on the
        # chip: e.g. an OUT window on the input-only P8-P11 sets ERR_BAD_PINCFG instead.
        checks = [
            ("period", self.period, 0, P_MASK),
            ("jmp_pin", self.jmp_pin, 0, NUM_PINS - 1),
            ("od_mask", self.od_mask, 0, BIDIR_PINS),
            ("autopull", self.autopull, 1, DATA_BITS),
            ("autopush", self.autopush, 1, DATA_BITS),
            ("scale", self.scale, 0, SCALE_MAX),
        ]
        for name, window, max_count in (
            ("out_pins", self.out_pins, 16),
            ("set_pins", self.set_pins, 8),
            ("in_pins", self.in_pins, 16),
        ):
            if window is not None:
                base, count = window
                checks += [(f"{name} base", base, 0, NUM_PINS - 1), (f"{name} count", count, 1, max_count)]
        for name, value, lo, hi in checks:
            if value is not None and not lo <= value <= hi:
                raise ValueError(f"{name} must be in {lo}..{hi}, got {value}")


@dataclass(frozen=True)
class EngineIn:
    """What the engine sees on one cycle."""

    counter: int     # the 48-bit cycle counter
    pins: int = 0    # P0-P15, already synchronised; P12-P15 read back what they drive
    pps: bool = False
    events: int = 0  # the shared events at the start of this cycle


@dataclass
class EngineOut:
    """What the engine did on one cycle. Masks say which pins or events a field writes."""

    pin_mask: int = 0
    pin_values: int = 0
    dir_mask: int = 0
    dir_values: int = 0  # 1 = output
    events_raise: int = 0
    events_clear: int = 0
    irq: bool = False
    rx_push: int = 0  # word pushed to the RX FIFO, for the matcher
    rx_bits: int = 0  # how many bits ISR held when it was pushed; 0 if nothing was, or ISR was empty
    records: list[stream.StampRecord | stream.LateRecord] = field(default_factory=list)


# =========================================================================
# Engine
# =========================================================================


class Engine:
    """One engine. `tick()` advances one cycle; the other public methods are the host's view."""

    def __init__(self, index: int = 0) -> None:
        self.index = index  # which engine this is (E0 or E1), for the records it logs
        self._words = [0] * PROG_DEPTH
        self._prog: list[isa.Instr | None] = [isa.decode(0)] * PROG_DEPTH  # None = illegal word
        self.config = EngineConfig()
        self.crc_poly = 0
        self.crc_init = 0
        self.reset()

    def reset(self) -> None:
        """Bring every register out of reset. Program memory is SRAM and keeps its contents."""
        self.halted = True  # the CTRL run bit resets to 0
        self.errors = 0
        self.pc = 0
        self.x = 0
        self.y = 0
        self.osr = 0
        self.osr_count = DATA_BITS  # bits shifted out: empty, so autopull refills it once TX has a word
        self.isr = 0
        self.isr_count = 0          # bits shifted in
        self.d = 0
        self.p = self.config.period & P_MASK
        self.late = False
        self.timeout = False
        self.match = False
        self._match_pending = False
        self.crc = 0
        self.crc_src = isa.CrcSrc.OFF
        self.tx: deque[int] = deque()
        self.rx: deque[int] = deque()
        self._bubble = 0
        self.step_pending = False  # CTRL STEP bit; self-clears once one instruction completes
        self._exec_word: int | None = None  # the instruction EXEC supplied, run in place of the one at PC
        self._retired = False
        self._stalled = False
        self._wake_at: int | None = None

    # Host interface ----------------------------------------------------

    def configure(self, config: EngineConfig) -> None:
        """Write the engine's config registers. The host is the master: this replaces P too."""
        self.config = config
        self.p = config.period & P_MASK
        self.check_windows()

    def check_windows(self) -> None:
        """Set BAD_PINCFG if a pin window can't work. Happens on each PINCFG write."""
        config = self.config
        if (self._window_pins(config.out_pins) | self._window_pins(config.set_pins)) & INPUT_ONLY_PINS:
            self.errors |= ERR_BAD_PINCFG

    @staticmethod
    def _window_pins(window: tuple[int, int] | None) -> int:
        if window is None:
            return 0
        base, count = window
        return sum(1 << ((base + i) % NUM_PINS) for i in range(count))

    def clear_errors(self, mask: int) -> None:
        """The host writes 1s to ERR."""
        self.errors &= ~mask

    def load(self, words: Sequence[int], start: int = 0) -> None:
        """Write program memory (LOAD_PROG). Ignored, setting an error, unless the engine is halted."""
        if not self.halted:
            self.errors |= ERR_LOAD_WHILE_RUNNING
            return
        if start + len(words) > PROG_DEPTH:
            raise ValueError(f"program runs past address {PROG_DEPTH - 1}")
        for addr, word in enumerate(words, start):
            self._words[addr] = word
            self._prog[addr] = _decode(word)

    def run(self) -> None:
        self.halted = False
        self.abandon_step()

    def halt(self) -> None:
        self.halted = True
        self.abandon_step()

    def abandon_step(self) -> None:
        """Clear STEP, giving up on a stalled STEP or EXEC. Safe because instructions are atomic."""
        self.step_pending = False
        self._exec_word = None

    def step(self) -> None:
        """Set STEP in CTRL: a halted engine runs until one instruction completes, then halts again.

        An instruction that stalls (a `.at` before D, a WAIT, a FIFO) keeps the step pending until it
        completes; `abandon_step()` gives up on it.
        """
        if self.halted:
            self.step_pending = True

    def exec(self, word: int) -> None:
        """EXEC: run one instruction the host supplies, completing like a STEP.

        PC doesn't move unless the instruction itself changes it. Ignored while the engine is running; an
        EXEC that is still pending is replaced.
        """
        if self.halted:
            self.step_pending = True
            self._exec_word = word

    @property
    def _active(self) -> bool:
        return not self.halted or self.step_pending

    def push_tx(self, word: int) -> bool:
        """Add a word to the TX FIFO. Returns False, dropping it and setting an error, if it is full."""
        if len(self.tx) == FIFO_DEPTH:
            self.errors |= ERR_TX_OVERFLOW
            return False
        self.tx.append(word & DATA_MASK)
        return True

    def pop_rx(self) -> int:
        """Take a word from the RX FIFO. Reads 0, setting an error, if it is empty."""
        if not self.rx:
            self.errors |= ERR_RX_UNDERFLOW
            return 0
        return self.rx.popleft()

    def set_match(self) -> None:
        """The matcher fired with MATCH enabled as an action.

        MATCH is set at the end of this cycle's `tick()`, so it wins over a `jmp match` clearing it on the
        same cycle, and the jump sees it from the next cycle (as with the shared events).
        """
        self._match_pending = True

    def flags(self, events: int) -> int:
        """FLAGS as MOV reads it, given the shared events."""
        return (
            (events & EVENTS_MASK)
            | (FLAG_LATE if self.late else 0)
            | (FLAG_TIMEOUT if self.timeout else 0)
            | (FLAG_MATCH if self.match else 0)
        )

    def next_wake(self, counter: int) -> int | None:
        """Cycles from `counter` until the engine can make progress if nothing outside it changes.

        0 means it can run now. None means only an outside change can wake it: it is halted, or waiting
        on a pin, an event, PPS or a FIFO. A `WAIT.to` returns its distance to D, but its signal can also
        end it sooner. Host FIFO accesses count as outside changes. Valid after a `tick()`.
        """
        if not self._active:
            return None
        if not self._stalled:
            return 0
        if self._wake_at is None:
            return None
        ahead = (self._wake_at - counter) & DEADLINE_MASK
        return 0 if ahead >= DEADLINE_HORIZON else ahead

    # One cycle ---------------------------------------------------------

    def tick(self, inp: EngineIn) -> EngineOut:
        """Advance one clock cycle.

        Host FIFO accesses made before this call in the same cycle are visible to it: a word pushed to
        TX can be pulled on the cycle it arrives, like a write-through register file.
        """
        out = EngineOut()
        self._stalled = False
        if self._active:
            self._retired = False
            self._cycle(inp, out)
            if self._retired:
                self.abandon_step()
            if self._active:
                self._background_pull()
        else:
            self._bubble = 0  # a halted engine has time to fetch the word at PC
        if self._match_pending:  # set wins over a clear on the same cycle
            self.match, self._match_pending = True, False
        return out

    def _background_pull(self) -> None:
        """With autopull on, an empty OSR refills from TX on any running cycle, stalled or not."""
        if self.config.autopull is not None and self.osr_count >= self.config.autopull and self.tx:
            self._pull()

    def _cycle(self, inp: EngineIn, out: EngineOut) -> None:
        if self._bubble:  # the word fetched after a PC change is discarded
            self._bubble -= 1
            return

        instr = self._prog[self.pc] if self._exec_word is None else _decode(self._exec_word)
        if instr is None:
            self.halt()
            self.errors |= ERR_ILLEGAL
            return

        now = inp.counter & DEADLINE_MASK
        if isinstance(instr, isa.WaitInstr):
            self._wait(instr, inp, now, out)
            return

        if not self._fifo_ready(instr):
            self._stall(None)
            return
        if instr.at:
            if not self._reached(now):
                self._stall(self.d)
                return
            if now != self.d:
                self.late = True
                out.records.append(stream.LateRecord(inp.counter, self.index))
                if self.config.late_halt:
                    self.halt()
                    return

        self._next_pc = self._following_pc
        self._jumped = False
        self._execute(instr, inp, now, out)
        if instr.at:
            self.d = (self.d + self.p) & DEADLINE_MASK  # after the instruction's own effect on D
        self.pc = self._next_pc
        self._retired = True
        if self._jumped:
            self._bubble = PC_CHANGE_CYCLES - ISSUE_CYCLES

    @property
    def _following_pc(self) -> int:
        """Where PC goes if the instruction doesn't jump."""
        return self.pc if self._exec_word is not None else (self.pc + 1) & PC_MASK

    def _stall(self, wake_at: int | None) -> None:
        self._stalled = True
        self._wake_at = wake_at

    def _reached(self, now: int) -> bool:
        """Whether D has been reached: (counter - D), read as signed 32-bit, is >= 0."""
        return (now - self.d) & DEADLINE_MASK < DEADLINE_HORIZON

    def _goto(self, addr: int) -> None:
        self._next_pc = addr & PC_MASK
        self._jumped = True

    @property
    def _pull_threshold(self) -> int:
        return self.config.autopull or DATA_BITS

    @property
    def _push_threshold(self) -> int:
        return self.config.autopush or DATA_BITS

    def _fifo_ready(self, instr: isa.Instr) -> bool:
        """False if the instruction must stall this cycle for a FIFO."""
        match instr:
            case isa.OutInstr():
                autopull = self.config.autopull is not None and self.osr_count >= self.config.autopull
                return not autopull or bool(self.tx)
            case isa.InInstr(count=n):
                filled = min(DATA_BITS, self.isr_count + n)
                autopush = self.config.autopush is not None and filled >= self.config.autopush
                return not autopush or len(self.rx) < FIFO_DEPTH
            case isa.PushInstr(skip=False, iffull=iffull):
                acts = not iffull or self.isr_count >= self._push_threshold
                return not acts or len(self.rx) < FIFO_DEPTH
            case isa.PullInstr(skip=False, ifempty=ifempty):
                acts = not ifempty or self.osr_count >= self._pull_threshold
                return not acts or bool(self.tx)
        return True

    def _wait(self, instr: isa.WaitInstr, inp: EngineIn, now: int, out: EngineOut) -> None:
        match instr.src:
            case isa.WaitSrc.PIN:
                level = (inp.pins >> instr.index) & 1
            case isa.WaitSrc.EVENT:
                level = (inp.events >> instr.index) & 1
            case isa.WaitSrc.PPS:
                level = int(inp.pps)
        if level == instr.polarity:  # the signal wins if it arrives on the same cycle as D
            if instr.to:
                self.timeout = False
            if instr.src is isa.WaitSrc.EVENT and instr.polarity:
                out.events_clear |= 1 << instr.index
        elif instr.to and self._reached(now):
            self.timeout = True  # D is not advanced
        else:
            self._stall(self.d if instr.to else None)
            return
        self.pc = self._following_pc
        self._retired = True

    # Execution ---------------------------------------------------------

    def _execute(self, instr: isa.Instr, inp: EngineIn, now: int, out: EngineOut) -> None:
        match instr:
            case isa.JmpInstr(cond=cond, addr=addr):
                if self._jmp_taken(cond, inp):
                    self._goto(addr)
            case isa.InInstr(src=src, count=n):
                self._shift_in(self._read(src, inp), n)
                if self.config.autopush is not None and self.isr_count >= self.config.autopush:
                    self._push(out)
            case isa.OutInstr(dest=dest, count=n):
                if self.config.autopull is not None and self.osr_count >= self.config.autopull:
                    self._pull()
                value = self._shift_out(n)
                if dest is isa.OutDest.DADD:
                    value <<= self.config.scale  # the only DADD write SCALE stretches
                if dest is not isa.OutDest.NULL:
                    self._write(isa.Dest(dest.value), value, n, out, self.config.out_pins)
            case isa.SetInstr(dest=dest, value=value):
                self._write(dest, value, 8, out, self.config.set_pins)
            case isa.MovInstr(dest=dest, src=src, op=op):
                value = self._read(src, inp)
                if op is isa.MovOp.INVERT:
                    value = ~value & DATA_MASK
                elif op is isa.MovOp.REVERSE:
                    value = int(f"{value:016b}"[::-1], 2)
                self._write(dest, value, DATA_BITS, out, self.config.out_pins)
            case isa.PushInstr(iffull=iffull):
                if (not iffull or self.isr_count >= self._push_threshold) and len(self.rx) < FIFO_DEPTH:
                    self._push(out)
            case isa.PullInstr(ifempty=ifempty):
                if (not ifempty or self.osr_count >= self._pull_threshold) and self.tx:
                    self._pull()
            case isa.TimeInstr(flags=flags):  # applied in order: STAMP, SETP, NOW, ADD
                if isa.TimeFlag.STAMP in flags:
                    out.records.append(stream.StampRecord(inp.counter, self.x, self.index))
                if isa.TimeFlag.SETP in flags:
                    self.p = ((self.y & 0xFF) << DATA_BITS) | self.x
                if isa.TimeFlag.NOW in flags:
                    self.d = now
                if isa.TimeFlag.ADD in flags:
                    self.d = (self.d + self.p) & DEADLINE_MASK
            case isa.EvtInstr(op=op, flags=flags):
                mask = flags & EVENTS_MASK
                if op is isa.EvtOp.RAISE:
                    out.events_raise |= mask
                else:
                    out.events_clear |= mask
                out.irq = isa.EvtFlag.IRQ in flags
            case isa.AddiInstr(dest=dest, value=value):
                if dest is isa.Dest.X:
                    self.x = (self.x + value) & DATA_MASK
                else:
                    self.y = (self.y + value) & DATA_MASK
            case isa.CrcInstr(flags=flags, src=src, dest=dest):  # applied in order: READ, RESET, SRC
                if isa.CrcFlag.READ in flags and dest is not None:
                    value = self.crc >> DATA_BITS if isa.CrcFlag.HIGH in flags else self.crc
                    self._write(dest, value & DATA_MASK, DATA_BITS, out, None)
                if isa.CrcFlag.RESET in flags:
                    self.crc = self.crc_init
                if src is not isa.CrcSrc.KEEP:
                    self.crc_src = src

    def _jmp_taken(self, cond: isa.JmpCond, inp: EngineIn) -> bool:
        match cond:
            case isa.JmpCond.ALWAYS:
                return True
            case isa.JmpCond.NOT_X:
                return self.x == 0
            case isa.JmpCond.X_DEC:
                taken, self.x = self.x != 0, (self.x - 1) & DATA_MASK
                return taken
            case isa.JmpCond.Y_DEC:
                taken, self.y = self.y != 0, (self.y - 1) & DATA_MASK
                return taken
            case isa.JmpCond.PIN:
                return self.config.jmp_pin is not None and bool((inp.pins >> self.config.jmp_pin) & 1)
            case isa.JmpCond.NOT_TXE:
                return bool(self.tx)
            case isa.JmpCond.TIMEOUT:
                taken, self.timeout = self.timeout, False
                return taken
            case isa.JmpCond.MATCH:
                taken, self.match = self.match, False
                return taken

    # Operands ----------------------------------------------------------

    def _read(self, src: isa.Src, inp: EngineIn) -> int:
        match src:
            case isa.Src.PINS:  # the IN window with its base pin at bit 0; pins outside it read as 0
                base, count = self.config.in_pins or (0, 0)
                return ((inp.pins >> base) | (inp.pins << (NUM_PINS - base))) & _mask(count)
            case isa.Src.OSR:
                return self.osr
            case isa.Src.X:
                return self.x
            case isa.Src.Y:
                return self.y
            case isa.Src.NULL:
                return 0
            case isa.Src.FLAGS:
                return self.flags(inp.events)
            case isa.Src.ISR:
                return self.isr

    def _write(
        self, dest: isa.Dest, value: int, bits: int, out: EngineOut, window: tuple[int, int] | None
    ) -> None:
        """Write `bits` bits of `value` to a destination; pins go to `window`."""
        match dest:
            case isa.Dest.PINS | isa.Dest.PINDIRS:
                if window is None:
                    return
                base, count = window
                for i in range(min(bits, count)):
                    pin = 1 << ((base + i) % NUM_PINS)
                    level = pin if (value >> i) & 1 else 0
                    if dest is isa.Dest.PINS:
                        out.pin_mask |= pin
                        out.pin_values = (out.pin_values & ~pin) | level
                    else:
                        out.dir_mask |= pin
                        out.dir_values = (out.dir_values & ~pin) | level
            case isa.Dest.OSR:
                self.osr, self.osr_count = value & DATA_MASK, 0  # full again
            case isa.Dest.X:
                self.x = value & DATA_MASK
            case isa.Dest.Y:
                self.y = value & DATA_MASK
            case isa.Dest.DADD:
                self.d = (self.d + value) & DEADLINE_MASK
            case isa.Dest.PC:
                self._goto(value)
            case isa.Dest.ISR:
                self.isr, self.isr_count = value & DATA_MASK, bits

    # Shift registers and FIFOs -----------------------------------------

    def _feed_crc(self, data: int, n: int, lsb_first: bool) -> None:
        """Step the CRC once per bit, in the order the bits were shifted.

        The CRC is a 32-bit Galois LFSR in reflected (LSB-first) form: feedback = CRC[0] ^ bit, then
        CRC = (CRC >> 1) ^ (POLY if feedback else 0). A w-bit CRC uses the low w bits; parity is POLY = 1.
        """
        order = range(n) if lsb_first else reversed(range(n))
        for i in order:
            feedback = (self.crc ^ (data >> i)) & 1
            self.crc >>= 1
            if feedback:
                self.crc ^= self.crc_poly & CRC_MASK

    def _shift_out(self, n: int) -> int:
        right = self.config.out_shift_right
        if right:
            data = self.osr & _mask(n)
            self.osr >>= n
        else:
            data = (self.osr >> (DATA_BITS - n)) & _mask(n)
            self.osr = (self.osr << n) & DATA_MASK
        self.osr_count = min(DATA_BITS, self.osr_count + n)
        if self.crc_src is isa.CrcSrc.OSR:
            self._feed_crc(data, n, lsb_first=right)
        return data

    def _shift_in(self, value: int, n: int) -> None:
        right = self.config.in_shift_right
        data = value & _mask(n)
        if right:
            self.isr = ((self.isr >> n) | (data << (DATA_BITS - n))) & DATA_MASK
        else:
            self.isr = ((self.isr << n) | data) & DATA_MASK
        self.isr_count = min(DATA_BITS, self.isr_count + n)
        if self.crc_src is isa.CrcSrc.ISR:
            self._feed_crc(data, n, lsb_first=right)

    # FIFO words are right-aligned. A right-shifting ISR fills from the top, so a push shifts it down by
    # 16 - count. A left-shifting OSR empties from the top, so a pull shifts the word up by 16 - the
    # autopull threshold (16 when autopull is off), making the first bit out bit (threshold - 1).

    def _push(self, out: EngineOut) -> None:
        word = self.isr >> (DATA_BITS - self.isr_count) if self.config.in_shift_right else self.isr
        self.rx.append(word)
        out.rx_push, out.rx_bits = word, self.isr_count
        self.isr, self.isr_count = 0, 0

    def _pull(self) -> None:
        word = self.tx.popleft()
        if not self.config.out_shift_right:
            word = (word << (DATA_BITS - self._pull_threshold)) & DATA_MASK
        self.osr, self.osr_count = word, 0


def next_events(events: int, outs: list[EngineOut], raise_mask: int = 0) -> int:
    """The shared events for the next cycle, from both engines' writes and any matcher raise.

    A raise wins over a clear of the same event on the same cycle, so no event is ever lost.
    """
    clear, raise_ = 0, raise_mask
    for out in outs:
        clear |= out.events_clear
        raise_ |= out.events_raise
    return ((events & ~clear) | raise_) & EVENTS_MASK
