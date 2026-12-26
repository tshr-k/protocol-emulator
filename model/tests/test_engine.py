import binascii
from collections.abc import Callable
from pathlib import Path

import pytest

from model import stream
from model.asm import assemble
from model.consts import FIFO_DEPTH, OUTPUT_LATENCY, PC_CHANGE_CYCLES
from model.engine import (
    ERR_BAD_PINCFG,
    ERR_ILLEGAL,
    ERR_LOAD_WHILE_RUNNING,
    ERR_RX_UNDERFLOW,
    ERR_TX_OVERFLOW,
    FLAG_LATE,
    FLAG_MATCH,
    Engine,
    EngineConfig,
    EngineIn,
    EngineOut,
    next_events,
)

PROGRAMS = Path(__file__).parents[2] / "programs"


class EngineBench:
    """One engine driven cycle by cycle, with just enough of a chip around it.

    It keeps the pin values the engine drives and records every change, merges event writes the way the
    chip will, and collects stream records. `inputs` is what the engine sees on its pins (tests that
    read pins don't also drive them). Every program gets a final `end_: jmp end_` so it parks there
    instead of running into the empty program memory (which is `jmp 0`).
    """

    def __init__(self, src: str, *, tx=(), start: int = 0, poly: int = 0, init: int = 0) -> None:
        self.prog = assemble(src + "\nend_: jmp end_")
        self.e = Engine()
        self.e.crc_poly, self.e.crc_init = poly, init
        self.e.configure(self.prog.config)
        self.e.load(self.prog.words)
        for word in tx:
            self.e.push_tx(word)
        self.e.run()
        self.cycle = start
        self.inputs = 0
        self.pps = False
        self.events = 0
        self.pins = 0
        self.dirs = 0
        self.edges: list[tuple[int, int]] = []  # (cycle the instruction acted, new pin values)
        self.records: list = []
        self.last = EngineOut()

    def tick(self, n: int = 1) -> EngineOut:
        for _ in range(n):
            out = self.e.tick(EngineIn(self.cycle, self.inputs, self.pps, self.events))
            pins = (self.pins & ~out.pin_mask) | out.pin_values
            if pins != self.pins:
                self.edges.append((self.cycle, pins))
            self.pins = pins
            self.dirs = (self.dirs & ~out.dir_mask) | out.dir_values
            self.events = next_events(self.events, [out])
            self.records += out.records
            self.last = out
            self.cycle += 1
        return self.last

    def run_until(self, done: Callable[[], bool], limit: int = 10_000) -> None:
        for _ in range(limit):
            if done():
                return
            self.tick()
        pytest.fail(f"not done after {limit} cycles (pc = {self.e.pc})")

    def finish(self, limit: int = 10_000) -> "EngineBench":
        """Run until the program reaches the final `end_` loop."""
        self.run_until(lambda: self.e.pc == self.prog.labels["end_"], limit)
        return self


def run(src: str, **kwargs) -> Engine:
    return EngineBench(src, **kwargs).finish().e


# =========================================================================
# Issue timing (timing contract, item 1)
# =========================================================================


def test_one_cycle_per_instruction():
    b = EngineBench("set x, 1\nset x, 2\nset x, 3")
    b.tick(2)
    assert (b.e.pc, b.e.x) == (2, 2)


def test_taken_jump_costs_extra_cycle():
    b = EngineBench("jmp skip\nset x, 1\nskip: set x, 2")
    b.tick(PC_CHANGE_CYCLES)
    assert (b.e.pc, b.e.x) == (2, 0)  # the second cycle is the bubble
    b.tick()
    assert b.e.x == 2


def test_untaken_jump_costs_one_cycle():
    b = EngineBench("set x, 1\njmp !x, 0\nset y, 5")
    b.tick(3)
    assert b.e.y == 5


def test_pc_write_costs_extra_cycle():
    b = EngineBench("set pc, 2\nset x, 1\nset x, 2")
    b.tick(2)
    assert b.e.x == 0
    b.tick()
    assert b.e.x == 2


# =========================================================================
# Deadlines (timing contract, items 2-5)
# =========================================================================


def test_at_acts_on_deadline_cycle():
    b = EngineBench(".period 10\n.set_pins 0, 1\ntime start\nset.at pins, 1\nset.at pins, 0").finish()
    assert b.edges == [(10, 1), (20, 0)]  # the pad follows OUTPUT_LATENCY later; the chip's job
    assert not b.e.late
    assert OUTPUT_LATENCY == 1


def test_advance_comes_after_instructions_own_effect():
    e = run(".period 5\ntime start\nset.at dadd, 30")
    assert e.d == 5 + 30 + 5


