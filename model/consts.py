"""Timing constants and architectural sizes.

Every timing number the model relies on lives here and nowhere else. Latencies are in cycles of
`clk`; a test that checks a timing guarantee should import the constant rather than repeat it.
"""

# =========================================================================
# Clock and counter
# =========================================================================

CLK_HZ = 48_000_000  # one cycle = 20.83 ns; 32 x USB low-speed's 1.5 MHz, so its edges land exactly

COUNTER_BITS = 48  # free-running cycle counter, +1 every cycle, never adjusted; wraps after ~68 days
COUNTER_MASK = (1 << COUNTER_BITS) - 1

# Deadlines (D) compare against only the low 32 bits of the counter. D counts as reached when
# (counter - D), read as a signed 32-bit value, is >= 0, so a deadline can sit up to 2^31 cycles
# (44.7 s) ahead and the compare still works across the 32-bit wrap.
DEADLINE_BITS = 32
DEADLINE_MASK = (1 << DEADLINE_BITS) - 1
DEADLINE_HORIZON = 1 << (DEADLINE_BITS - 1)


# =========================================================================
# Latencies
# =========================================================================

# Instruction issue. Program memory reads are synchronous, so the next address must be ready a
# cycle ahead. A new PC (a taken JMP, or any write to PC) is registered before it goes to memory
# rather than fed straight from the decoded instruction back to the memory address, which keeps
# that slow path out of the timing. The word fetched in the meantime is discarded, so changing PC
# costs one extra cycle. Stalls are the only other source of extra cycles.
ISSUE_CYCLES = 1
PC_CHANGE_CYCLES = 2

# A pin written by an instruction changes at the pad this many cycles after the instruction acts.
# A `.at` instruction acts on the cycle its deadline is reached, so the pad changes at D + 1.
OUTPUT_LATENCY = 1

# Every input pin (the PPS input included) passes through a 2-flop synchroniser, so the values
# engines and capture see are this many cycles old. Capture timestamps are raw; the host subtracts
# this. The optional glitch filter gives every input the majority of its last GLITCH_FILTER_SAMPLES
# samples. A change gets through once more than half of them have it, so the filter removes isolated
# pulses of up to GLITCH_FILTER_LATENCY cycles and delays everything else by that much.
INPUT_LATENCY = 2
GLITCH_FILTER_SAMPLES = 3  # must be odd, so that there is always a majority
GLITCH_FILTER_LATENCY = GLITCH_FILTER_SAMPLES // 2

# The matcher's TRIG output changes exactly this many cycles after the final matching word is
# pushed into the watched engine's RX path.
MATCH_TRIG_LATENCY = 2


# =========================================================================
# Engine
# =========================================================================

NUM_ENGINES = 2
NUM_PINS = 16    # engine-visible pins P0-P15
BIDIR_PINS = 0x00FF        # P0-P7 (uio[7:0]); the only pins that can be open-drain
INPUT_ONLY_PINS = 0x0F00   # P8-P11 (ui_in[7:4])
OUTPUT_ONLY_PINS = 0xF000  # P12-P15 (uo_out[7:4]); always outputs, so direction writes are ignored
NUM_EVENTS = 4   # event flags shared by both engines

PROG_DEPTH = 256  # program memory words per engine, addressed by an 8-bit PC
INSTR_BITS = 16

DATA_BITS = 16    # X, Y, OSR, ISR and FIFO words
DATA_MASK = (1 << DATA_BITS) - 1
P_BITS = 24       # period P, added to D after every `.at` instruction
P_MASK = (1 << P_BITS) - 1
CRC_BITS = 32

FIFO_DEPTH = 4    # entries in each engine's TX FIFO and in its RX FIFO

SCALE_MAX = 7     # `out dadd` shifts its value left by SCALE (host config, 0-7) to stretch replays


# =========================================================================
# Capture, stream and host link
# =========================================================================

CAPTURE_PINS = 8      # capture watches P0-P7
BUFFER_DEPTH = 512    # shared capture/replay buffer, in 16-bit words (1 KB)
CAPTURE_QUEUE_DEPTH = 4       # entries (one per cycle with events) waiting to be written to the buffer
OVERFLOW_RESUME_BYTES = 256   # after an overflow, capture resumes once this much of the buffer is free
SYNC_INTERVAL = 4096  # the stream carries an absolute-time SYNC record at least this many records apart

MATCH_WINDOW_BITS = 32  # the matcher compares the last 32 bits pushed, whatever the word size

SPI_MIN_DIVISOR = 8   # inputs are sampled by clk, so the host SPI clock must be at most clk / 8 (6 MHz)
