"""The host's register map (WRITE_REG and READ_REG): where each field lives and what accessing it does.

Two rules cover odd values, so that no register write is illegal: a count or threshold above its maximum acts
as the maximum, and reserved bits are ignored and read 0. Registers read back what was written.
"""

from __future__ import annotations

from dataclasses import replace
from enum import IntEnum
from typing import TYPE_CHECKING

from .consts import BIDIR_PINS, BUFFER_DEPTH, DATA_BITS, DEADLINE_MASK, NUM_ENGINES, P_MASK
from .engine import CRC_MASK, FLAG_LATE, PC_MASK, Engine, EngineConfig, EngineOut
from .matcher import MatchConfig, Trig
from .stream import LateRecord

if TYPE_CHECKING:
    from .chip import Chip

ID_VALUE = 0x5045_0000  # chip ID, then the spec version: major 0, minor 0


class Reg(IntEnum):
    ID = 0x00
    CTRL = 0x01
    STATUS = 0x02
    IRQ_EN = 0x03
    IRQ_STATUS = 0x04
    CAP_CFG = 0x05
    BUF_CFG = 0x06
    PPS_LAST_LO = 0x08
    PPS_LAST_HI = 0x09
    PPS_COUNT = 0x0A
    PPS_OUT_LO = 0x0B
    PPS_OUT_HI = 0x0C
    MATCH_PATTERN = 0x10
    MATCH_MASK = 0x11
    MATCH_CFG = 0x12


class EngineReg(IntEnum):
    """Offsets from an engine's base address, `engine_reg(engine, ...)`."""

    PINCFG = 0x0
    SHIFTCFG = 0x1
    OD_MASK = 0x2
    P = 0x3
    D = 0x4
    CRC_POLY = 0x5
    CRC_INIT = 0x6
    PC = 0x7
    X = 0x8
    Y = 0x9
    FLAGS = 0xA
    FIFO_LEVELS = 0xB
    ERR = 0xC


_ENGINE_BASE = 0x20
_ENGINE_STRIDE = 0x20

# CTRL: the E0 bit; E1's is one higher
CTRL_RUN = 1 << 0
CTRL_STEP = 1 << 4
CTRL_CAPTURE = 1 << 8
CTRL_MATCHER = 1 << 9

STATUS_OVERFLOW = 1 << 31  # STATUS holds each engine's bits at 8 * engine

# IRQ_EN and IRQ_STATUS. The engine bits are E0's; E1's are 8 higher
IRQ_STREAM = 1 << 0  # follows its condition
IRQ_OVERFLOW = 1 << 1
IRQ_LATE = 1 << 8
IRQ_ERROR = 1 << 9   # follows its condition
IRQ_EVT = 1 << 10

# The bits that exist in each register that reads back exactly what was written
_IRQ_MASK = 0x0007_0703
_BUF_CFG_MASK = 0x07FF_3FF3
_PINCFG_MASK = 0x3FFF_FFFF
_SHIFTCFG_MASK = 0x001F_1F77
_MATCH_CFG_MASK = 0xFFFF_0FFC


def engine_reg(engine: int, reg: EngineReg) -> int:
    return _ENGINE_BASE + _ENGINE_STRIDE * engine + reg


def _bits(value: int, hi: int, lo: int) -> int:
    return value >> lo & ((1 << (hi - lo + 1)) - 1)


# =========================================================================
# Config fields
# =========================================================================


def pack_engine_config(config: EngineConfig) -> dict[EngineReg, int]:
    """The register values that give an engine this config."""
    out_base, out_count = config.out_pins or (0, 0)
    set_base, set_count = config.set_pins or (0, 0)
    in_base, in_count = config.in_pins or (0, 0)
    return {
        EngineReg.PINCFG: out_base | set_base << 4 | in_base << 8 | (config.jmp_pin or 0) << 12
        | out_count << 16 | in_count << 21 | set_count << 26,
        EngineReg.SHIFTCFG: (not config.out_shift_right) << 0 | (not config.in_shift_right) << 1
        | config.late_halt << 2 | config.scale << 4
        | (config.autopull or 0) << 8 | (config.autopush or 0) << 16,
        EngineReg.OD_MASK: config.od_mask,
        EngineReg.P: config.period,
    }


def _apply_pincfg(config: EngineConfig, value: int) -> EngineConfig:
    def window(base: int, count: int, max_count: int) -> tuple[int, int] | None:
        return (base, min(count, max_count)) if count else None

    return replace(
        config,
        out_pins=window(_bits(value, 3, 0), _bits(value, 20, 16), 16),
        set_pins=window(_bits(value, 7, 4), _bits(value, 29, 26), 8),
        in_pins=window(_bits(value, 11, 8), _bits(value, 25, 21), 16),
        jmp_pin=_bits(value, 15, 12),
    )


def _apply_shiftcfg(config: EngineConfig, value: int) -> EngineConfig:
    return replace(
        config,
        out_shift_right=not value & 1,
        in_shift_right=not value & 2,
        late_halt=bool(value & 4),
        scale=_bits(value, 6, 4),
        autopull=min(_bits(value, 12, 8), DATA_BITS) or None,
        autopush=min(_bits(value, 20, 16), DATA_BITS) or None,
    )