def test_deadline_compare_is_wrap_safe():
    b = EngineBench(".set_pins 0, 1\nset.at pins, 1", start=0xFFFF_FFF8)
    b.e.d = 0x4  # 12 cycles ahead, across the 32-bit wrap
    b.finish()
    assert b.edges == [(0x1_0000_0004, 1)]
    assert not b.e.late


def test_deadline_in_past_acts_now_and_is_late():
    b = EngineBench(".set_pins 0, 1\nset.at pins, 1", start=1000)
    b.e.d = 900
    b.finish()
    assert b.edges == [(1000, 1)]
    assert b.e.late
    assert b.records == [stream.LateRecord(1000)]


def test_late_halt_stops_before_acting():
    b = EngineBench(".late halt\n.set_pins 0, 1\nset.at pins, 1", start=50)
    b.e.d = 10
    b.tick()
    assert b.e.halted and b.e.late
    assert b.records == [stream.LateRecord(50)]
    assert b.edges == []


def test_late_record_comes_before_stamp():
    b = EngineBench("set x, 7\ntime.at stamp", start=100)
    b.e.d = 0
    b.finish()
    assert b.records == [stream.LateRecord(101), stream.StampRecord(101, 7)]


def test_at_with_fifo_acts_when_both_allow():
    b = EngineBench(".period 10\ntime start\npull.at")
    b.run_until(lambda: b.cycle == 15)
    assert b.e.pc == 1  # D was reached at 10, but TX is empty
    b.e.push_tx(0xBEEF)  # write-through: visible to this cycle's tick
    b.tick()
    assert b.e.osr == 0xBEEF
    assert b.records == [stream.LateRecord(15)]
    assert b.e.d == 20


def test_skipped_at_transfer_still_waits_and_advances():
    b = EngineBench(".period 10\ntime start\npull.at orskip").finish()
    assert b.e.d == 20
    assert not b.e.late
    assert b.cycle == 10 + 1  # acted on cycle 10, the deadline


# =========================================================================
# WAIT (timing contract, item 6)
# =========================================================================


def test_wait_pin():
    b = EngineBench(".set_pins 0, 1\nwait 1, pin, 3\nset pins, 1")
    b.tick(5)
    assert b.e.pc == 0
    b.inputs = 1 << 3
    b.finish()
    assert b.edges == [(6, 1)]


def test_wait_to_times_out_on_d_without_advancing_it():
    e = run(
        """
        .period 10
                time    start
                wait.to 1, pin, 0
                jmp     timeout, yes
                set     x, 1
                jmp     end_
        yes:    set     x, 2
        """
    )
    assert e.x == 2
    assert not e.timeout  # the jump cleared it
    assert e.d == 10


def test_wait_to_signal_wins_on_deadline_cycle():
    b = EngineBench("wait.to 1, pin, 0")
    b.e.timeout = True
    b.inputs = 1
    b.finish()
    assert not b.e.timeout


def test_wait_pps():
    b = EngineBench("wait 1, pps")
    b.tick(3)
    assert b.e.pc == 0
    b.pps = True
    b.finish()


def test_two_engines_waiting_on_one_event_both_wake():
    engines = []
    for _ in range(2):
        e = Engine()
        e.load(assemble("wait 1, event, 2\nset x, 1").words)
        e.run()
        engines.append(e)
    events = 0b0100
    outs = [e.tick(EngineIn(0, events=events)) for e in engines]
    assert [e.pc for e in engines] == [1, 1]
    assert next_events(events, outs) == 0  # each wait clears the event as it ends


def test_raise_wins_over_clear():
    outs = [EngineOut(events_clear=0b0011), EngineOut(events_raise=0b0001)]
    assert next_events(0b0011, outs) == 0b0001
    assert next_events(0b0000, [EngineOut(events_clear=0b1000)], raise_mask=0b1000) == 0b1000


# =========================================================================
# OSR, OUT and autopull
# =========================================================================


def _expected_uart_edges(byte: int, start: int, period: int) -> list[tuple[int, int]]:
    levels = [(start, 0)] + [(start + period * (i + 1), (byte >> i) & 1) for i in range(8)]
    levels.append((start + period * 9, 1))
    edges, level = [(0, 1)], 1
    for cycle, value in levels:
        if value != level:
            edges.append((cycle, value))
            level = value
    return edges


def test_uart_tx_edges():
    b = EngineBench((PROGRAMS / "uart_tx.asm").read_text(), tx=[0x55])
    b.tick(5000)
    # `time start` runs at cycle 3, so the start bit is at 3 + P
    assert b.edges == _expected_uart_edges(0x55, start=3 + 417, period=417)


