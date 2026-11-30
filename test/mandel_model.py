# SPDX-License-Identifier: Apache-2.0
"""Bit-exact Python model of the Mandelbrot design, written from src/*.v.

Everything here mirrors the RTL arithmetic (widths, wrap-around, rounding),
so the tests can compare every pixel and register value exactly:

  core          mandelbrot_core.v: Q4.24 escape iteration, 30 cycles/iteration,
                                   early exit at the first escaping value;
                                   Mandelbrot (z0 = 0, c = pixel) or Julia
                                   (z0 = pixel, c = J)
  frame scan    tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI.v:   pixel (col, row) coordinates, Q4.28 mod 16
  registers     tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI.v:   SPI write clamps, gamepad press rules
  timing        tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI.v:   cycle of every pixel start and frame end
"""

MASK32 = 0xFFFFFFFF
Q28 = 1 << 28  # Q4.28 one.

# Core number format (mandelbrot_core.v, parameter W): signed Q4.24.
CORE_W = 28                 # Coordinate width.
CORE_F = CORE_W - 4         # Fraction bits.
CORE_V = CORE_W + 2         # Rescaled result + c, before the escape test.
CORE_SHIFT = 28 - CORE_F    # Q4.28 -> core format: drop the low 4 bits.
CORE_TWO = 1 << (CORE_F + 1)  # 2.0, the escape bound.
CORE_MAX = (1 << (CORE_W - 1)) - 1  # Largest / smallest core coordinate.
CORE_MIN = -(1 << (CORE_W - 1))
# Core cycles per iteration: two radix-4 Booth products of W/2 steps plus a
# load cycle each. The new y is known after the first half.
ITER_CYCLES = 2 * (CORE_W // 2 + 1)
Y_CYCLES = ITER_CYCLES // 2

# Reset values (tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI.v reset block).
STEP_RESET = 0x00147000  # 327 * 2^12, 0.0049896
WIDTH_RESET = 800
HEIGHT_RESET = 480
MAX_ITER_RESET = 15  # N = 16 iterations.
STEP_MIN = 1
STEP_MAX = 1 << 30

# Register addresses (SPI register map).
REG_CX, REG_CY, REG_STEP, REG_ITER, REG_WIDTH, REG_HEIGHT, REG_CTRL, \
    REG_STREAM, REG_JX, REG_JY = range(10)
CTRL_START = 1  # ctrl write value that starts a frame (0 stops it).
CTRL_JULIA = 2  # ctrl write bit 1: Julia mode (read back as status bit 2).
J_MASK = MASK32 & ~0xF  # jx/jy keep only bits 31:4 (Q4.24).

# Gamepad report bit of each button: 12 bits, first shifted = bit 11.
PAD_BITS = {"b": 11, "y": 10, "select": 9, "start": 8, "up": 7, "down": 6,
            "left": 5, "right": 4, "a": 3, "x": 2, "l": 1, "r": 0}
PAD_ORDER = ["b", "y", "select", "start", "up", "down", "left", "right",
             "a", "x", "l", "r"]


def sx(v, bits):
    """Two's-complement value of the low `bits` bits of v."""
    v &= (1 << bits) - 1
    return v - (1 << bits) if v >> (bits - 1) else v


def s32(v):
    return sx(v, 32)


def u32(v):
    return v & MASK32


def q4_28(f):
    """Nearest signed Q4.28 value of a float (as a signed int)."""
    return s32(round(f * Q28))


def pad_report(*buttons):
    """12-bit gamepad report with the named buttons pressed."""
    bits = 0
    for b in buttons:
        bits |= 1 << PAD_BITS[b]
    return bits


# --------------------------------------------------------------------------
# Core
# --------------------------------------------------------------------------

def core_cycles(max_iter):
    """Busy cycles of the longest core run (a point that does not escape):
    ITER_CYCLES (30) per iteration, N = max_iter + 1."""
    return ITER_CYCLES * (max_iter + 1)


def pixel_period(max_iter):
    """Longest time between two pixel starts in a row: the longest run + 1
    idle (done) cycle."""
    return core_cycles(max_iter) + 1


def z_out(v):
    """Escape test on a core value: outside the box +/-2.0."""
    return v > CORE_TWO or v < -CORE_TWO


def run_cycles(count, escaped, y_out):
    """Busy cycles of a run that ended in iteration `count`: early exit in
    the cycle the escaping value is known (y: Y_CYCLES into the iteration,
    x: at its end), otherwise after the full N = count iterations.
    count 0 stands for a z0 outside the box (a one-cycle run)."""
    if count == 0:
        return 1
    if escaped and y_out:
        return ITER_CYCLES * (count - 1) + Y_CYCLES
    return ITER_CYCLES * count


def core_run(cx, cy, max_iter, zx0=0, zy0=0):
    """(iteration_count, escaped, busy cycles) of the core for Q4.24
    (28-bit) inputs: c = (cx, cy), z0 = (zx0, zy0).

    A z0 outside the box ends the run after one busy cycle, escaped with
    iteration_count 1.

    Per iteration (both products of the old x, y; exact 28 x 28 Booth
    products, floor >> 24 into 30 bits, + c in 30 bits, escape when the
    30-bit result is outside +/-2.0 (2^25), kept as 28 bits):
        new y = (wrap28(2x) * y) >> 24 + cy      (known first)
        new x = (wrap28(x + y) * wrap28(x - y)) >> 24 + cx
    The run ends at the first escaping value.
    """
    W, F, V, TWO = CORE_W, CORE_F, CORE_V, CORE_TWO
    n = max_iter + 1
    if z_out(zx0) or z_out(zy0):
        return 1, True, run_cycles(0, True, False)
    x, y = zx0, zy0
    for k in range(1, n + 1):
        ny = sx(sx((sx(2 * x, W) * y) >> F, V) + cy, V)
        if ny > TWO or ny < -TWO:
            return k, True, run_cycles(k, True, True)
        nx = sx(sx((sx(x + y, W) * sx(x - y, W)) >> F, V) + cx, V)
        if nx > TWO or nx < -TWO:
            return k, True, run_cycles(k, True, False)
        x, y = sx(nx, W), sx(ny, W)
    return n, False, run_cycles(n, False, False)


def core_point(cx, cy, max_iter, zx0=0, zy0=0):
    """(iteration_count, escaped) of the core for Q4.24 inputs."""
    return core_run(cx, cy, max_iter, zx0, zy0)[:2]


def pixel_run(px, py, max_iter, julia=None):
    """core_run of a pixel at Q4.24 (px, py). julia: None for the
    Mandelbrot set, else the Q4.28 Julia constant (jx, jy)."""
    if julia is None:
        return core_run(px, py, max_iter)
    jx, jy = julia
    return core_run(core_input(jx), core_input(jy), max_iter, px, py)


def core_input(v_q4_28):
    """Core coordinate (Q4.24) of a signed Q4.28 value: px_q4_28[31:4]."""
    return s32(v_q4_28) >> CORE_SHIFT


def pixel_value(cx, cy, max_iter, julia=None):
    """Stream value of a pixel: escape iteration, 0 if it does not escape."""
    count, escaped, _ = pixel_run(cx, cy, max_iter, julia)
    return count if escaped else 0


# --------------------------------------------------------------------------
# Frame scan
# --------------------------------------------------------------------------

def frame_points(cx, cy, step, width, height):
    """Q4.24 (px, py) of every pixel in stream order (row by row).

    Pixel (col, row) is (cx + (col - width/2) * step, cy + (row - height/2)
    * step) modulo 2^32 (Q4.28 mod 16), truncated to Q4.24 (>> 4).
    """
    x0 = cx - (width // 2) * step
    y0 = cy - (height // 2) * step
    pts = []
    for r in range(height):
        py = core_input(y0 + r * step)
        for c in range(width):
            pts.append((core_input(x0 + c * step), py))
    return pts


def render(cx, cy, step, max_iter, width, height, julia=None):
    """Expected stream of a frame (list of pixel values, stream order).
    julia: None (Mandelbrot) or the Q4.28 Julia constant (jx, jy)."""
    return [pixel_value(px, py, max_iter, julia)
            for px, py in frame_points(cx, cy, step, width, height)]


def render_np(cx, cy, step, max_iter, width, height, with_cycles=False,
              julia=None):
    """Same as render(), vectorised with numpy; returns a (height, width)
    uint16 array, and with with_cycles also a (height, width) int64 array of
    each pixel's core busy cycles (run_cycles). Used for the full-size
    frames. int64 is enough: before a point escapes, |x|, |y| <= 2.0 and
    the products are < 2^55."""
    import numpy as np

    def wrap(a, bits):
        half = 1 << (bits - 1)
        return ((a + half) & ((1 << bits) - 1)) - half

    cols = np.arange(width, dtype=np.int64)
    rows = np.arange(height, dtype=np.int64)
    W, F, V, TWO = CORE_W, CORE_F, CORE_V, CORE_TWO
    px = wrap(cx - (width // 2) * step + cols * step, 32) >> CORE_SHIFT
    py = wrap(cy - (height // 2) * step + rows * step, 32) >> CORE_SHIFT
    ccx = np.broadcast_to(px[None, :], (height, width)).ravel().copy()
    ccy = np.broadcast_to(py[:, None], (height, width)).ravel().copy()

    out = np.zeros(ccx.size, dtype=np.uint16)
    cyc = np.full(ccx.size, core_cycles(max_iter), dtype=np.int64)
    idx = np.arange(ccx.size)
    if julia is None:
        x = np.zeros_like(ccx)
        y = np.zeros_like(ccx)
    else:
        # z0 = pixel, c = J; a z0 outside the box: one cycle, count 1.
        x, y = ccx, ccy
        ccx = np.full_like(x, core_input(julia[0]))
        ccy = np.full_like(y, core_input(julia[1]))
        esc = (np.abs(x) > TWO) | (np.abs(y) > TWO)
        out[esc] = 1
        cyc[esc] = 1
        keep = ~esc
        idx, x, y, ccx, ccy = idx[keep], x[keep], y[keep], ccx[keep], \
            ccy[keep]
    for k in range(1, max_iter + 2):
        if idx.size == 0:
            break
        ny = wrap(wrap((wrap(2 * x, W) * y) >> F, V) + ccy, V)
        nx = wrap(wrap((wrap(x + y, W) * wrap(x - y, W)) >> F, V) + ccx, V)
        y_out = np.abs(ny) > TWO
        esc = y_out | (np.abs(nx) > TWO)
        if esc.any():
            out[idx[esc]] = k
            cyc[idx[esc]] = np.where(y_out[esc],
                                     ITER_CYCLES * (k - 1) + Y_CYCLES,
                                     ITER_CYCLES * k)
            keep = ~esc
            idx, x, y = idx[keep], wrap(nx[keep], W), wrap(ny[keep], W)
            ccx, ccy = ccx[keep], ccy[keep]
        else:
            x, y = wrap(nx, W), wrap(ny, W)
        if idx.size == 0:
            break
    if with_cycles:
        return out.reshape(height, width), cyc.reshape(height, width)
    return out.reshape(height, width)


# --------------------------------------------------------------------------
# Frame timing (stream FIFO never full)
# --------------------------------------------------------------------------
# Edge 0 is the rising clock edge that samples frame_start. ROW_SETUP moves
# py down height/2 steps (+1 cycle), then px left width/2 steps (+1 cycle),
# so RENDER starts after edge h/2 + w/2 + 2 and the first core start is
# sampled one edge later. Each pixel takes its core run (busy cycles, see
# run_cycles: early exit makes it depend on the point) + 1 idle (done)
# cycle, in which the next pixel of the row starts; the start of a row adds
# a ROW_SETUP of w/2 + 1 cycles. The status busy bit falls one edge after
# the last pixel's final core cycle (its done cycle).
#
# busy is the per-pixel busy cycles in stream order (a flat sequence, e.g.
# frame_busy() or render_np(..., with_cycles=True)[1].ravel()); None means
# every pixel runs all N iterations (the longest frame).

def first_start_edge(width, height):
    return height // 2 + width // 2 + 3


def frame_busy(cx, cy, step, max_iter, width, height, julia=None):
    """Busy cycles of every pixel of a frame, stream order (small frames)."""
    return [pixel_run(px, py, max_iter, julia)[2]
            for px, py in frame_points(cx, cy, step, width, height)]


def pixel_start_edges(width, height, max_iter, busy=None):
    """Start edge of every pixel (stream order) when the FIFO never fills."""
    if busy is None:
        busy = [core_cycles(max_iter)] * (width * height)
    edges = []
    e = first_start_edge(width, height)
    for i, b in enumerate(busy):
        if i and i % width == 0:
            e += width // 2 + 1  # ROW_SETUP before each row after the first.
        edges.append(e)
        e += b + 1
    return edges


def frame_cycles(width, height, max_iter, busy=None):
    """Edges from the frame_start edge to the edge after which busy is 0,
    when the FIFO never fills. busy=None: the longest frame (no pixel
    escapes)."""
    if busy is None:
        return (first_start_edge(width, height)
                + width * height * pixel_period(max_iter)
                + (height - 1) * (width // 2 + 1))
    import numpy as np
    return (first_start_edge(width, height)
            + int(np.sum(np.asarray(busy, dtype=np.int64))) + width * height
            + (height - 1) * (width // 2 + 1))


# --------------------------------------------------------------------------
# Register rules
# --------------------------------------------------------------------------

def spi_step_value(v):
    """Step stored by an SPI write: clamped to 1 .. 2^30."""
    v = u32(v)
    if v >> 31 or v == 0:
        return STEP_MIN
    if v > STEP_MAX:
        return STEP_MAX
    return v


def pan_steps(size):
    """Steps (pixels) of one D-pad pan along an axis of `size` pixels:
    size >> 3 (an eighth of the frame), at least 1."""
    return max(1, size >> 3)


def press_cycles(pressed, width, height):
    """When a report with the newly pressed buttons `pressed` acts, in
    cycles counted from its press cycle (0, the cycle in which A/Y act):
    returns (ny, cx_first, last). cy steps in cycles 0 .. ny - 1, cx (if it
    pans) in cx_first .. last, and X/B, Select and Start act in cycle last.
    The next press can act in cycle last + 1 at the earliest; a press in a
    report that arrives earlier waits until then."""
    up, down = "up" in pressed, "down" in pressed
    left, right = "left" in pressed, "right" in pressed
    ny = pan_steps(height) if up != down else 0
    nx = pan_steps(width) if left != right else 0
    tail = bool(pressed & {"left", "right", "x", "b", "select", "start"})
    cx_first = max(ny, 1)
    last = cx_first + nx - 1 if nx else (cx_first if tail else max(ny - 1, 0))
    return ny, cx_first, last


def spi_size_value(v):
    """Width/height stored by an SPI write: bits 10:0, 0 stores 1."""
    return (v & 0x7FF) or 1


def spi_iter_value(v):
    return v & 0x3FF


class Regs:
    """View registers and the gamepad press rules of tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI.v."""

    def __init__(self):
        self.cx = 0
        self.cy = 0
        self.step = STEP_RESET
        self.max_iter = MAX_ITER_RESET
        self.width = WIDTH_RESET
        self.height = HEIGHT_RESET
        self.julia = False
        self.jx = 0  # Q4.28, bits 3:0 always 0.
        self.jy = 0

    @property
    def julia_c(self):
        """render()'s julia argument: None or (jx, jy)."""
        return (self.jx, self.jy) if self.julia else None

    def copy(self):
        r = Regs()
        r.__dict__.update(self.__dict__)
        return r

    def spi_write(self, addr, v):
        v = u32(v)
        if addr == REG_CX:
            self.cx = s32(v)
        elif addr == REG_CY:
            self.cy = s32(v)
        elif addr == REG_STEP:
            self.step = spi_step_value(v)
        elif addr == REG_ITER:
            self.max_iter = spi_iter_value(v)
        elif addr == REG_WIDTH:
            self.width = spi_size_value(v)
        elif addr == REG_HEIGHT:
            self.height = spi_size_value(v)
        elif addr == REG_CTRL:
            self.julia = bool(v & CTRL_JULIA)
        elif addr == REG_JX:
            self.jx = s32(v & J_MASK)
        elif addr == REG_JY:
            self.jy = s32(v & J_MASK)

    def read(self, addr):
        """Register value (0..5, 8, 9)."""
        if addr == REG_JX:
            return u32(self.jx)
        if addr == REG_JY:
            return u32(self.jy)
        return u32([self.cx, self.cy, self.step, self.max_iter, self.width,
                    self.height][addr])

    def press(self, pressed):
        """Apply one gamepad report whose newly pressed buttons are the set
        `pressed` (0 -> 1 changes). Returns True if it starts a frame.

        Up/down pan cy and right/left pan cx by an eighth of the frame,
        pan_steps(height) or pan_steps(width) steps, one step per cycle (cy
        first, then cx), all with the step from before the report; the
        step changes after the pans (see press_cycles).
        """
        step = self.step
        up, down = "up" in pressed, "down" in pressed
        left, right = "left" in pressed, "right" in pressed
        if up != down:
            d = pan_steps(self.height) * step
            self.cy = s32(self.cy + (d if up else -d))
        if left != right:
            d = pan_steps(self.width) * step
            self.cx = s32(self.cx + (d if right else -d))
        x, b = "x" in pressed, "b" in pressed
        if x and not b and step >> 1:
            self.step = step >> 1
        elif b and not x and not (step >> 30) & 1:
            self.step = s32(step << 1)
        a, y = "a" in pressed, "y" in pressed
        if a and not y and not (self.max_iter >> 9) & 1:
            self.max_iter = ((self.max_iter << 1) | 1) & 0x3FF
        elif y and not a and self.max_iter & 1:
            self.max_iter >>= 1
        if "select" in pressed:
            # Entering Julia mode: the (panned) centre becomes J.
            if not self.julia:
                self.jx = s32(self.cx & J_MASK)
                self.jy = s32(self.cy & J_MASK)
            self.julia = not self.julia
        return "start" in pressed

    def render(self):
        return render(self.cx, self.cy, self.step, self.max_iter, self.width,
                      self.height, self.julia_c)


def ascii_view(pixels, width, max_iter):
    """Small text rendering of a frame for the log: '@' never escapes,
    ' ' .. '%' escape early .. late."""
    shades = " .:-=+*#%@"
    n = max_iter + 1
    lines = []
    for r in range(0, len(pixels), width):
        row = pixels[r:r + width]
        lines.append("".join(
            "@" if v == 0 else shades[min(len(shades) - 2,
                                          (v - 1) * (len(shades) - 1) // n)]
            for v in row))
    return "\n".join(lines)
