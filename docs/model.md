# Python golden model

## Structure

Each file is one part of the spec, with the cycle-stepped core small and everything else built around it. Each module has its own `tests/test_<module>.py`, run with `pytest` from the repo root:

```
programs/      .asm sources shared by the model tests, the RTL tests and the host
model/
  consts.py    timing-contract constants (input latency 2, output 1, taken JMP, ...)
  isa.py       opcodes, instruction dataclasses, encode()/decode()
  asm.py       assembler and disassembler: labels, .at/.to, config directives (P, pin windows, shift and autopull/autopush settings)
  engine.py    one engine's architectural state + tick()
  chip.py      counter, 2 engines, pin resolution, edge and PPS capture, matcher, PPS_OUT, host commands
  registers.py the register map: field layouts, reads and writes, IRQs
  replay.py    feeds the shared buffer to an engine's TX FIFO
  matcher.py   match-and-act: the 32-bit window, re-arming and TRIG
  capture.py   the capture stream's queue, encoder timing and buffer
  stream.py    stream record encode/decode (shared with host tools)
  trace.py     pin-event traces, diffing, VCD export
  peers/       reference devices: UART, SPI flash, I2C EEPROM
  tests/       pytest, one test_<module>.py per module, plus end-to-end program tests
```

## Principles

- **One source of truth per fact.** The ISA encoding lives only in `isa.py`, and the assembler, disassembler and RTL decode tests all use it. Timing numbers live only in `consts.py`.
- **Cycle-stepped, with architectural state only.** `Chip.tick(pins_in) -> pins_out` advances one clock. Model registers, flags and FIFOs, not pipeline internals.
- **Same interface as the RTL harness.** If cocotb can drive either the model or the RTL through `tick()`, then the differential test is just "run both, diff the traces".
- **Fast-forward over stalls.** When every engine is waiting on `.at` or a WAIT, jump straight to the next deadline or input change. Python is slow at cycle stepping, and protocols spend most of their time waiting.
- **Transaction-level host API on `Chip`:** `write_reg`, `load_prog`, `push_tx`, `read_stream`. Tests read like host code, and the real RP2040 driver can mirror it.
- **Deterministic.** No wall-clock time, and every random choice comes from a seed, so any failure can be replayed exactly.
