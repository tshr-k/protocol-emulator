from pathlib import Path

import pytest

from model import stream
from model.asm import assemble
from model.chip import Chip, ChipIn
from model.consts import INPUT_LATENCY, MATCH_TRIG_LATENCY, OUTPUT_LATENCY
from model.matcher import MatchConfig, Trig
from model.registers import Reg

PROGRAMS = Path(__file__).parents[2] / "programs"
PARK = "\nend_: jmp end_"  # park here instead of running into empty program memory


def load(chip: Chip, index: int, src: str) -> None:
    prog = assemble(src + PARK)
    chip.configure(index, prog.config)
    chip.load_prog(index, prog.words)
    chip.write_reg(Reg.CTRL, 0x10001 << index)


def make(e0: str = "", e1: str = "") -> Chip:
    chip = Chip()
    for index, src in enumerate((e0, e1)):
        if src:
            load(chip, index, src)
    return chip


def tick(chip: Chip, n: int, pins: int = 0) -> None:
    for _ in range(n):
        chip.tick(ChipIn(pins))


# =========================================================================
# Reset and counter
# =========================================================================


def test_after_reset_only_output_only_pins_are_driven():
    out = Chip().outputs()
    assert (out.pins, out.enabled) == (0, 0xF000)


def test_reset_restores_chip_state():
    chip = make(".out_pins 0, 1\n.set_pins 0, 1\nset pindirs, 1\nset pins, 1\nevt raise, 1")
    tick(chip, 5, pins=0xFF0)
    chip.reset()
    assert (chip.counter, chip.events) == (0, 0)
    assert chip.outputs() == Chip().outputs()
    assert all(engine.halted for engine in chip.engines)


def test_counter_wraps_at_48_bits():
    chip = Chip()
    chip.counter = (1 << 48) - 1
    chip.tick()
    assert chip.counter == 0


# =========================================================================
# Outputs
# =========================================================================


def test_pin_write_reaches_pad_after_output_latency():
    chip = make(".set_pins 12, 1\nset pins, 1")  # acts on cycle 0
    levels = [chip.tick().pins >> 12 & 1 for _ in range(3)]
    assert levels.index(1) == OUTPUT_LATENCY


def test_same_deadline_lands_on_same_cycle_in_both_engines():
    src = ".period 20\n.set_pins {}, 1\ntime start\nset.at pins, 1"
    chip = make(src.format(12), src.format(13))
    levels = [chip.tick().pins >> 12 for _ in range(30)]
    assert set(levels) == {0b00, 0b11}


@pytest.mark.parametrize(("e0", "e1"), [(0b01, 0b10), (0b10, 0b01)])
def test_e0_wins_when_both_engines_write_pin(e0, e1):
    src = ".set_pins {}, 2\nset pindirs, {}\nset pins, {}"
    chip = make(src.format(0, e0, e0), src.format(0, e1, e1))
    tick(chip, 3)
    out = chip.outputs()
    assert (out.pins, out.enabled & 0xFF) == (e0, e0)


def test_engines_writing_different_pins_do_not_disturb_each_other():
    chip = make(".set_pins 12, 1\nset pins, 1", ".set_pins 13, 1\nset pins, 1")
    tick(chip, 2)
    assert chip.outputs().pins == 0x3000


def test_writes_to_fixed_direction_pins_are_ignored():
    chip = make(".set_pins 8, 8\nset pins, 0xFF\nset pindirs, 0")
    tick(chip, 3)
    out = chip.outputs()
    assert (out.pins, out.enabled) == (0xF000, 0xF000)


def test_open_drain_drives_low_and_releases_high():
    chip = make(".od_mask 1\n.set_pins 0, 2\nset pindirs, 3\nset pins, 3\nset pins, 0")
    chip.tick()  # directions written; both pins still at 0
    chip.tick()  # both written 1
    out = chip.outputs()
    assert (out.pins, out.enabled & 0xFF) == (0b10, 0b10)  # P0 released, P1 driven high
    chip.tick()
    out = chip.outputs()
    assert (out.pins, out.enabled & 0xFF) == (0b00, 0b11)  # both driven low


# =========================================================================
# Inputs
# =========================================================================


