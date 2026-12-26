import random

import pytest

from model import stream
from model.asm import assemble
from model.chip import Chip, ChipIn
from model.consts import INPUT_LATENCY, OUTPUT_LATENCY
from model.engine import EngineConfig
from model.matcher import MatchConfig, Trig
from model.registers import EngineReg, Reg, engine_reg

RUN, STEP, CAPTURE = 1, 1 << 4, 1 << 8


def ctrl(chip: Chip, set_: int = 0, clear: int = 0) -> None:
    chip.write_reg(Reg.CTRL, (set_ | clear) << 16 | set_)


def make(e0: str = "", e1: str = "") -> Chip:
    chip = Chip()
    for i, src in enumerate((e0, e1)):
        prog = assemble(src + "\nend_: jmp end_")
        chip.configure(i, prog.config)
        chip.load_prog(i, prog.words)
    return chip


def tick(chip: Chip, n: int = 1, inp: ChipIn = ChipIn()) -> None:
    for _ in range(n):
        chip.tick(inp)


def word(instr: str) -> int:
    return assemble(instr).words[0]


# =========================================================================
# Map
# =========================================================================

# Address -> the bits that read back exactly what was written, from the spec's register tables
READ_WRITE = {
    Reg.IRQ_EN: 0x0007_0703,
    Reg.CAP_CFG: 0x1FF,
    Reg.BUF_CFG: 0x07FF_3FF3,
    Reg.PPS_OUT_LO: 0xFFFF_FFFF,
    Reg.PPS_OUT_HI: 0xFFFF_FFFF,
    Reg.MATCH_PATTERN: 0xFFFF_FFFF,
    Reg.MATCH_MASK: 0xFFFF_FFFF,
    Reg.MATCH_CFG: 0xFFFF_0FFC,
}
ENGINE_READ_WRITE = {
    EngineReg.PINCFG: 0x3FFF_FFFF,
    EngineReg.SHIFTCFG: 0x001F_1F77,
    EngineReg.OD_MASK: 0xFF,
    EngineReg.P: 0xFF_FFFF,
    EngineReg.D: 0xFFFF_FFFF,
    EngineReg.CRC_POLY: 0xFFFF_FFFF,
    EngineReg.CRC_INIT: 0xFFFF_FFFF,
    EngineReg.PC: 0xFF,
}
ALL_READ_WRITE = READ_WRITE | {
    engine_reg(i, reg): mask for i in range(2) for reg, mask in ENGINE_READ_WRITE.items()
}


def test_config_registers_read_back_only_bits_that_exist():
    chip = Chip()
    rng = random.Random(1)
    for _ in range(20):
        written = {addr: rng.getrandbits(32) for addr in ALL_READ_WRITE}
        for addr, value in written.items():
            chip.write_reg(addr, value)
        for addr, value in written.items():
            assert chip.read_reg(addr) == value & ALL_READ_WRITE[addr], hex(addr)


def test_reset_values():
    chip = Chip()
    for addr in ALL_READ_WRITE:
        chip.write_reg(addr, 0xFFFF_FFFF)
    chip.reset()
    values = {addr: chip.read_reg(addr) for addr in range(256)}
    assert {addr: value for addr, value in values.items() if value} == {
        Reg.ID: 0x5045_0000,
        Reg.STATUS: 0x0101,  # both engines halted
    }


def test_writes_to_read_only_and_missing_registers_do_nothing():
    chip = make("set x, 5")
    before = [chip.read_reg(addr) for addr in range(256)]
    missing = [0x07, 0x0D, 0x13, 0x1F, 0x2D, 0x4D, 0x60, 0xFF]
    read_only = [engine_reg(0, reg) for reg in (EngineReg.X, EngineReg.Y, EngineReg.FIFO_LEVELS)]
    for addr in [Reg.ID, Reg.STATUS, Reg.PPS_LAST_LO, Reg.PPS_LAST_HI, Reg.PPS_COUNT, *read_only, *missing]:
        chip.write_reg(addr, 0xFFFF_FFFF)
    assert [chip.read_reg(addr) for addr in range(256)] == before


