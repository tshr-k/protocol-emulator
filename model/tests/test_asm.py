from pathlib import Path

import pytest

from model.asm import AsmError, EngineConfig, assemble, disassemble, format_instr
from model.isa import (
    AddiInstr,
    CrcFlag,
    CrcInstr,
    CrcSrc,
    Dest,
    EvtFlag,
    EvtInstr,
    EvtOp,
    IllegalInstruction,
    InInstr,
    JmpCond,
    JmpInstr,
    MovInstr,
    MovOp,
    OutDest,
    OutInstr,
    PullInstr,
    PushInstr,
    SetInstr,
    Src,
    TimeFlag,
    TimeInstr,
    WaitInstr,
    WaitSrc,
    decode,
    encode,
)

PROGRAMS = Path(__file__).parents[2] / "programs"

# Every pin window and the JMP pin, for snippets that use them
ALL_PINS = ".out_pins 0, 16\n.set_pins 0, 8\n.in_pins 0, 16\n.jmp_pin 0\n"


def one(line: str):
    (instr,) = assemble(ALL_PINS + line).instrs
    return instr


# =========================================================================
# Instructions
# =========================================================================


@pytest.mark.parametrize(
    ("line", "word"),
    [
        # Reference encodings
        ("set pins, 1", 0x4001),
        ("out.at pins, 1", 0x3801),
        ("jmp x--, 5", 0x0205),
        ("pull", 0x6101),
        ("time start", 0x700C),
    ],
)
def test_reference_encodings(line, word):
    assert assemble(ALL_PINS + line).words == (word,)


@pytest.mark.parametrize(
    ("line", "instr"),
    [
        ("jmp 7", JmpInstr(JmpCond.ALWAYS, 7)),
        ("jmp.at !x, 0x10", JmpInstr(JmpCond.NOT_X, 16, at=True)),
        ("jmp y--, 0", JmpInstr(JmpCond.Y_DEC, 0)),
        ("jmp pin, 1", JmpInstr(JmpCond.PIN, 1)),
        ("jmp !txe, 2", JmpInstr(JmpCond.NOT_TXE, 2)),
        ("jmp timeout, 3", JmpInstr(JmpCond.TIMEOUT, 3)),
        ("jmp match, 4", JmpInstr(JmpCond.MATCH, 4)),
        ("wait 1, pin, 12", WaitInstr(1, WaitSrc.PIN, 12)),
        ("wait.to 0, event, 3", WaitInstr(0, WaitSrc.EVENT, 3, to=True)),
        ("wait 1, pps", WaitInstr(1, WaitSrc.PPS, 0)),
        ("in pins, 16", InInstr(Src.PINS, 16)),
        ("in.at flags, 4", InInstr(Src.FLAGS, 4, at=True)),
        ("out null, 3", OutInstr(OutDest.NULL, 3)),
        ("out dadd, 8", OutInstr(OutDest.DADD, 8)),
        ("set pindirs, 0b11", SetInstr(Dest.PINDIRS, 3)),
        ("set.at dadd, 255", SetInstr(Dest.DADD, 255, at=True)),
        ("mov osr, x", MovInstr(Dest.OSR, Src.X)),
        ("mov x, ~osr", MovInstr(Dest.X, Src.OSR, MovOp.INVERT)),
        ("mov isr, :: y", MovInstr(Dest.ISR, Src.Y, MovOp.REVERSE)),
        ("mov.at pc, isr", MovInstr(Dest.PC, Src.ISR, at=True)),
        ("push", PushInstr()),
        ("push iffull nowait", PushInstr(block=False, iffull=True)),
        ("pull nowait", PullInstr(block=False)),
        ("pull.at ifempty", PullInstr(ifempty=True, at=True)),
        ("time", TimeInstr()),
        ("time.at", TimeInstr(at=True)),
        ("waitd", TimeInstr(at=True)),
        ("time adv", TimeInstr(TimeFlag.ADD)),
        ("time.at stamp", TimeInstr(TimeFlag.STAMP, at=True)),
        ("time setp|start", TimeInstr(TimeFlag.SETP | TimeFlag.NOW | TimeFlag.ADD)),
        ("evt raise, 0b0101", EvtInstr(EvtOp.RAISE, EvtFlag.EVENT0 | EvtFlag.EVENT2)),
        ("evt.at clear, 0, irq", EvtInstr(EvtOp.CLEAR, EvtFlag.IRQ, at=True)),
        ("addi x, -128", AddiInstr(Dest.X, -128)),
        ("addi y, 127", AddiInstr(Dest.Y, 127)),
        ("crc", CrcInstr()),
        ("crc reset|osr", CrcInstr(CrcFlag.RESET, CrcSrc.OSR)),
        ("crc off", CrcInstr(src=CrcSrc.OFF)),
        ("crc read|reset, x", CrcInstr(CrcFlag.READ | CrcFlag.RESET, dest=Dest.X)),
        ("crc.at read|high|isr, isr", CrcInstr(CrcFlag.READ | CrcFlag.HIGH, CrcSrc.ISR, Dest.ISR, at=True)),
        ("SET  X ,  5", SetInstr(Dest.X, 5)),  # case and spacing don't matter
        ("\tout\tpins, 1", OutInstr(OutDest.PINS, 1)),
    ],
)
def test_instructions(line, instr):
    assert one(line) == instr


# =========================================================================
# Labels, symbols and comments
# =========================================================================


def test_labels_and_forward_references():
    prog = assemble(
        """
        ; leading comment
        start:  jmp end      ; forward
        loop:
                set pc, loop ; a label as an immediate
        end:    jmp start
        """
    )
    assert prog.labels == {"start": 0, "loop": 1, "end": 2}
    assert prog.instrs == (JmpInstr(JmpCond.ALWAYS, 2), SetInstr(Dest.PC, 1), JmpInstr(JmpCond.ALWAYS, 0))
    assert prog.source_lines == (3, 5, 6)


