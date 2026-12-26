from pathlib import Path

import pytest

from model.asm import assemble
from model.chip import Chip
from model.consts import OUTPUT_LATENCY
from model.registers import Reg

REPLAY = Path(__file__).parents[2] / "programs" / "replay.asm"
REPLAY_MODE = 1


def buf_cfg(length: int, engine: int = 0) -> int:
    return REPLAY_MODE | engine << 1 | length << 4


def loaded(words: list[int]) -> Chip:
    chip = Chip()
    chip.write_reg(Reg.BUF_CFG, buf_cfg(0))
    chip.load_buffer(0, words)
    return chip


def level(chip: Chip) -> int:
    return chip.read_reg(Reg.STATUS) >> 16 & 0x7FF


@pytest.mark.parametrize("engine", [0, 1])
def test_buffer_replay_puts_every_edge_on_its_cycle(engine):
    deltas = [20] + [10, 8, 255, 9, 33] * 6
    words = [delta << 8 | (i * 37 & 0xFF) for i, delta in enumerate(deltas)]
    chip = loaded(words)
    prog = assemble(REPLAY.read_text())
    chip.configure(engine, prog.config)
    chip.load_prog(engine, prog.words)
    chip.exec(engine, assemble(".out_pins 0, 8\nmov pindirs, ~null").words[0])
    chip.tick()
    chip.write_reg(Reg.BUF_CFG, buf_cfg(len(words), engine))
    chip.write_reg(Reg.CTRL, 0x10001 << engine)

    time = chip.read_time()  # the program's `time start` runs on this cycle
    expected = {}
    for delta, word in zip(deltas, words):
        time += delta
        expected[time + OUTPUT_LATENCY] = word & 0xFF
    pins = 0
    for cycle in range(chip.read_time(), time + 10):
        pins = expected.get(cycle, pins)
        out = chip.tick()
        assert (cycle, out.pins & 0xFF) == (cycle, pins)
    assert not chip.engines[engine].late
    assert level(chip) == 0


def test_words_go_in_as_fifo_has_space():
    chip = loaded(list(range(6)))
    chip.write_reg(Reg.BUF_CFG, buf_cfg(6))
    levels = []
    for _ in range(6):
        levels.append(level(chip))
        chip.tick()
    assert levels == [12, 10, 8, 6, 4, 4]
    assert list(chip.engines[0].tx) == [0, 1, 2, 3]
    assert chip.engines[0].errors == 0


def test_every_buf_cfg_write_restarts_replay():
    chip = loaded([7, 8])
    for _ in range(2):
        chip.write_reg(Reg.BUF_CFG, buf_cfg(2))
        for _ in range(4):
            chip.tick()
    assert list(chip.engines[0].tx) == [7, 8, 7, 8]


def test_load_buffer_is_ignored_in_capture_mode():
    chip = loaded([7])
    chip.write_reg(Reg.BUF_CFG, 0)
    chip.load_buffer(0, [9])
    chip.write_reg(Reg.BUF_CFG, buf_cfg(1))
    chip.tick()
    assert list(chip.engines[0].tx) == [7]


def test_load_past_end_is_rejected():
    with pytest.raises(ValueError, match="past address 511"):
        loaded([0] * 513)


def test_length_above_buffer_size_acts_as_full_buffer():
    chip = loaded([])
    chip.write_reg(Reg.BUF_CFG, buf_cfg(1023))
    assert level(chip) == 1024