def test_engine_config_survives_packing():
    rng = random.Random(2)
    for _ in range(300):
        def window(max_count):
            return rng.choice([None, (rng.randrange(16), rng.randint(1, max_count))])
        config = EngineConfig(
            period=rng.getrandbits(24), out_pins=window(16), set_pins=window(8), in_pins=window(16),
            jmp_pin=rng.randrange(16), od_mask=rng.getrandbits(8),
            out_shift_right=rng.random() < 0.5, in_shift_right=rng.random() < 0.5,
            autopull=rng.choice([None, 1, 8, 16]), autopush=rng.choice([None, 1, 8, 16]),
            late_halt=rng.random() < 0.5, scale=rng.randrange(8),
        )
        chip = Chip()
        chip.configure(1, config)
        engine = chip.engines[1]
        assert (engine.config, engine.p) == (EngineConfig(**{**vars(config), "period": 0}), config.period)


def test_match_config_survives_packing():
    rng = random.Random(3)
    for _ in range(300):
        config = MatchConfig(
            pattern=rng.getrandbits(32), mask=rng.getrandbits(32), engine=rng.randrange(2),
            rearm=rng.random() < 0.5, trig=rng.choice(list(Trig)), trig_width=rng.randint(1, 1 << 16),
            set_match=rng.random() < 0.5, log=rng.random() < 0.5, events=rng.randrange(16),
        )
        chip = Chip()
        chip.configure_matcher(config)
        assert chip.matcher.config == config


def test_values_above_maximum_act_as_maximum():
    chip = Chip()
    chip.write_reg(engine_reg(0, EngineReg.PINCFG), 0x3FFF_0000)
    chip.write_reg(engine_reg(0, EngineReg.SHIFTCFG), 0x001F_1F00)
    config = chip.engines[0].config
    assert (config.out_pins, config.set_pins, config.in_pins) == ((0, 16), (0, 8), (0, 16))
    assert (config.autopull, config.autopush) == (16, 16)


# =========================================================================
# CTRL, stepping and EXEC
# =========================================================================


def test_ctrl_changes_only_masked_bits():
    chip = make()
    ctrl(chip, set_=RUN | CAPTURE)
    ctrl(chip, set_=RUN << 1)
    assert chip.read_reg(Reg.CTRL) == RUN | RUN << 1 | CAPTURE
    ctrl(chip, clear=RUN)
    assert chip.read_reg(Reg.CTRL) == RUN << 1 | CAPTURE


def test_step_bit_clears_when_instruction_completes_or_host_abandons_it():
    chip = make("set x, 5\nwait 1, pin, 0")
    ctrl(chip, set_=STEP)
    assert chip.read_reg(Reg.CTRL) == STEP
    tick(chip)
    assert chip.read_reg(Reg.CTRL) == 0
    assert chip.read_reg(engine_reg(0, EngineReg.X)) == 5
    ctrl(chip, set_=STEP)
    tick(chip, 5)
    assert chip.read_reg(Reg.CTRL) == STEP
    ctrl(chip, clear=STEP)
    assert chip.read_reg(Reg.CTRL) == 0


def test_run_wins_over_step_in_same_write():
    chip = make("set x, 1\nset x, 2")
    ctrl(chip, set_=RUN | STEP)
    assert chip.read_reg(Reg.CTRL) == RUN
    tick(chip, 3)
    assert chip.engines[0].x == 2


def test_exec_leaves_pc_alone_unless_it_jumps():
    chip = make("set x, 1")
    engine = chip.engines[0]
    chip.exec(0, word("set y, 9"))
    tick(chip)
    assert (engine.y, engine.pc, engine.halted, engine.step_pending) == (9, 0, True, False)
    chip.exec(0, word("jmp 7"))
    tick(chip)
    assert engine.pc == 7


def test_exec_stalls_like_step():
    chip = make("set x, 1")
    chip.exec(0, word("wait 1, pin, 8"))
    tick(chip, 5)
    assert chip.read_reg(Reg.CTRL) == STEP
    tick(chip, INPUT_LATENCY + 1, ChipIn(1 << 8))
    assert chip.read_reg(Reg.CTRL) == 0
    assert (chip.engines[0].pc, chip.engines[0].x) == (0, 0)