@pytest.mark.parametrize(("shift", "first_bit"), [("right", 1), ("left", 0)])
def test_fifo_words_are_right_aligned_for_both_shift_directions(shift, first_bit):
    word = 0x25  # 0b00100101: bit 0 is 1, bit 7 is 0
    e = run(f".out_shift {shift}\n.autopull 8\nout x, 8", tx=[word])
    assert e.x == word
    e = run(f".out_shift {shift}\n.autopull 8\nout x, 1", tx=[word])
    assert e.x == first_bit


def test_autopull_refills_in_background():
    b = EngineBench(".autopull 8\nset x, 0\nset x, 0", tx=[1, 2])
    b.tick()
    assert b.e.osr == 1
    assert list(b.e.tx) == [2]


def test_out_stalls_on_empty_tx_then_sees_word_pushed_that_cycle():
    b = EngineBench(".autopull 16\nout x, 16")
    b.tick(3)
    assert b.e.pc == 0
    b.e.push_tx(0x1234)
    b.tick()
    assert b.e.x == 0x1234


def test_bits_past_end_of_osr_read_as_zero():
    e = run("pull\nout x, 12\nout y, 8", tx=[0xABCD])
    assert (e.x, e.y) == (0xBCD, 0x0A)


def test_out_crossing_threshold_keeps_shifting_same_word():
    e = run(".autopull 8\nout x, 5\nout y, 5", tx=[0x03FF, 0])
    assert (e.x, e.y) == (0x1F, 0x1F)  # y gets bits 9:5 of the first word, as on PIO


def test_out_pins_drives_at_most_window():
    b = EngineBench(".out_pins 4, 2\npull\nout pins, 4", tx=[0xF])
    b.finish()
    assert b.pins == 0b11_0000


def test_out_dadd_is_scaled_and_set_dadd_is_not():
    assert run(".scale 2\npull\nout dadd, 8", tx=[3]).d == 12
    assert run(".scale 2\nset dadd, 3").d == 3


def test_mov_osr_makes_it_full():
    e = run(".autopull 16\nset x, 0x5A\nmov osr, x\nout y, 8")  # no TX word needed
    assert e.y == 0x5A


# =========================================================================
# ISR, IN and autopush
# =========================================================================


@pytest.mark.parametrize(("shift", "word"), [("right", 0x4D), ("left", 0xD4)])
def test_autopush_word_is_right_aligned(shift, word):
    b = EngineBench(f".in_pins 0, 4\n.in_shift {shift}\n.autopush 8\nin pins, 4\nin pins, 4")
    b.inputs = 0xD
    b.tick()
    b.inputs = 0x4
    b.finish()
    assert list(b.e.rx) == [word]


def test_in_pins_reads_from_window_base():
    b = EngineBench(".in_pins 4, 4\nin pins, 4\npush")
    b.inputs = 0xA0
    b.finish()
    assert list(b.e.rx) == [0xA]


@pytest.mark.parametrize(("shift", "isr"), [("right", 0x2000), ("left", 0b001)])
def test_in_reads_pins_outside_window_as_zero(shift, isr):
    b = EngineBench(f".in_pins 4, 1\n.in_shift {shift}\nin pins, 3")
    b.inputs = 0xFFFF
    b.finish()
    assert b.e.isr == isr
    assert b.e.isr_count == 3  # still shifts in all 3 bits


def test_mov_from_pins_reads_whole_in_window():
    b = EngineBench(".in_pins 4, 2\nmov x, pins")
    b.inputs = 0xF0
    assert b.finish().e.x == 0b11


def test_autopush_stalls_while_rx_is_full():
    b = EngineBench(".autopush 16\nl: in null, 16\njmp l")
    b.tick(50)
    assert len(b.e.rx) == FIFO_DEPTH
    assert b.e.pc == 0
    b.e.pop_rx()
    b.tick()
    assert len(b.e.rx) == FIFO_DEPTH


def test_push_stalls_while_rx_is_full():
    b = EngineBench("push\npush\npush\npush\npush\nset y, 1")
    b.tick(20)
    assert (b.e.pc, b.e.y) == (4, 0)
    b.e.pop_rx()
    b.finish()
    assert b.e.y == 1


def test_iffull_uses_shift_count_of_write():
    # Autopush off, so the threshold is 16: SET writes 8 bits, MOV writes 16
    e = run("set x, 7\nset isr, 5\npush iffull orskip\nmov isr, x\npush iffull")
    assert list(e.rx) == [7]


