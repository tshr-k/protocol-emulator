"""Assembler and disassembler for engine programs.

One statement per line; `;` starts a comment:

    [label:] mnemonic[.at | .to] [operands]
    [label:] .directive [operands]

Operands are separated by commas. Flag sets (TIME, CRC) are joined with `|`, and PUSH / PULL take
their option words separated by spaces. Numbers are decimal, 0x hex or 0b binary; anywhere a
number goes, a label or a `.define` name can go instead.

Directives set the engine config the program expects. The host writes it with the program:

    .define NAME value      a named constant
    .period N               P, added to D after every `.at` instruction
    .out_pins base, count   OUT window (count 1-16); MOV to PINS uses it too
    .set_pins base, count   SET window (count 1-8)
    .in_pins base, count    IN window (count 1-16); MOV from PINS uses it too
    .jmp_pin n              the pin `jmp pin` tests

A program that uses a pin window or `jmp pin` must give its directive; there is no default.
    .od_mask m              open-drain pins
    .out_shift left|right   OSR shift direction (left = MSB first)
    .in_shift left|right    ISR shift direction
    .autopull n             refill OSR after n bits (1-16); off if absent
    .autopush n             push ISR after n bits (1-16); off if absent
    .late flag|halt         what a late `.at` does
    .scale n                SCALE for `out dadd` (0-7)

The assembler builds `isa` instruction dataclasses and leaves the bit layout to `isa.encode()`.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import IntEnum, IntFlag

from . import isa
from .consts import DATA_MASK, NUM_PINS, P_MASK, PROG_DEPTH, SCALE_MAX

# =========================================================================
# Results
# =========================================================================


class AsmError(ValueError):
    """A source error, located by line number."""

    def __init__(self, msg: str, line_no: int, line: str) -> None:
        super().__init__(f"line {line_no}: {msg}\n    {line.strip()}")
        self.msg = msg
        self.line_no = line_no


@dataclass(frozen=True)
class EngineConfig:
    """Per-engine host config a program depends on, set by directives."""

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


@dataclass(frozen=True)
class Program:
    instrs: tuple[isa.Instr, ...]
    words: tuple[int, ...]
    labels: dict[str, int]
    config: EngineConfig
    source_lines: tuple[int, ...]  # source line number of each address


# =========================================================================
# Operand names
# =========================================================================


def _names[E: IntEnum](enum: type[E]) -> dict[str, E]:
    return {member.name.lower(): member for member in enum}


_JMP_CONDS = {
    "!x": isa.JmpCond.NOT_X, "x--": isa.JmpCond.X_DEC, "y--": isa.JmpCond.Y_DEC, "pin": isa.JmpCond.PIN,
    "!txe": isa.JmpCond.NOT_TXE, "timeout": isa.JmpCond.TIMEOUT, "match": isa.JmpCond.MATCH,
}
_JMP_COND_NAMES = {cond: name for name, cond in _JMP_CONDS.items()}
_WAIT_SRCS = _names(isa.WaitSrc)
_SRCS = _names(isa.Src)
_DESTS = _names(isa.Dest)
_OUT_DESTS = _names(isa.OutDest)
_EVT_OPS = _names(isa.EvtOp)
_TIME_BASE_FLAGS = {
    "stamp": isa.TimeFlag.STAMP, "setp": isa.TimeFlag.SETP, "now": isa.TimeFlag.NOW, "add": isa.TimeFlag.ADD,
}
_TIME_FLAGS = _TIME_BASE_FLAGS | {"start": isa.TIME_START, "adv": isa.TIME_ADV}
_CRC_FLAGS = {"read": isa.CrcFlag.READ, "reset": isa.CrcFlag.RESET, "high": isa.CrcFlag.HIGH}
_CRC_SRCS = {"osr": isa.CrcSrc.OSR, "isr": isa.CrcSrc.ISR, "off": isa.CrcSrc.OFF}
_MOV_OPS = (("::", isa.MovOp.REVERSE), ("~", isa.MovOp.INVERT))

_LABEL_RE = re.compile(r"\s*([A-Za-z_]\w*)\s*:(.*)")
_SYMBOL_RE = re.compile(r"[A-Za-z_]\w*")


def _lookup[E: IntEnum | IntFlag](table: Mapping[str, E], token: str, what: str) -> E:
    try:
        return table[token.lower()]
    except KeyError:
        raise ValueError(f"unknown {what} '{token}' (expected one of: {', '.join(table)})") from None


def _check_range(name: str, value: int, lo: int, hi: int) -> int:
    if not lo <= value <= hi:
        raise ValueError(f"{name} must be in {lo}..{hi}, got {value}")
    return value


def _expect(ops: Sequence[str], lo: int, hi: int | None = None) -> None:
    hi = lo if hi is None else hi
    if not lo <= len(ops) <= hi:
        want = str(lo) if lo == hi else f"{lo}-{hi}"
        raise ValueError(f"expected {want} operand(s), got {len(ops)}")


# =========================================================================
# Assembler
# =========================================================================


@dataclass
class _Stmt:
    line_no: int
    line: str
    keyword: str  # mnemonic or directive, lower case; directives keep their leading '.'
    suffix: str   # "at", "to" or ""
    rest: str     # operand text, comments stripped

    @property
    def is_directive(self) -> bool:
        return self.keyword.startswith(".")


class _Assembler:
    def __init__(self) -> None:
        self.labels: dict[str, int] = {}
        self.defines: dict[str, int] = {}
        self.config: dict[str, object] = {}

    # Pass 1 ------------------------------------------------------------

    def layout(self, src: str) -> list[_Stmt]:
        """Pass 1: split lines into statements, give labels their addresses, collect `.define`s."""
        stmts = []
        addr = 0
        for line_no, line in enumerate(src.splitlines(), start=1):
            try:
                text = line.split(";", 1)[0].replace("\t", " ")
                if m := _LABEL_RE.fullmatch(text):
                    label, text = m.groups()
                    self._new_symbol(label)
                    self.labels[label] = addr
                text = text.strip()
                if not text:
                    continue
                head, _, rest = text.partition(" ")
                head = head.lower()
                keyword, _, suffix = (head, "", "") if head.startswith(".") else head.partition(".")
                stmt = _Stmt(line_no, line, keyword, suffix, rest.strip())
                if stmt.keyword == ".define":
                    self._define(stmt.rest)
                    continue
                if not stmt.is_directive:
                    if addr == PROG_DEPTH:
                        raise ValueError(f"program is longer than {PROG_DEPTH} instructions")
                    addr += 1
                stmts.append(stmt)
            except ValueError as e:
                raise AsmError(str(e), line_no, line) from e
        return stmts

    def _new_symbol(self, name: str) -> None:
        if name in self.labels or name in self.defines:
            raise ValueError(f"'{name}' is already defined")

    def _define(self, rest: str) -> None:
        parts = rest.split()
        if len(parts) != 2 or not _SYMBOL_RE.fullmatch(parts[0]):
            raise ValueError("expected .define NAME value")
        self._new_symbol(parts[0])
        self.defines[parts[0]] = self._value(parts[1])

    # Pass 2 ------------------------------------------------------------

    def emit(self, stmts: list[_Stmt]) -> Program:
        """Pass 2: build instructions and engine config, with every symbol now known."""
        instrs: list[isa.Instr] = []
        instr_stmts: list[_Stmt] = []
        for stmt in stmts:
            try:
                if stmt.is_directive:
                    self._directive(stmt.keyword, self._split(stmt.rest))
                    continue
                instrs.append(self._instr(stmt))
                instr_stmts.append(stmt)
            except ValueError as e:
                raise AsmError(str(e), stmt.line_no, stmt.line) from e
        for instr, stmt in zip(instrs, instr_stmts):
            for key in _config_needed(instr):
                if key not in self.config:
                    raise AsmError(f"this needs .{key}, which the program doesn't give", stmt.line_no, stmt.line)
        return Program(
            instrs=tuple(instrs),
            words=tuple(isa.encode(i) for i in instrs),
            labels=dict(self.labels),
            config=EngineConfig(**self.config),  # type: ignore[arg-type]
            source_lines=tuple(s.line_no for s in instr_stmts),
        )

    @staticmethod
    def _split(rest: str) -> list[str]:
        return [op.strip() for op in rest.split(",")] if rest else []

    def _value(self, token: str) -> int:
        try:
            return int(token, 0)
        except ValueError:
            pass
        if token in self.labels:
            return self.labels[token]
        if token in self.defines:
            return self.defines[token]
        raise ValueError(f"unknown symbol '{token}'" if _SYMBOL_RE.fullmatch(token) else f"bad number '{token}'")

    def _instr(self, stmt: _Stmt) -> isa.Instr:
        try:
            parse, suffix = _MNEMONICS[stmt.keyword]
        except KeyError:
            raise ValueError(f"unknown instruction '{stmt.keyword}'") from None
        if stmt.suffix and stmt.suffix != suffix:
            allowed = f"only .{suffix}" if suffix else "no suffix"
            raise ValueError(f"'{stmt.keyword}' takes {allowed}, got .{stmt.suffix}")
        return parse(self, stmt.rest, bool(stmt.suffix))

    # Instructions ------------------------------------------------------

    def _jmp(self, rest: str, at: bool) -> isa.Instr:
        ops = self._split(rest)
        _expect(ops, 1, 2)
        cond = _lookup(_JMP_CONDS, ops[0], "jmp condition") if len(ops) == 2 else isa.JmpCond.ALWAYS
        return isa.JmpInstr(cond, self._value(ops[-1]), at=at)

    def _wait(self, rest: str, to: bool) -> isa.Instr:
        ops = self._split(rest)
        _expect(ops, 2, 3)
        src = _lookup(_WAIT_SRCS, ops[1], "wait source")
        if src is isa.WaitSrc.PPS and len(ops) == 2:
            index = 0
        else:
            _expect(ops, 3)
            index = self._value(ops[2])
        return isa.WaitInstr(self._value(ops[0]), src, index, to=to)

    def _in(self, rest: str, at: bool) -> isa.Instr:
        ops = self._split(rest)
        _expect(ops, 2)
        return isa.InInstr(_lookup(_SRCS, ops[0], "source"), self._value(ops[1]), at=at)

    def _out(self, rest: str, at: bool) -> isa.Instr:
        ops = self._split(rest)
        _expect(ops, 2)
        return isa.OutInstr(_lookup(_OUT_DESTS, ops[0], "out destination"), self._value(ops[1]), at=at)

    def _set(self, rest: str, at: bool) -> isa.Instr:
        ops = self._split(rest)
        _expect(ops, 2)
        return isa.SetInstr(_lookup(_DESTS, ops[0], "destination"), self._value(ops[1]), at=at)

    def _mov(self, rest: str, at: bool) -> isa.Instr:
        ops = self._split(rest)
        _expect(ops, 2)
        src, op = ops[1], isa.MovOp.NONE
        for prefix, mov_op in _MOV_OPS:
            if src.startswith(prefix):
                src, op = src[len(prefix):].strip(), mov_op
                break
        return isa.MovInstr(_lookup(_DESTS, ops[0], "destination"), _lookup(_SRCS, src, "source"), op, at=at)

    @staticmethod
    def _fifo_options(rest: str, cond_word: str) -> tuple[bool, bool]:
        """(skip, conditional) from the option words."""
        words = rest.replace(",", " ").lower().split()
        for word in words:
            if word not in (cond_word, "orskip"):
                raise ValueError(f"unknown option '{word}' (expected {cond_word} or orskip)")
        if len(set(words)) != len(words):
            raise ValueError("option given twice")
        return "orskip" in words, cond_word in words

    def _push(self, rest: str, at: bool) -> isa.Instr:
        skip, iffull = self._fifo_options(rest, "iffull")
        return isa.PushInstr(skip, iffull, at=at)

    def _pull(self, rest: str, at: bool) -> isa.Instr:
        skip, ifempty = self._fifo_options(rest, "ifempty")
        return isa.PullInstr(skip, ifempty, at=at)

    @staticmethod
    def _flag_words(token: str) -> list[str]:
        words = [w.strip().lower() for w in token.split("|")]
        if "" in words:
            raise ValueError(f"empty flag in '{token}'")
        return words

    def _time(self, rest: str, at: bool) -> isa.Instr:
        ops = self._split(rest)
        _expect(ops, 0, 1)
        flags = isa.TimeFlag(0)
        for word in self._flag_words(ops[0]) if ops else []:
            flags |= _lookup(_TIME_FLAGS, word, "time flag")
        return isa.TimeInstr(flags, at=at)

    def _waitd(self, rest: str, at: bool) -> isa.Instr:
        _expect(self._split(rest), 0)
        return isa.TimeInstr(at=True)

    def _evt(self, rest: str, at: bool) -> isa.Instr:
        ops = self._split(rest)
        _expect(ops, 2, 3)
        flags = isa.EvtFlag(_check_range("event mask", self._value(ops[1]), 0, 0xF))
        if len(ops) == 3:
            if ops[2].lower() != "irq":
                raise ValueError(f"expected irq, got '{ops[2]}'")
            flags |= isa.EvtFlag.IRQ
        return isa.EvtInstr(_lookup(_EVT_OPS, ops[0], "evt operation"), flags, at=at)

    def _addi(self, rest: str, at: bool) -> isa.Instr:
        ops = self._split(rest)
        _expect(ops, 2)
        return isa.AddiInstr(_lookup(_DESTS, ops[0], "destination"), self._value(ops[1]), at=at)

    def _crc(self, rest: str, at: bool) -> isa.Instr:
        ops = self._split(rest)
        _expect(ops, 0, 2)
        flags, src = isa.CrcFlag(0), isa.CrcSrc.KEEP
        for word in self._flag_words(ops[0]) if ops else []:
            if word in _CRC_SRCS:
                if src is not isa.CrcSrc.KEEP:
                    raise ValueError("only one CRC source (osr, isr or off) per instruction")
                src = _CRC_SRCS[word]
            else:
                flags |= _lookup(_CRC_FLAGS, word, "crc flag")
        dest = _lookup(_DESTS, ops[1], "destination") if len(ops) == 2 else None
        return isa.CrcInstr(flags, src, dest, at=at)

    # Directives --------------------------------------------------------

    def _directive(self, name: str, ops: list[str]) -> None:
        handler = _DIRECTIVES.get(name)
        if handler is None:
            raise ValueError(f"unknown directive '{name}'")
        key, value = handler(self, ops)
        if key in self.config:
            raise ValueError(f"{name} given twice")
        self.config[key] = value

    def _one(self, ops: list[str], name: str, lo: int, hi: int) -> int:
        _expect(ops, 1)
        return _check_range(name, self._value(ops[0]), lo, hi)

    def _window(self, ops: list[str], max_count: int) -> tuple[int, int]:
        _expect(ops, 2)
        base = _check_range("base pin", self._value(ops[0]), 0, NUM_PINS - 1)
        count = _check_range("pin count", self._value(ops[1]), 1, max_count)
        if base + count > NUM_PINS:
            raise ValueError(f"window P{base}+{count} runs past P{NUM_PINS - 1}")
        return base, count

    @staticmethod
    def _choice(ops: list[str], first: str, second: str) -> bool:
        """True for `second`."""
        _expect(ops, 1)
        word = ops[0].lower()
        if word not in (first, second):
            raise ValueError(f"expected {first} or {second}, got '{ops[0]}'")
        return word == second


_PIN_DESTS = (isa.Dest.PINS, isa.Dest.PINDIRS)


def _config_needed(instr: isa.Instr) -> list[str]:
    """The config keys (named as their directives) an instruction depends on."""
    match instr:
        case isa.OutInstr() if instr.dest in (isa.OutDest.PINS, isa.OutDest.PINDIRS):
            return ["out_pins"]
        case isa.SetInstr() if instr.dest in _PIN_DESTS:
            return ["set_pins"]
        case isa.InInstr() if instr.src is isa.Src.PINS:
            return ["in_pins"]
        case isa.MovInstr():
            pins_out = ["out_pins"] if instr.dest in _PIN_DESTS else []
            return pins_out + (["in_pins"] if instr.src is isa.Src.PINS else [])
        case isa.JmpInstr() if instr.cond is isa.JmpCond.PIN:
            return ["jmp_pin"]
    return []


_Parser = Callable[[_Assembler, str, bool], isa.Instr]

# mnemonic -> (parser, allowed suffix)
_MNEMONICS: dict[str, tuple[_Parser, str]] = {
    "jmp": (_Assembler._jmp, "at"),
    "wait": (_Assembler._wait, "to"),
    "in": (_Assembler._in, "at"),
    "out": (_Assembler._out, "at"),
    "set": (_Assembler._set, "at"),
    "mov": (_Assembler._mov, "at"),
    "push": (_Assembler._push, "at"),
    "pull": (_Assembler._pull, "at"),
    "time": (_Assembler._time, "at"),
    "waitd": (_Assembler._waitd, ""),
    "evt": (_Assembler._evt, "at"),
    "addi": (_Assembler._addi, "at"),
    "crc": (_Assembler._crc, "at"),
}

_DIRECTIVES: dict[str, Callable[[_Assembler, list[str]], tuple[str, object]]] = {
    ".period": lambda a, ops: ("period", a._one(ops, "period", 0, P_MASK)),
    ".out_pins": lambda a, ops: ("out_pins", a._window(ops, 16)),
    ".set_pins": lambda a, ops: ("set_pins", a._window(ops, 8)),
    ".in_pins": lambda a, ops: ("in_pins", a._window(ops, 16)),
    ".jmp_pin": lambda a, ops: ("jmp_pin", a._one(ops, "jmp pin", 0, NUM_PINS - 1)),
    ".od_mask": lambda a, ops: ("od_mask", a._one(ops, "open-drain mask", 0, DATA_MASK)),
    ".out_shift": lambda a, ops: ("out_shift_right", a._choice(ops, "left", "right")),
    ".in_shift": lambda a, ops: ("in_shift_right", a._choice(ops, "left", "right")),
    ".autopull": lambda a, ops: ("autopull", a._one(ops, "autopull threshold", 1, 16)),
    ".autopush": lambda a, ops: ("autopush", a._one(ops, "autopush threshold", 1, 16)),
    ".late": lambda a, ops: ("late_halt", a._choice(ops, "flag", "halt")),
    ".scale": lambda a, ops: ("scale", a._one(ops, "scale", 0, SCALE_MAX)),
}


def assemble(src: str) -> Program:
    """Assemble source text. Raises AsmError on the first error."""
    asm = _Assembler()
    return asm.emit(asm.layout(src))


# =========================================================================
# Disassembler
# =========================================================================


def _flag_names(flags: int, table: Mapping[str, int]) -> list[str]:
    return [name for name, bit in table.items() if flags & bit]


def format_instr(instr: isa.Instr, labels: Mapping[int, str] | None = None) -> str:
    """One instruction in assembler syntax. Jump targets in `labels` are written by name."""
    suffix = ".at" if getattr(instr, "at", False) else ""
    match instr:
        case isa.JmpInstr():
            target = (labels or {}).get(instr.addr, str(instr.addr))
            cond = _JMP_COND_NAMES.get(instr.cond)
            mnemonic, ops = "jmp", f"{cond}, {target}" if cond else target
        case isa.WaitInstr():
            suffix = ".to" if instr.to else ""
            index = "" if instr.src is isa.WaitSrc.PPS else f", {instr.index}"
            mnemonic, ops = "wait", f"{instr.polarity}, {instr.src.name.lower()}{index}"
        case isa.InInstr():
            mnemonic, ops = "in", f"{instr.src.name.lower()}, {instr.count}"
        case isa.OutInstr():
            mnemonic, ops = "out", f"{instr.dest.name.lower()}, {instr.count}"
        case isa.SetInstr():
            mnemonic, ops = "set", f"{instr.dest.name.lower()}, {instr.value}"
        case isa.MovInstr():
            prefix = {isa.MovOp.NONE: "", isa.MovOp.INVERT: "~", isa.MovOp.REVERSE: "::"}[instr.op]
            mnemonic, ops = "mov", f"{instr.dest.name.lower()}, {prefix}{instr.src.name.lower()}"
        case isa.PushInstr():
            mnemonic = "push"
            ops = " ".join(w for w, on in (("iffull", instr.iffull), ("orskip", instr.skip)) if on)
        case isa.PullInstr():
            mnemonic = "pull"
            ops = " ".join(w for w, on in (("ifempty", instr.ifempty), ("orskip", instr.skip)) if on)
        case isa.TimeInstr():
            if instr.at and not instr.flags:
                return "waitd"
            names = {isa.TIME_START: ["start"], isa.TIME_ADV: ["adv"]}.get(instr.flags)
            mnemonic, ops = "time", "|".join(names or _flag_names(instr.flags, _TIME_BASE_FLAGS))
        case isa.EvtInstr():
            irq = ", irq" if isa.EvtFlag.IRQ in instr.flags else ""
            mnemonic, ops = "evt", f"{instr.op.name.lower()}, {instr.flags & 0xF:#x}{irq}"
        case isa.AddiInstr():
            mnemonic, ops = "addi", f"{instr.dest.name.lower()}, {instr.value}"
        case isa.CrcInstr():
            words = _flag_names(instr.flags, _CRC_FLAGS)
            if instr.src is not isa.CrcSrc.KEEP:
                words.append(instr.src.name.lower())
            dest = f", {instr.dest.name.lower()}" if instr.dest is not None else ""
            mnemonic, ops = "crc", "|".join(words) + dest
    return f"{mnemonic + suffix:<6} {ops}".rstrip()


def disassemble(words: Sequence[int], labels: Mapping[str, int] | None = None) -> str:
    """Disassemble program words. Raises isa.IllegalInstruction on a reserved word.

    Without `labels`, every in-program jump target gets a label `L<addr>`. The output assembles
    back to the same words (bits the hardware ignores come back as 0).
    """
    instrs = [isa.decode(w) for w in words]
    if labels is None:
        targets = {i.addr for i in instrs if isinstance(i, isa.JmpInstr) and i.addr < len(instrs)}
        by_addr = {addr: f"L{addr}" for addr in sorted(targets)}
    else:
        by_addr = {addr: name for name, addr in labels.items() if addr < len(instrs)}
    lines = []
    for addr, instr in enumerate(instrs):
        label = f"{by_addr[addr]}:" if addr in by_addr else ""
        lines.append(f"{label:<8}{format_instr(instr, by_addr)}")
    return "\n".join(lines) + "\n"