def test_run_abandons_stalled_exec():
    chip = make("set x, 1")
    chip.exec(0, word("wait 1, pin, 8"))
    tick(chip)
    ctrl(chip, set_=RUN)
    tick(chip)
    assert chip.engines[0].x == 1


def test_exec_is_ignored_while_running():
    chip = make()
    ctrl(chip, set_=RUN)
    chip.exec(0, word("set x, 1"))
    tick(chip, 3)
    assert chip.engines[0].x == 0


def test_illegal_exec_sets_error():
    chip = make()
    chip.exec(0, 0xF000)
    tick(chip)
    assert chip.read_reg(engine_reg(0, EngineReg.ERR)) == 1
    assert chip.read_reg(Reg.CTRL) == 0


def test_pc_and_d_are_writable_only_while_halted():
    chip = make()
    pc, d = engine_reg(0, EngineReg.PC), engine_reg(0, EngineReg.D)
    chip.write_reg(pc, 3)
    chip.write_reg(d, 99)
    ctrl(chip, set_=RUN)
    chip.write_reg(pc, 4)
    chip.write_reg(d, 100)
    assert (chip.read_reg(pc), chip.read_reg(d)) == (3, 99)


def test_engine_halted_after_jump_restarts_without_bubble():
    chip = make("jmp 3\nset x, 1\nset x, 1\nset x, 7")
    ctrl(chip, set_=RUN)
    tick(chip)
    ctrl(chip, clear=RUN)
    tick(chip)
    ctrl(chip, set_=RUN)
    tick(chip)
    assert chip.engines[0].x == 7


# =========================================================================
# Status and errors
# =========================================================================


def test_status_and_clearing_late():
    chip = make("", "set y, 0\ntime now\nset.at x, 1\nwait.to 1, pin, 0")
    ctrl(chip, set_=RUN << 1)
    tick(chip, 6)
    assert chip.read_reg(Reg.STATUS) == 0b0110 << 8 | 1  # E1 LATE and TIMEOUT, E0 halted
    flags = engine_reg(1, EngineReg.FLAGS)
    chip.write_reg(flags, 0xFF)
    assert chip.read_reg(flags) == 1 << 5  # only LATE can be cleared


def test_fifo_commands_levels_and_errors():
    chip = make("pull\nmov isr, osr\npush")
    levels, err = engine_reg(0, EngineReg.FIFO_LEVELS), engine_reg(0, EngineReg.ERR)
    chip.push_tx(0, 1, 2, 3, 4)
    assert chip.read_reg(levels) == 4
    chip.push_tx(0, 5)
    ctrl(chip, set_=RUN)
    tick(chip, 3)
    assert chip.read_reg(levels) == 3 | 1 << 4
    assert chip.pop_rx(0, 2) == [1, 0]
    assert chip.read_reg(err) == 0b110
    chip.write_reg(err, 0b010)
    assert chip.read_reg(err) == 0b100
    assert chip.read_reg(Reg.STATUS) & 0b1000


def test_bad_pincfg_is_set_by_pincfg_writes_only():
    chip = Chip()
    err = engine_reg(0, EngineReg.ERR)
    chip.configure(0, EngineConfig(out_pins=(8, 1)))
    assert chip.read_reg(err) == 1 << 4
    chip.write_reg(err, 0xFF)
    chip.write_reg(engine_reg(0, EngineReg.SHIFTCFG), 0)
    assert chip.read_reg(err) == 0


# =========================================================================
# Interrupts
# =========================================================================


def test_latched_irqs_stay_until_cleared():
    chip = make("evt raise, 0, irq", "set y, 0\ntime now\nset.at x, 1")
    ctrl(chip, set_=RUN | RUN << 1)
    tick(chip, 5)
    assert chip.read_reg(Reg.IRQ_STATUS) == 1 << 10 | 1 << 16  # E0 EVT, E1 late
    assert not chip.outputs().irq
    chip.write_reg(Reg.IRQ_EN, 1 << 16)
    assert chip.outputs().irq
    chip.write_reg(Reg.IRQ_STATUS, 1 << 16)
    assert not chip.outputs().irq
    assert chip.read_reg(Reg.IRQ_STATUS) == 1 << 10


