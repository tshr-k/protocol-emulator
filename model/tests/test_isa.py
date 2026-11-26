import pytest

from model import isa

ALL_WORDS = range(1 << 16)


def _decodes(word: int) -> bool:
    try:
        isa.decode(word)
    except isa.IllegalInstruction:
        return False
    return True


LEGAL_WORDS = [w for w in ALL_WORDS if _decodes(w)]


@pytest.mark.parametrize(
    ("instr", "word"),
    [
        # Reference encodings
        (isa.SetInstr(isa.Dest.PINS, 1), 0x4001),
        (isa.OutInstr(isa.OutDest.PINS, 1, at=True), 0x3801),
        (isa.JmpInstr(isa.JmpCond.X_DEC, 5), 0x0205),
        (isa.PullInstr(), 0x6100),
        (isa.TimeInstr(isa.TimeFlag.NOW | isa.TimeFlag.ADD), 0x700C),
        # Field edges
        (isa.InInstr(isa.Src.X, 16), 0x2200),  # count 16 encodes as 0
        (isa.AddiInstr(isa.Dest.Y, -1), 0x93FF),
        (isa.WaitInstr(1, isa.WaitSrc.PIN, 15, to=True), 0x1C0F),
        (isa.CrcInstr(isa.CrcFlag.READ | isa.CrcFlag.RESET, isa.CrcSrc.OSR, isa.Dest.X), 0xA20B),
    ],
)
def test_encode_examples(instr, word):
    assert isa.encode(instr) == word
    assert isa.decode(word) == instr


def test_reserved_opcodes_are_illegal():
    for opcode in range(0xB, 0x10):
        with pytest.raises(isa.IllegalInstruction):
            isa.decode(opcode << 12)


@pytest.mark.parametrize(
    "word",
    [
        0x2600,  # IN source 6
        0x5006,  # MOV source 6
        0x5018,  # MOV operation 3
        0x6200,  # PUSH/PULL op 2
        0x8200,  # EVT op 2
        0x9000,  # ADDI to PINS
        0x9500,  # ADDI to DADD
        0xA502,  # CRC READ to DADD
        0x1300,  # WAIT source 3
        0x1104,  # WAIT event 4
    ],
)
def test_reserved_fields_are_illegal(word):
    with pytest.raises(isa.IllegalInstruction):
        isa.decode(word)


def test_decode_encode_is_stable():
    # isa.encode() zeroes ignored bits, so a second round trip must change nothing
    for word in LEGAL_WORDS:
        instr = isa.decode(word)
        assert isa.decode(isa.encode(instr)) == instr
        assert isa.encode(isa.decode(isa.encode(instr))) == isa.encode(instr)


def test_word_out_of_range():
    with pytest.raises(ValueError):
        isa.decode(0x10000)


@pytest.mark.parametrize(
    "make",
    [
        lambda: isa.JmpInstr(isa.JmpCond.ALWAYS, 256),
        lambda: isa.SetInstr(isa.Dest.X, 256),
        lambda: isa.OutInstr(isa.OutDest.PINS, 0),
        lambda: isa.OutInstr(isa.OutDest.PINS, 17),
        lambda: isa.AddiInstr(isa.Dest.X, 128),
        lambda: isa.AddiInstr(isa.Dest.OSR, 1),
        lambda: isa.WaitInstr(2, isa.WaitSrc.PIN, 0),
        lambda: isa.WaitInstr(1, isa.WaitSrc.EVENT, 4),
        lambda: isa.CrcInstr(isa.CrcFlag.READ),
        lambda: isa.CrcInstr(isa.CrcFlag.RESET, dest=isa.Dest.X),
    ],
)
def test_constructors_reject_bad_operands(make):
    with pytest.raises(ValueError):
        make()