@pytest.mark.parametrize("pin", [0, 7, 8, 11])
def test_inputs_are_seen_after_synchroniser(pin):
    chip = make(f"wait 1, pin, {pin}\ntime stamp")
    e0 = chip.engines[0]
    chip.tick(ChipIn(1 << pin))  # high from cycle 0
    assert e0.pc == 0
    tick(chip, INPUT_LATENCY - 1, 1 << pin)
    assert e0.pc == 0
    tick(chip, 1, 1 << pin)
    assert e0.pc == 1


def test_pps_goes_through_synchroniser():
    chip = make("wait 1, pps, 0")
    for _ in range(INPUT_LATENCY):
        chip.tick(ChipIn(pps=True))
    assert chip.engines[0].pc == 0
    chip.tick()
    assert chip.engines[0].pc == 1


@pytest.mark.parametrize("samples", [1, 3, 5, 7])
@pytest.mark.parametrize("source, high", [("pin, 11", ChipIn(1 << 11)), ("pps, 0", ChipIn(pps=True))])
def test_glitch_filter_hides_short_pulses_from_engines(monkeypatch, source, high, samples):
    monkeypatch.setattr("model.chip.GLITCH_FILTER_SAMPLES", samples)
    latency = samples // 2
    chip = make(f"wait 1, {source}\ntime stamp")
    chip.glitch_filter = True
    for _ in range(latency):  # one cycle short of a majority
        chip.tick(high)
    tick(chip, 20)
    assert chip.engines[0].pc == 0
    for cycle in range(INPUT_LATENCY + latency):
        chip.tick(high if cycle <= latency else ChipIn())
    assert chip.engines[0].pc == 0
    chip.tick()
    assert chip.engines[0].pc == 1


def test_driven_pin_reads_back_own_level():
    chip = make(".set_pins 0, 1\n.in_pins 0, 2\nset pindirs, 1\nwait 1, pin, 1\nmov x, pins")
    tick(chip, 10, pins=0b11)  # the outside world holds both high, but the chip drives P0 low
    assert chip.engines[0].x == 0b10


def test_released_open_drain_pin_reads_outside_level():
    src = ".od_mask 1\n.set_pins 0, 1\n.in_pins 0, 1\nset pins, 1\nset pindirs, 1\nwait 1, pin, 8\nmov x, pins"
    for level in (0, 1):  # 0: another device holds the line low, as in I2C clock stretching
        chip = make(src)
        tick(chip, 10, pins=0x100 | level)
        assert chip.engines[0].x == level


@pytest.mark.parametrize("pin", [0, 7, 12, 15])
def test_reading_back_output_takes_same_time_on_every_pin(pin):
    chip = make(f".set_pins {pin}, 1\nset pindirs, 1\nset pins, 1\nwait 1, pin, {pin}")
    cycles = 0
    while chip.engines[0].pc != 3:
        chip.tick()
        cycles += 1
        assert cycles < 20
    # The write acts on cycle 1. WAIT sees it after both latencies, and its tick is the one after that cycle
    assert cycles == 1 + OUTPUT_LATENCY + INPUT_LATENCY + 1


def test_outside_levels_on_output_only_pins_are_ignored():
    chip = make(".set_pins 12, 4\n.in_pins 12, 4\nset pins, 0b1010\nwait 1, pin, 15\nmov x, pins")
    tick(chip, 10, pins=0xF000)
    assert chip.engines[0].x == 0b1010


# =========================================================================
# Shared events
# =========================================================================


def test_event_wakes_other_engine_on_next_cycle():
    chip = make("wait 1, event, 2", "evt raise, 4")
    chip.tick()
    assert (chip.events, chip.engines[0].pc) == (4, 0)
    chip.tick()
    assert (chip.events, chip.engines[0].pc) == (0, 1)  # WAIT clears the event it ends on


# =========================================================================
# Capture
# =========================================================================


def drain(chip: Chip) -> list[stream.Record]:
    """Let everything queued reach the buffer, then read it all."""
    tick(chip, 100)
    return stream.decode(chip.read_stream(chip.stream.level))


def capture(mask: int = 0, e0: str = "", e1: str = "") -> Chip:
    chip = make(e0, e1)
    chip.set_capture(True, mask)
    return chip


def test_edge_is_logged_when_engines_see_it():
    chip = capture(mask=0xFF)
    for pins in (0, 0, 0, 0b101, 0b101, 0b100):
        chip.tick(ChipIn(pins))
    tick(chip, 20, pins=0b100)
    chip.set_capture(False)
    assert drain(chip) == [
        stream.SyncRecord(3 + INPUT_LATENCY),
        stream.EdgeRecord(3 + INPUT_LATENCY, 0b101),  # two pins changing together make one record
        stream.EdgeRecord(5 + INPUT_LATENCY, 0b100),
    ]