def test_error_irq_follows_err():
    chip = Chip()
    chip.pop_rx(1)
    assert chip.read_reg(Reg.IRQ_STATUS) == 1 << 17
    chip.write_reg(Reg.IRQ_STATUS, 1 << 17)
    assert chip.read_reg(Reg.IRQ_STATUS) == 1 << 17
    chip.write_reg(engine_reg(1, EngineReg.ERR), 0xFF)
    assert chip.read_reg(Reg.IRQ_STATUS) == 0


@pytest.mark.parametrize(("ready_level", "stamps", "ready"), [(0, 0, 0), (0, 1, 1), (28, 1, 0), (28, 2, 1)])
def test_stream_ready_irq(ready_level, stamps, ready):
    chip = make("time stamp\n" * stamps)  # a SYNC (8 bytes) and 10 bytes per stamp
    chip.write_reg(Reg.BUF_CFG, ready_level << 16)
    ctrl(chip, set_=RUN | CAPTURE)
    tick(chip, 40)
    assert chip.read_reg(Reg.IRQ_STATUS) == ready
    chip.read_stream(1024)
    assert chip.read_reg(Reg.IRQ_STATUS) == 0


def test_overflow_irq_fires_once_per_overflow():
    chip = make("l: time stamp\njmp l")
    ctrl(chip, set_=RUN | CAPTURE)
    tick(chip, 2000)
    assert chip.read_reg(Reg.IRQ_STATUS) & 2
    assert chip.read_reg(Reg.STATUS) >> 31
    chip.write_reg(Reg.IRQ_STATUS, 2)
    tick(chip, 100)  # still dropping, which isn't a new overflow
    assert not chip.read_reg(Reg.IRQ_STATUS) & 2


# =========================================================================
# PPS and the buffer
# =========================================================================


def test_pps_last_halves_come_from_same_edge():
    chip = Chip()
    chip.pps_last = 0x1234_5678_9ABC
    assert chip.read_reg(Reg.PPS_LAST_LO) == 0x5678_9ABC
    chip.pps_last = 0
    assert chip.read_reg(Reg.PPS_LAST_HI) == 0x1234


def pps_out_cycles(chip: Chip, cycles: int) -> list[int]:
    return [chip.read_time() - 1 for _ in range(cycles) if chip.tick().pps_out]


def test_pps_out_pulse_has_exact_time_and_width():
    chip = Chip()
    chip.counter = (5 << 32) - 10
    chip.write_reg(Reg.PPS_OUT_LO, 3)
    chip.write_reg(Reg.PPS_OUT_HI, 3 << 16 | 5)
    first = (5 << 32) + 3 + OUTPUT_LATENCY
    assert pps_out_cycles(chip, 40) == list(range(first, first + 4))


def test_writing_low_half_cancels_scheduled_pulse():
    chip = Chip()
    chip.write_reg(Reg.PPS_OUT_LO, 5)
    chip.write_reg(Reg.PPS_OUT_HI, 0)
    chip.write_reg(Reg.PPS_OUT_LO, 7)
    assert pps_out_cycles(chip, 20) == []


def test_capture_starts_afresh_after_replay_mode():
    chip = make("l: time stamp\njmp l")
    ctrl(chip, set_=RUN | CAPTURE)
    tick(chip, 50)
    chip.write_reg(Reg.BUF_CFG, 1)
    tick(chip, 50)
    assert chip.read_stream(4) == bytes([stream.EMPTY] * 4)
    chip.write_reg(Reg.BUF_CFG, 0)
    now = chip.read_time()
    tick(chip, 50)
    first = stream.Decoder().feed(chip.read_stream(chip.stream.level))[0]
    assert isinstance(first, stream.SyncRecord) and first.time >= now