def test_out_isr_count_is_bit_count():
    assert run("pull\nout isr, 4", tx=[0xF]).isr_count == 4


def test_pull_orskip_on_empty_tx_does_nothing():
    e = run("pull orskip\nset x, 1")
    assert e.x == 1


# =========================================================================
# SET, MOV, TIME, ADDI, JMP, EVT
# =========================================================================


def test_set_pins_and_pindirs_use_set_window():
    b = EngineBench(".set_pins 2, 3\nset pins, 0b11111\nset pindirs, 0b101").finish()
    assert b.pins == 0b11100
    assert b.dirs == 0b10100


def test_mov_operations():
    e = run("set x, 0b1011\nmov y, ~x\nmov isr, ::x")
    assert e.y == 0xFFF4
    assert e.isr == 0xD000


def test_mov_flags():
    b = EngineBench("mov x, flags")
    b.e.late = True
    b.e.match = True
    b.events = 0b0101
    assert b.finish().e.x == 0b0101 | FLAG_LATE | FLAG_MATCH


def test_time_setp():
    assert run("set y, 0x12\nset x, 0xFF\ntime setp").p == 0x12_00FF


def test_time_start_uses_counter():
    assert run(".period 7\ntime start", start=1000).d == 1007


def test_addi_wraps():
    e = run("addi x, -1\naddi y, 127")
    assert (e.x, e.y) == (0xFFFF, 127)


def test_jmp_x_dec_loop():
    e = run("set x, 3\nl: addi y, 1\njmp x--, l")
    assert (e.y, e.x) == (4, 0xFFFF)


@pytest.mark.parametrize(("tx", "x"), [([1], 2), ([], 1)])
def test_jmp_not_txe(tx, x):
    assert run("jmp !txe, yes\nset x, 1\njmp end_\nyes: set x, 2", tx=tx).x == x


def test_jmp_pin():
    b = EngineBench(".jmp_pin 5\njmp pin, yes\nset x, 1\njmp end_\nyes: set x, 2")
    b.inputs = 1 << 5
    assert b.finish().e.x == 2


def test_matcher_set_wins_over_jmp_match_clear():
    b = EngineBench("l: jmp match, l")
    b.e.match = True
    b.e.set_match()
    b.tick()
    assert b.e.pc == 0  # the jump was taken, clearing MATCH...
    assert b.e.match    # ...but the matcher's set on the same cycle wins


def test_evt():
    b = EngineBench("evt raise, 0b0011, irq\nevt clear, 0b0001")
    out = b.tick()
    assert (out.events_raise, out.irq) == (0b0011, True)
    assert b.tick().events_clear == 0b0001
    assert b.events == 0b0010


# =========================================================================
# CRC
# =========================================================================


def _crc_of(data: bytes, poly: int, init: int) -> int:
    b = EngineBench(".autopull 8\ncrc reset|osr\nl: out null, 8\njmp l", poly=poly, init=init)
    pending = list(data)
    for _ in range(len(data) * 4 + 20):
        while pending and len(b.e.tx) < FIFO_DEPTH:
            b.e.push_tx(pending.pop(0))
        b.tick()
    return b.e.crc


def test_crc32_matches_binascii():
    data = b"123456789"
    assert _crc_of(data, 0xEDB8_8320, 0xFFFF_FFFF) ^ 0xFFFF_FFFF == binascii.crc32(data)


def test_parity_is_one_bit_crc():
    assert _crc_of(bytes([0b1011]), poly=1, init=0) == 1
    assert _crc_of(bytes([0b1001]), poly=1, init=0) == 0


def test_crc_read_and_reset():
    b = EngineBench("crc read|high, x\ncrc read, y\ncrc reset|osr\ncrc reset", init=0xAA)
    b.e.crc = 0x1234_5678
    e = b.finish().e
    assert (e.x, e.y, e.crc) == (0x1234, 0x5678, 0xAA)
    assert e.crc_src.name == "OSR"  # SRC 0 keeps the current feed


# =========================================================================
# Host interface and errors
# =========================================================================


@pytest.mark.parametrize("word", [0xB000, 0x9500])  # reserved opcode; ADDI to DADD
def test_illegal_word_halts(word):
    e = Engine()
    e.load([word])
    e.run()
    e.tick(EngineIn(0))
    assert e.halted
    assert e.errors == ERR_ILLEGAL


def test_fifo_errors():
    e = Engine()
    for i in range(FIFO_DEPTH):
        assert e.push_tx(i)
    assert not e.push_tx(99)
    assert list(e.tx) == [0, 1, 2, 3]
    assert e.pop_rx() == 0
    assert e.errors == ERR_TX_OVERFLOW | ERR_RX_UNDERFLOW
    e.clear_errors(ERR_TX_OVERFLOW)
    assert e.errors == ERR_RX_UNDERFLOW