def test_only_masked_pins_log_edges_but_records_show_all_eight():
    chip = capture(mask=0b01)
    for pins in (0b10, 0b11, 0xF01):
        chip.tick(ChipIn(pins))
    tick(chip, 5, pins=0xF01)
    chip.set_capture(False)
    assert drain(chip)[1:] == [stream.EdgeRecord(1 + INPUT_LATENCY, 0b11)]


def test_glitch_filter_delays_captured_edges_and_hides_glitches(monkeypatch):
    monkeypatch.setattr("model.chip.GLITCH_FILTER_SAMPLES", 3)
    chip = capture(mask=0xFF)
    chip.glitch_filter = True
    # P0 changes on cycles 3, 7 and 9. P1 glitches high on cycle 5 and P0 glitches low on cycle 11
    for pins in (0, 0, 0, 1, 1, 0b11, 1, 0, 0, 1, 1, 0, 1, 1):
        chip.tick(ChipIn(pins))
    tick(chip, 5, pins=1)
    chip.set_capture(False)
    latency = INPUT_LATENCY + 1
    assert drain(chip)[1:] == [
        stream.EdgeRecord(3 + latency, 1),
        stream.EdgeRecord(7 + latency, 0),
        stream.EdgeRecord(9 + latency, 1),
    ]


def test_pps_rising_edge_is_latched_counted_and_logged():
    chip = capture()
    for cycle in range(30):
        chip.tick(ChipIn(pps=cycle in (4, 5, 6, 20)))
    assert (chip.pps_last, chip.pps_count) == (20 + INPUT_LATENCY, 2)
    assert [r for r in drain(chip) if isinstance(r, stream.PpsRecord)] == [
        stream.PpsRecord(4 + INPUT_LATENCY),
        stream.PpsRecord(20 + INPUT_LATENCY),
    ]


def test_nothing_is_logged_while_capture_is_off():
    chip = make("time stamp")
    chip.set_capture(False, mask=0xFF)
    chip.tick(ChipIn(1, pps=True))
    tick(chip, 10)
    assert chip.pps_count == 1  # PPS_LAST and PPS_COUNT don't depend on the stream
    assert chip.read_stream(3) == bytes([stream.EMPTY] * 3)


def test_turning_capture_on_again_starts_with_sync():
    chip = capture(mask=1)
    tick(chip, 10, pins=1)
    chip.set_capture(False)
    tick(chip, 10, pins=0)
    chip.set_capture(True, mask=1)
    tick(chip, 10, pins=1)
    chip.set_capture(False)
    kinds = [type(r) for r in drain(chip)]
    assert kinds == [stream.SyncRecord, stream.EdgeRecord] * 2


def test_records_from_same_cycle_go_in_fixed_order():
    # Both engines stamp late on cycle 3, when a PPS and a pin edge from cycle 1 come through too
    src = "set x, {}\nset y, 0\ntime now\ntime.at stamp"
    chip = capture(0xFF, src.format(7), src.format(9))
    chip.tick()
    for _ in range(9):
        chip.tick(ChipIn(1, pps=True))
    chip.set_capture(False)
    t = 1 + INPUT_LATENCY
    assert drain(chip) == [
        stream.SyncRecord(t),
        stream.PpsRecord(t),
        stream.LateRecord(t, 0),
        stream.StampRecord(t, 7, 0),
        stream.LateRecord(t, 1),
        stream.StampRecord(t, 9, 1),
        stream.EdgeRecord(t, 1),
    ]


# =========================================================================
# Matcher
# =========================================================================


def arm(chip: Chip, **config) -> None:
    chip.configure_matcher(MatchConfig(**config))
    chip.write_reg(Reg.CTRL, 0x0200_0200)


@pytest.mark.parametrize("engine", [0, 1])
def test_trig_changes_exact_latency_after_push(engine):
    src = "set x, 5\nmov isr, x\nset y, 0\npush"  # pushes on cycle 3
    chip = make(**{f"e{engine}": src})
    arm(chip, pattern=5, mask=0xFFFF, engine=engine, trig=Trig.PULSE)
    levels = [chip.tick().trig for _ in range(10)]
    assert levels.index(True) == 3 + MATCH_TRIG_LATENCY
    assert levels.count(True) == 1


