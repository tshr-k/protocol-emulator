import pytest

from model.isa import (
    AddiInstr,
    CrcFlag,
    CrcInstr,
    CrcSrc,
    Dest,
    IllegalInstruction,
    InInstr,
    JmpCond,
    JmpInstr,
    OutDest,
    OutInstr,
    PullInstr,
    SetInstr,
    Src,
    TimeFlag,
    TimeInstr,
    WaitInstr,
    WaitSrc,
    decode,
    encode,
)

ALL_WORDS = range(1 << 16)


def _decodes(word: int) -> bool:
    try:
        decode(word)
    except IllegalInstruction:
        return False
    return True


LEGAL_WORDS = [w for w in ALL_WORDS if _decodes(w)]


@pytest.mark.parametrize(
    ("instr", "word"),
    [
        # Reference encodings
        (SetInstr(Dest.PINS, 1), 0x4001),
        (OutInstr(OutDest.PINS, 1, at=True), 0x3801),
        (JmpInstr(JmpCond.X_DEC, 5), 0x0205),
        (PullInstr(), 0x6101),
        (TimeInstr(TimeFlag.NOW | TimeFlag.ADD), 0x700C),
        # Field edges
        (InInstr(Src.X, 16), 0x2200),  # count 16 encodes as 0
        (AddiInstr(Dest.Y, -1), 0x93FF),
        (WaitInstr(1, WaitSrc.PIN, 15, to=True), 0x1C0F),
        (CrcInstr(CrcFlag.READ | CrcFlag.RESET, CrcSrc.OSR, Dest.X), 0xA20B),
    ],
)
def test_encode_examples(instr, word):
    assert encode(instr) == word
    assert decode(word) == instr


def test_reserved_opcodes_are_illegal():
    for opcode in range(0xB, 0x10):
        with pytest.raises(IllegalInstruction):
            decode(opcode << 12)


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
    with pytest.raises(IllegalInstruction):
        decode(word)


def test_decode_encode_is_stable():
    # encode() zeroes ignored bits, so a second round trip must change nothing
    for word in LEGAL_WORDS:
        instr = decode(word)
        assert decode(encode(instr)) == instr
        assert encode(decode(encode(instr))) == encode(instr)


def test_word_out_of_range():
    with pytest.raises(ValueError):
        decode(0x10000)


@pytest.mark.parametrize(
    "make",
    [
        lambda: JmpInstr(JmpCond.ALWAYS, 256),
        lambda: SetInstr(Dest.X, 256),
        lambda: OutInstr(OutDest.PINS, 0),
        lambda: OutInstr(OutDest.PINS, 17),
        lambda: AddiInstr(Dest.X, 128),
        lambda: AddiInstr(Dest.OSR, 1),
        lambda: WaitInstr(2, WaitSrc.PIN, 0),
        lambda: WaitInstr(1, WaitSrc.EVENT, 4),
        lambda: CrcInstr(CrcFlag.READ),
        lambda: CrcInstr(CrcFlag.RESET, dest=Dest.X),
    ],
)
def test_constructors_reject_bad_operands(make):
    with pytest.raises(ValueError):
        make()
