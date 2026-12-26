import random

import pytest

from model.matcher import MatchConfig, Matcher, Trig


def make(**config) -> Matcher:
    m = Matcher()
    m.configure(MatchConfig(**config))
    m.enable()
    return m


def push(m: Matcher, words: list[int], bits: int = 8) -> list[int]:
    """Push one word per cycle and return the indices of those that matched."""
    hits = []
    for i, word in enumerate(words):
        assert not m.check()
        m.push(word, bits)
        if m.check():
            hits.append(i)
    return hits


# =========================================================================
# Window
# =========================================================================


@pytest.mark.parametrize(
    ("bits", "words", "pattern", "mask", "hits"),
    [
        (8, [0x06, 0x9F, 0x04, 0x20, 0x9F, 0x13], 0x9F00, 0xFFF0, [2]),
        (16, [0x1234, 0xDEAD, 0xBEEF, 1], 0xDEADBEEF, 0xFFFFFFFF, [2]),
        (9, [0x1FF, 0x140, 0x020, 0x0FE], 0x28020, 0x3FFFF, [2]),
        (1, [1, 0, 1, 1, 0, 1, 1], 0b1011, 0b1111, [3, 6]),  # matches can overlap
        (8, [1, 2, 3], 0, 0, [0, 1, 2]),  # an empty mask matches every push
    ],
)
def test_pattern_in_window(bits, words, pattern, mask, hits):
    assert push(make(pattern=pattern, mask=mask, rearm=True), words, bits) == hits


def test_random_words_match_as_one_bit_string():
    rng = random.Random(1)
    total = 0
    for _ in range(300):
        width = rng.randint(1, 12)
        mask = (1 << width) - 1
        pattern = rng.getrandbits(width)
        m = make(pattern=pattern, mask=mask, rearm=True)
        history = "0" * 32
        for _ in range(40):
            bits = rng.randint(1, 16)
            word = rng.getrandbits(bits)
            history += f"{word:0{bits}b}"
            m.push(word, bits)
            fired = m.check()
            assert fired == history.endswith(f"{pattern:0{width}b}")
            total += fired
    assert total > 100


def test_empty_push_cannot_fire():
    m = make(rearm=True)
    m.push(0, 0)
    assert not m.check()


def test_enabling_clears_window():
    m = make(pattern=0x1234, mask=0xFFFF, rearm=True)
    assert push(m, [0x12]) == []
    m.enable()  # already on, so this changes nothing
    assert push(m, [0x34]) == [0]
    push(m, [0x12])
    m.disable()
    assert push(m, [0x34]) == []
    m.enable()
    assert push(m, [0x34]) == []


def test_disabling_cancels_unchecked_word():
    m = make()
    m.push(1, 8)
    m.disable()
    assert not m.check()
    m.enable()
    assert not m.check()


# =========================================================================
# Re-arming and TRIG
# =========================================================================


def test_one_shot_ignores_word_pushed_while_it_fires():
    m = make()
    m.push(1, 8)
    assert m.check()
    assert not m.enabled
    m.push(1, 8)
    assert not m.check()


def trig_levels(m: Matcher, pushes: set[int], cycles: int) -> list[int]:
    levels = []
    for cycle in range(cycles):
        levels.append(int(m.trig))
        m.check()
        if cycle in pushes:
            m.push(1, 8)
    return levels


@pytest.mark.parametrize(
    ("trig", "width", "pushes", "high"),
    [
        (Trig.OFF, 3, {0}, []),
        (Trig.PULSE, 1, {0, 4}, [2, 6]),
        (Trig.PULSE, 3, {0}, [2, 3, 4]),
        (Trig.PULSE, 3, {0, 2}, [2, 3, 4, 5, 6]),  # the second match restarts the pulse
        (Trig.PULSE, 3, {0, 3}, [2, 3, 4, 5, 6, 7]),  # back to back, with no gap
        (Trig.TOGGLE, 1, {0, 3, 4}, [2, 3, 4, 6, 7, 8, 9]),
    ],
)
def test_trig(trig, width, pushes, high):
    levels = trig_levels(make(rearm=True, trig=trig, trig_width=width), pushes, 10)
    assert [cycle for cycle, level in enumerate(levels) if level] == high


def test_one_shot_pulse_keeps_full_width():
    levels = trig_levels(make(trig=Trig.PULSE, trig_width=4), {0, 1, 2}, 10)
    assert levels == [0, 0, 1, 1, 1, 1, 0, 0, 0, 0]


def test_turning_trig_off_drives_it_low():
    m = make(trig=Trig.TOGGLE)
    push(m, [1])
    assert m.trig
    m.configure(MatchConfig())
    assert not m.trig


@pytest.mark.parametrize(
    ("field", "bad", "good"),
    [
        ("pattern", [-1, 1 << 32], [0, (1 << 32) - 1]),
        ("mask", [-1, 1 << 32], [0, (1 << 32) - 1]),
        ("engine", [-1, 2], [0, 1]),
        ("trig_width", [0, (1 << 16) + 1], [1, 1 << 16]),
        ("events", [-1, 16], [0, 15]),
    ],
)
def test_config_rejects_only_what_registers_cannot_hold(field, bad, good):
    for value in bad:
        with pytest.raises(ValueError, match=field):
            MatchConfig(**{field: value})
    for value in good:
        MatchConfig(**{field: value})