def test_load_while_running_is_ignored():
    e = Engine()
    e.run()
    e.load([0x4001])
    assert e.errors == ERR_LOAD_WHILE_RUNNING
    e.halt()
    e.load([0x4001])
    e.run()
    e.tick(EngineIn(0))
    assert e.pc == 1  # `set pins, 1`, not the reset `jmp 0`


@pytest.mark.parametrize(
    ("field", "bad", "good"),
    [
        ("period", [-1, 1 << 24], [0, (1 << 24) - 1]),
        ("jmp_pin", [-1, 16], [None, 0, 15]),
        ("od_mask", [-1, 0x100], [0, 0xFF]),
        ("autopull", [0, 17], [None, 1, 16]),
        ("autopush", [0, 17], [None, 1, 16]),
        ("scale", [-1, 8], [0, 7]),
        ("out_pins", [(-1, 1), (16, 1), (0, 0), (0, 17)], [None, (0, 16), (15, 1)]),
        ("set_pins", [(-1, 1), (16, 1), (0, 0), (0, 9)], [None, (0, 8), (15, 1)]),
        ("in_pins", [(-1, 1), (16, 1), (0, 0), (0, 17)], [None, (0, 16), (15, 1)]),
    ],
)
def test_config_rejects_only_what_registers_cannot_hold(field, bad, good):
    for value in bad:
        with pytest.raises(ValueError, match=field):
            EngineConfig(**{field: value})
    for value in good:
        EngineConfig(**{field: value})


def test_config_allows_window_that_wraps():
    e = Engine()
    e.configure(EngineConfig(out_pins=(14, 4)))  # P14, P15, P0, P1
    assert e.errors == 0


@pytest.mark.parametrize(
    ("config", "bad"),
    [
        (EngineConfig(out_pins=(6, 4)), True),   # P6-P9
        (EngineConfig(set_pins=(11, 1)), True),
        (EngineConfig(out_pins=(0, 8), set_pins=(12, 4)), False),
        (EngineConfig(in_pins=(8, 4)), False),   # reading P8-P11 is fine
    ],
)
def test_bad_pincfg(config, bad):
    e = Engine()
    e.configure(config)
    assert bool(e.errors & ERR_BAD_PINCFG) == bad


def test_configure_replaces_p():
    e = run(".period 9\nset x, 1\ntime setp")
    assert e.p == 1
    e.configure(EngineConfig(period=9))
    assert e.p == 9


def test_reset_keeps_program_memory():
    b = EngineBench("set x, 5").finish()
    b.e.reset()
    assert (b.e.halted, b.e.x, b.e.pc) == (True, 0, 0)
    b.e.run()
    assert b.finish().e.x == 5


# =========================================================================
# Stepping and fast-forward
# =========================================================================


def test_step_runs_one_instruction():
    b = EngineBench(".period 10\nset x, 1\njmp next\nnext: time start\nset.at x, 9")
    b.e.halt()
    cycles = []
    for _ in range(4):
        b.e.step()
        start = b.cycle
        b.run_until(lambda: not b.e.step_pending)
        assert b.e.halted
        cycles.append(b.cycle - start)
    assert b.e.x == 9
    # set; jmp; time start (after the jmp's bubble); set.at (waits for D = 13)
    assert cycles == [1, 1, 2, 10]


def test_halt_abandons_pending_step():
    b = EngineBench("wait 1, pin, 0")
    b.e.halt()
    b.e.step()
    b.tick(3)
    assert b.e.step_pending
    b.e.halt()
    assert not b.e.step_pending
    b.inputs = 1
    b.tick()
    assert b.e.pc == 0


def test_step_is_ignored_while_running():
    e = Engine()
    e.run()
    e.step()
    assert not e.step_pending


def test_next_wake():
    b = EngineBench(".period 100\ntime start\nset.at x, 1")
    b.tick()
    assert b.e.next_wake(b.cycle) == 0       # running
    b.tick()
    assert b.e.next_wake(b.cycle) == 100 - 2  # stalled on D = 100
    b.e.halt()
    assert b.e.next_wake(b.cycle) is None
    b.e.step()
    assert b.e.next_wake(b.cycle) == 100 - 2  # a pending step runs, so it is back to waiting on D


def test_next_wake_waiting_on_input():
    b = EngineBench("wait 1, pin, 0")
    b.tick()
    assert b.e.next_wake(b.cycle) is None
