"""Buffer replay: feeds words the host preloaded into the shared buffer to an engine's TX FIFO.

This is for bursts the SPI link can't keep up with. The buffer is the same SRAM the capture stream uses, so
the two are never active together; the chip's BUF_CFG mode picks one.
"""

from collections.abc import Sequence

from .consts import BUFFER_DEPTH, DATA_BITS, DATA_MASK, FIFO_DEPTH
from .engine import Engine


class Replay:
    def __init__(self) -> None:
        self._words = [0] * BUFFER_DEPTH  # SRAM, so a reset doesn't clear it
        self.reset()

    def reset(self) -> None:
        self.start(0)

    def load(self, addr: int, words: Sequence[int]) -> None:
        """LOAD_BUFFER."""
        if addr < 0 or addr + len(words) > BUFFER_DEPTH:
            raise ValueError(f"replay runs past address {BUFFER_DEPTH - 1}")
        self._words[addr : addr + len(words)] = [word & DATA_MASK for word in words]

    def start(self, length: int) -> None:
        """Play words 0 to `length` - 1. Restarts if already playing; a length of 0 stops."""
        self._next = 0
        self._length = length

    @property
    def level(self) -> int:
        """Bytes not yet sent to the engine."""
        return (self._length - self._next) * (DATA_BITS // 8)

    def feed(self, engine: Engine) -> None:
        """One cycle: move a word to the TX FIFO if there is one and it has space."""
        if self._next < self._length and len(engine.tx) < FIFO_DEPTH:
            engine.push_tx(self._words[self._next])
            self._next += 1