def test_define():
    prog = assemble(
        """
        .define BITS 8
        .define LAST BITS
        set x, LAST
        """
    )
    assert prog.instrs == (SetInstr(Dest.X, 8),)


# =========================================================================
# Directives
# =========================================================================


def test_default_config():
    assert assemble("push").config == EngineConfig()


def test_directives():
    prog = assemble(
        """
        .define TX 4
        .period    417
        .out_pins  TX, 2
        .set_pins  8, 8
        .in_pins   0, 16
        .jmp_pin   15
        .od_mask   0x00F0
        .out_shift left
        .in_shift  right
        .autopull  16
        .autopush  8
        .late      halt
        .scale     7
        push
        """
    )
    assert prog.config == EngineConfig(
        period=417, out_pins=(4, 2), set_pins=(8, 8), in_pins=(0, 16), jmp_pin=15, od_mask=0xF0,
        out_shift_right=False, in_shift_right=True, autopull=16, autopush=8, late_halt=True, scale=7,
    )


# =========================================================================
# Errors
# =========================================================================


@pytest.mark.parametrize(
    ("src", "line_no", "message"),
    [
        ("frob x", 1, "unknown instruction"),
        ("push\nwait.at 1, pin, 0", 2, "only .to"),
        ("set.to x, 1", 1, "only .at"),
        ("waitd.at", 1, "no suffix"),
        ("jmp nowhere", 1, "unknown symbol 'nowhere'"),
        ("jmp 0x1g", 1, "bad number"),
        ("jmp a, b, c", 1, "expected 1-2 operand"),
        ("jmp always, 0", 1, "unknown jmp condition"),
        ("a: push\na: push", 2, "already defined"),
        (".define a 1\na: push", 2, "already defined"),
        ("set x, 256", 1, "value must be in 0..255"),
        ("addi pins, 1", 1, "X or Y"),
        ("addi x, 200", 1, "value must be in -128..127"),
        ("out osr, 1", 1, "unknown out destination"),
        ("out pins, 0", 1, "count must be in 1..16"),
        ("in pins, 17", 1, "count must be in 1..16"),
        ("mov x, ~~y", 1, "unknown source"),
        ("wait 1, event, 4", 1, "event index"),
        ("wait 1, pin", 1, "expected 3 operand"),
        ("push block", 1, "unknown option"),
        ("pull nowait nowait", 1, "twice"),
        ("time now|soon", 1, "unknown time flag"),
        ("time now|", 1, "empty flag"),
        ("evt raise, 16", 1, "event mask"),
        ("evt raise, 1, irk", 1, "expected irq"),
        ("crc read", 1, "READ needs a destination"),
        ("crc reset, x", 1, "only used with READ"),
        ("crc reset|osr|isr", 1, "only one CRC source"),
        ("crc read, dadd", 1, "X, Y, OSR or ISR"),
        (".bogus 1", 1, "unknown directive"),
        (".period 1\n.period 2", 2, "given twice"),
        (".period 0x1000000", 1, "period must be"),
        (".set_pins 0, 9", 1, "pin count"),
        (".out_pins 15, 2", 1, "runs past"),
        (".late never", 1, "expected flag or halt"),
        (".define 1x 2", 1, "expected .define NAME value"),
        ("push\n" * 257, 257, "longer than 256"),
        ("push\nout pins, 1", 2, "needs .out_pins"),
        ("mov pindirs, x", 1, "needs .out_pins"),
        ("set pins, 1", 1, "needs .set_pins"),
        ("in pins, 1", 1, "needs .in_pins"),
        ("mov x, pins", 1, "needs .in_pins"),
        ("jmp pin, 0", 1, "needs .jmp_pin"),
    ],
)
def test_errors(src, line_no, message):
    with pytest.raises(AsmError) as info:
        assemble(src)
    assert info.value.line_no == line_no
    assert message in info.value.msg


def test_full_program_fits():
    assert len(assemble("push\n" * 256).words) == 256


# =========================================================================
# Example programs and disassembly
# =========================================================================


@pytest.mark.parametrize("path", sorted(PROGRAMS.glob("*.asm")), ids=lambda p: p.stem)
def test_programs_round_trip(path):
    prog = assemble(path.read_text())
    again = assemble(ALL_PINS + disassemble(prog.words, prog.labels))
    assert again.words == prog.words
    assert assemble(ALL_PINS + disassemble(prog.words)).words == prog.words


def test_uart_tx():
    prog = assemble((PROGRAMS / "uart_tx.asm").read_text())
    assert len(prog.words) == 13
    assert prog.config.period == 417
    assert prog.instrs[prog.labels["bit"]] == OutInstr(OutDest.PINS, 1, at=True)


def test_disassemble_labels():
    text = disassemble(assemble(".out_pins 0, 8\nloop: pull\n out pins, 8\n jmp !txe, loop\n jmp 9").words)
    assert text.splitlines() == [
        "L0:     pull",
        "        out    pins, 8",
        "        jmp    !txe, L0",
        "        jmp    9",  # outside the program, so no label
    ]


def test_disassemble_illegal_word():
    with pytest.raises(IllegalInstruction):
        disassemble([0xB000])


def test_every_legal_word_round_trips():
    lines, expected = [], []
    for word in range(1 << 16):
        try:
            instr = decode(word)
        except IllegalInstruction:
            continue
        lines.append(format_instr(instr))
        expected.append(encode(instr))
    for i in range(0, len(lines), 256):
        assert assemble(ALL_PINS + "\n".join(lines[i:i + 256])).words == tuple(expected[i:i + 256])