def test_matcher_ignores_other_engine():
    chip = make("push", "mov isr, x\npush")
    arm(chip, engine=0, trig=Trig.PULSE)
    assert not any(chip.tick().trig for _ in range(10))


def test_autopush_feeds_matcher_word_length():
    # P0 is high from cycle 0, but the first IN runs before that gets through the synchroniser
    chip = make(".in_pins 0, 1\n.autopush 3\n.in_shift right\nl: in pins, 1\njmp l")
    arm(chip, pattern=0b110_111_111, mask=0x3FF)
    for _ in range(40):
        chip.tick(ChipIn(1))
        if not chip.matcher.enabled:
            break
    assert list(chip.engines[0].rx) == [0b110, 0b111, 0b111]


def test_match_flag_event_and_trig_arrive_together():
    # E0 pushes on cycle 1, and both of E1's ways of noticing act on the cycle TRIG changes
    seen = 1 + MATCH_TRIG_LATENCY
    chip = make("mov isr, x\npush", "wait 1, event, 2\ntime stamp")
    arm(chip, trig=Trig.PULSE, set_match=True, events=0b100)
    for _ in range(seen):
        assert not chip.tick().trig
        assert chip.engines[1].pc == 0
    assert [engine.match for engine in chip.engines] == [True, True]
    assert chip.events == 0b100
    assert chip.tick().trig
    assert chip.engines[1].pc == 1


def test_unselected_actions_do_not_happen():
    chip = capture(e0="mov isr, x\npush")
    arm(chip)
    tick(chip, 10)
    assert not chip.matcher.enabled  # it fired
    assert (chip.events, chip.engines[0].match, chip.engines[1].match) == (0, False, False)
    chip.set_capture(False)
    assert drain(chip) == []


def test_match_record_follows_stamps_and_precedes_edge():
    # E0 pushes on cycle 1, so the matcher fires on cycle 2; both engines stamp then, and an edge arrives
    chip = capture(0x01, "mov isr, x\npush\ntime stamp", "set y, 0\nset y, 0\ntime stamp")
    arm(chip, log=True)
    tick(chip, 10, pins=1)
    chip.set_capture(False)
    assert drain(chip) == [
        stream.SyncRecord(2),
        stream.StampRecord(2, 0, 0),
        stream.StampRecord(2, 0, 1),
        stream.MatchRecord(2),
        stream.EdgeRecord(2, 1),
    ]


# =========================================================================
# Programs
# =========================================================================


def test_uart_tx_end_to_end():
    period, byte = 417, 0x4B
    chip = make((PROGRAMS / "uart_tx.asm").read_text())
    chip.engines[0].push_tx(byte)
    line = [chip.tick() for _ in range(12 * period)]
    levels = [out.pins & 1 for out in line]
    assert [out.enabled & 1 for out in line[:4]] == [0, 0, 1, 1]
    assert levels[2] == 1  # the line goes straight from undriven to idle high

    start = next(c for c in range(10, len(levels)) if levels[c] == 0)
    assert start == 3 + period + OUTPUT_LATENCY  # `time start` runs on cycle 3
    sampled = [levels[start + period * i + period // 2] for i in range(10)]
    assert sampled == [0, *[(byte >> i) & 1 for i in range(8)], 1]
    for i in range(1, 10):  # every edge lands exactly on a bit boundary
        if sampled[i] != sampled[i - 1]:
            edge = start + period * i
            assert (levels[edge - 1], levels[edge]) == (sampled[i - 1], sampled[i])


def test_captured_uart_frame_has_exact_bit_times():
    period, byte = 417, 0x4B
    chip = capture(0x01, (PROGRAMS / "uart_tx.asm").read_text())
    chip.engines[0].push_tx(byte)
    tick(chip, 12 * period)
    edges = [r for r in drain(chip) if isinstance(r, stream.EdgeRecord)]
    # The program turns the pin on, idling high, on cycle 1
    assert edges.pop(0) == stream.EdgeRecord(1 + OUTPUT_LATENCY + INPUT_LATENCY, 1)

    bits = [1, 0, *[(byte >> i) & 1 for i in range(8)], 1]
    start = 3 + period + OUTPUT_LATENCY + INPUT_LATENCY
    changes = [i for i in range(1, len(bits)) if bits[i] != bits[i - 1]]
    assert edges == [stream.EdgeRecord(start + period * (i - 1), bits[i]) for i in changes]