def pack_match_config(config: MatchConfig) -> dict[Reg, int]:
    """The register values that give the matcher this config."""
    return {
        Reg.MATCH_PATTERN: config.pattern,
        Reg.MATCH_MASK: config.mask,
        Reg.MATCH_CFG: config.engine << 2 | config.rearm << 3 | config.trig << 4 | config.set_match << 6
        | config.log << 7 | config.events << 8 | (config.trig_width - 1) << 16,
    }


def _apply_match_cfg(config: MatchConfig, value: int) -> MatchConfig:
    trig = _bits(value, 5, 4)
    return replace(
        config,
        engine=_bits(value, 2, 2),
        rearm=bool(value & 1 << 3),
        trig=Trig(trig) if trig < 3 else Trig.OFF,  # 3 is reserved
        set_match=bool(value & 1 << 6),
        log=bool(value & 1 << 7),
        events=_bits(value, 11, 8),
        trig_width=_bits(value, 31, 16) + 1,
    )


# =========================================================================
# Register file
# =========================================================================


class Registers:
    """Maps addresses to the chip's state, and holds what is not stored anywhere else: the raw config and the IRQs."""

    def __init__(self, chip: Chip) -> None:
        self._chip = chip
        self.reset()

    def reset(self) -> None:
        """Configuration resets to 0."""
        self.irq_en = 0
        self._irq_latched = 0  # the IRQ_STATUS bits that stay set until the host clears them
        self._buf_cfg = 0
        self._match_cfg = 0
        self._pps_last_hi = 0
        self._pincfg = [0] * NUM_ENGINES
        self._shiftcfg = [0] * NUM_ENGINES
        for engine in self._chip.engines:
            engine.configure(_apply_shiftcfg(_apply_pincfg(EngineConfig(), 0), 0))
            engine.crc_poly = engine.crc_init = 0

    # Interrupts --------------------------------------------------------

    def latch_irqs(self, outs: list[EngineOut], overflowed: bool) -> None:
        """Record this cycle's IRQ sources."""
        if overflowed:
            self._irq_latched |= IRQ_OVERFLOW
        for i, out in enumerate(outs):
            if any(isinstance(record, LateRecord) for record in out.records):
                self._irq_latched |= IRQ_LATE << 8 * i
            if out.irq:
                self._irq_latched |= IRQ_EVT << 8 * i

    @property
    def irq_status(self) -> int:
        status = self._irq_latched
        level = self._chip.stream.level
        if level and level >= _bits(self._buf_cfg, 26, 16):
            status |= IRQ_STREAM
        for i, engine in enumerate(self._chip.engines):
            if engine.errors:
                status |= IRQ_ERROR << 8 * i
        return status

    @property
    def irq(self) -> bool:
        """The IRQ pin."""
        return bool(self.irq_status & self.irq_en)

    # Access ------------------------------------------------------------

    def read(self, addr: int) -> int:
        """READ_REG. An address with no register reads 0."""
        if addr >= _ENGINE_BASE:
            index, offset = divmod(addr - _ENGINE_BASE, _ENGINE_STRIDE)
            return self._read_engine(index, offset) if index < NUM_ENGINES else 0
        chip = self._chip
        match addr:
            case Reg.ID:
                return ID_VALUE
            case Reg.CTRL:
                value = CTRL_CAPTURE * chip.capture_enabled | CTRL_MATCHER * chip.matcher.enabled
                for i, engine in enumerate(chip.engines):
                    value |= (CTRL_RUN * (not engine.halted) | CTRL_STEP * engine.step_pending) << i
                return value
            case Reg.STATUS:
                level = chip.replay.level if chip.replay_mode else chip.stream.level
                value = STATUS_OVERFLOW * chip.stream.dropping | level << 16
                for i, e in enumerate(chip.engines):
                    value |= (e.halted | e.late << 1 | e.timeout << 2 | bool(e.errors) << 3) << 8 * i
                return value
            case Reg.IRQ_EN:
                return self.irq_en
            case Reg.IRQ_STATUS:
                return self.irq_status
            case Reg.CAP_CFG:
                return chip.capture_mask | chip.glitch_filter << 8
            case Reg.BUF_CFG:
                return self._buf_cfg
            case Reg.PPS_LAST_LO:
                self._pps_last_hi = chip.pps_last >> 32
                return chip.pps_last & 0xFFFF_FFFF
            case Reg.PPS_LAST_HI:
                return self._pps_last_hi
            case Reg.PPS_COUNT:
                return chip.pps_count
            case Reg.PPS_OUT_LO:
                return chip.pps_out_at & 0xFFFF_FFFF
            case Reg.PPS_OUT_HI:
                return chip.pps_out_at >> 32 | (chip.pps_out_width - 1) << 16
            case Reg.MATCH_PATTERN:
                return chip.matcher.config.pattern
            case Reg.MATCH_MASK:
                return chip.matcher.config.mask
            case Reg.MATCH_CFG:
                return self._match_cfg
        return 0

    def write(self, addr: int, value: int) -> None:
        """WRITE_REG. Writes to read-only registers, and to addresses with no register, do nothing."""
        if not 0 <= value < 1 << 32:
            raise ValueError(f"register values are 32 bits, got {value:#x}")
        if addr >= _ENGINE_BASE:
            index, offset = divmod(addr - _ENGINE_BASE, _ENGINE_STRIDE)
            if index < NUM_ENGINES:
                self._write_engine(index, offset, value)
            return
        chip = self._chip
        match addr:
            case Reg.CTRL:
                self._write_ctrl(value & 0xFFFF, value >> 16)
            case Reg.IRQ_EN:
                self.irq_en = value & _IRQ_MASK
            case Reg.IRQ_STATUS:
                self._irq_latched &= ~value
            case Reg.CAP_CFG:
                chip.capture_mask = value & 0xFF
                chip.glitch_filter = bool(value & 1 << 8)
            case Reg.BUF_CFG:
                self._buf_cfg = value & _BUF_CFG_MASK
                length = min(_bits(value, 13, 4), BUFFER_DEPTH)
                chip.set_buffer_mode(bool(value & 1), _bits(value, 1, 1), length)
            case Reg.PPS_OUT_LO:
                chip.pps_out_at = chip.pps_out_at & ~0xFFFF_FFFF | value
                chip.disarm_pps_out()  # so that it can't fire on half of a new time
            case Reg.PPS_OUT_HI:
                chip.arm_pps_out(_bits(value, 15, 0) << 32 | chip.pps_out_at & 0xFFFF_FFFF,
                                 _bits(value, 31, 16) + 1)
            case Reg.MATCH_PATTERN:
                chip.matcher.configure(replace(chip.matcher.config, pattern=value))
            case Reg.MATCH_MASK:
                chip.matcher.configure(replace(chip.matcher.config, mask=value))
            case Reg.MATCH_CFG:
                self._match_cfg = value & _MATCH_CFG_MASK
                chip.matcher.configure(_apply_match_cfg(chip.matcher.config, value))

    def _write_ctrl(self, value: int, mask: int) -> None:
        """Only the bits whose mask bit is 1 are written."""
        chip = self._chip
        for i, engine in enumerate(chip.engines):
            if mask & CTRL_STEP << i:
                if value & CTRL_STEP << i:
                    engine.step()
                else:
                    engine.abandon_step()
            if mask & CTRL_RUN << i:  # after STEP, so that RUN wins if both are written 1
                if value & CTRL_RUN << i:
                    engine.run()
                else:
                    engine.halted = True
        if mask & CTRL_CAPTURE:
            chip.set_capture(bool(value & CTRL_CAPTURE), chip.capture_mask)
        if mask & CTRL_MATCHER:
            if value & CTRL_MATCHER:
                chip.matcher.enable()
            else:
                chip.matcher.disable()

    def _read_engine(self, index: int, offset: int) -> int:
        engine: Engine = self._chip.engines[index]
        match offset:
            case EngineReg.PINCFG:
                return self._pincfg[index]
            case EngineReg.SHIFTCFG:
                return self._shiftcfg[index]
            case EngineReg.OD_MASK:
                return engine.config.od_mask
            case EngineReg.P:
                return engine.p
            case EngineReg.D:
                return engine.d
            case EngineReg.CRC_POLY:
                return engine.crc_poly
            case EngineReg.CRC_INIT:
                return engine.crc_init
            case EngineReg.PC:
                return engine.pc
            case EngineReg.X:
                return engine.x
            case EngineReg.Y:
                return engine.y
            case EngineReg.FLAGS:
                return engine.flags(self._chip.events)
            case EngineReg.FIFO_LEVELS:
                return len(engine.tx) | len(engine.rx) << 4
            case EngineReg.ERR:
                return engine.errors
        return 0

    def _write_engine(self, index: int, offset: int, value: int) -> None:
        engine: Engine = self._chip.engines[index]
        match offset:
            case EngineReg.PINCFG:
                self._pincfg[index] = value & _PINCFG_MASK
                engine.config = _apply_pincfg(engine.config, value)
                engine.check_windows()
            case EngineReg.SHIFTCFG:
                self._shiftcfg[index] = value & _SHIFTCFG_MASK
                engine.config = _apply_shiftcfg(engine.config, value)
            case EngineReg.OD_MASK:
                engine.config = replace(engine.config, od_mask=value & BIDIR_PINS)
            case EngineReg.P:
                engine.p = value & P_MASK
            case EngineReg.D:
                if engine.halted:
                    engine.d = value & DEADLINE_MASK
            case EngineReg.CRC_POLY:
                engine.crc_poly = value & CRC_MASK
            case EngineReg.CRC_INIT:
                engine.crc_init = value & CRC_MASK
            case EngineReg.PC:
                if engine.halted:
                    engine.pc = value & PC_MASK
            case EngineReg.FLAGS:
                if value & FLAG_LATE:
                    engine.late = False
            case EngineReg.ERR:
                engine.clear_errors(value)
