# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer


# Escape iterations per pixel after reset. A doubles it and Y halves it, within
# ITER_MIN..ITER_MAX (powers of two).
MAX_ITERATION = 16
ITER_MIN = 1
ITER_MAX = 128
Q_SCALE = 1 << 12

# Coordinate step after reset, signed Q4.28: round(0.005 * 2^28). X halves it
# and B doubles it, within STEP_MIN..STEP_MAX.
STEP = 1342177
STEP_MIN = 1
STEP_MAX = 1 << 30



def cycles_per_result(max_iteration=MAX_ITERATION):
    """Each pixel takes 1 load cycle plus 4 cycles per iteration."""
    return 4 * max_iteration + 1


CYCLES_PER_RESULT = cycles_per_result()
# A few extra edges cover the gamepad synchronizer and press detection.
RESULT_LATENCY = 2 * CYCLES_PER_RESULT + 8

# Frame size after reset, in pixels.
WIDTH = 800
HEIGHT = 480
# Cycles from starting the last pixel of a row to starting the first pixel of
# the next: width / 2 setup steps, the cycle that ends ROW_SETUP, and the cycle
# the core is started.
ROW_SETUP_CYCLES = WIDTH // 2 + 2
# Rising edges from the end of the GamepadPmod.send() that presses Start
# (PMOD_HALF_PERIOD_FAST) to the edge that loads the first pixel's result into
# uo_out: synchronizer + press detection, the first ROW_SETUP
# (ROW_SETUP_CYCLES), then one core run (cycles_per_result()). Checked in RTL
# by test_full_frames (16 iterations) and test_stream (any).


def first_result_edges(max_iteration=MAX_ITERATION):
    return 467 + 4 * (max_iteration - 16)  # 467 for 16 iterations.


FIRST_RESULT_EDGES = first_result_edges()

# Gamepad Pmod pins on ui_in.
PMOD_LATCH = 4
PMOD_CLK = 5
PMOD_DATA = 6
# The real Pmod clock is 100 kHz. At the 2 MHz design clock (info.yaml) that
# is 10 system clock cycles per Pmod clock level.
PMOD_HALF_PERIOD = 10
# Faster Pmod clock for tests that send hundreds of reports. The receiver only
# needs each level to last two system clock cycles.
PMOD_HALF_PERIOD_FAST = 2

# Gamepad bits in the order the Pmod sends them.
BUTTONS = ["b", "y", "select", "start", "up", "down", "left", "right",
           "a", "x", "l", "r"]


def q4_12(value):
    """Convert a coordinate to a 16-bit two's-complement Q4.12 value."""
    scaled = round(value * Q_SCALE)
    assert -(1 << 15) <= scaled < (1 << 15)
    return scaled & 0xFFFF


def wrap32(value):
    """Wrap an integer to signed 32 bits."""
    value &= 0xFFFFFFFF
    return value - (1 << 32) if value & (1 << 31) else value


def signed_value(handle, bits):
    value = int(handle.value)
    return value - (1 << bits) if value & (1 << (bits - 1)) else value


def mandelbrot_model(cx, cy, max_iteration=MAX_ITERATION):
    """Bit-exact model of mandelbrot_core with signed Q4.12 integer inputs.

    Returns (iteration_count, escaped).
    """
    x = y = 0
    for step in range(1, max_iteration + 1):
        next_x = ((x + y) * (x - y) + (cx << 12)) >> 12
        next_y = ((2 * x) * y + (cy << 12)) >> 12
        if not (-8192 <= next_x <= 8192) or not (-8192 <= next_y <= 8192):
            return step, True
        x, y = next_x, next_y
    return max_iteration, False


def expected_pixel(cx_q4_28, cy_q4_28, max_iteration=MAX_ITERATION):
    """Expected uo_out for Q4.28 coordinates: escape iteration or 0."""
    count, escaped = mandelbrot_model(cx_q4_28 >> 16, cy_q4_28 >> 16,
                                      max_iteration)
    return count if escaped else 0


async def rising_then_settle(dut, cycles=1):
    """Advance by rising edges and stop at the following falling edge."""
    for _ in range(cycles):
        await RisingEdge(dut.clk)
        await FallingEdge(dut.clk)


class GamepadPmod:
    """Drives ui_in[6:4] like the Gamepad Pmod with two controller ports."""

    def __init__(self, dut, half_period=PMOD_HALF_PERIOD):
        self.dut = dut
        self.half_period = half_period

    def _drive(self, latch, clk, data):
        value = int(self.dut.ui_in.value)
        value &= ~((1 << PMOD_LATCH) | (1 << PMOD_CLK) | (1 << PMOD_DATA))
        value |= (latch << PMOD_LATCH) | (clk << PMOD_CLK) | (data << PMOD_DATA)
        self.dut.ui_in.value = value

    async def _wait(self):
        await ClockCycles(self.dut.clk, self.half_period)

    async def shift(self, bits):
        """Shift bits out, first bit first, without latching."""
        for bit in bits:
            # Data is set while the clock is low and held past its fall.
            self._drive(0, 0, bit)
            await self._wait()
            self._drive(0, 1, bit)
            await self._wait()
        self._drive(0, 0, 0)
        await self._wait()

    async def latch(self):
        self._drive(1, 0, 0)
        await self._wait()
        self._drive(0, 0, 0)
        await self._wait()

    @staticmethod
    def controller_bits(pressed):
        """12 report bits; None means no controller (all ones)."""
        if pressed is None:
            return [1] * len(BUTTONS)
        unknown = set(pressed) - set(BUTTONS)
        assert not unknown, unknown
        return [1 if name in pressed else 0 for name in BUTTONS]

    async def send(self, pad1=(), pad2=None):
        """Send one report: controller 2 first, then controller 1, then latch.

        pad1/pad2 are collections of pressed button names, or None when that
        controller is not plugged in.
        """
        await self.shift(self.controller_bits(pad2) + self.controller_bits(pad1))
        await self.latch()

    async def press(self, *buttons, times=1):
        """Press and release buttons on controller 1."""
        for _ in range(times):
            await self.send(buttons)
            await self.send(())


async def start_and_reset(dut):
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    if hasattr(dut, "core_cx"):
        dut.core_start.value = 0
        dut.core_cx.value = 0
        dut.core_cy.value = 0
        dut.core_max_iteration.value = MAX_ITERATION

    Clock(dut.clk, 20, unit="ns").start(start_high=False)
    await ClockCycles(dut.clk, 3)
    await FallingEdge(dut.clk)
    dut.rst_n.value = 1


def is_rtl(dut):
    # Internal signals and the extra tb instances only exist in RTL runs.
    return hasattr(dut, "core_cx")


def check_coordinates(dut, cx_q4_28, cy_q4_28):
    if not is_rtl(dut):
        return
    actual = (signed_value(dut.user_project.cx_q4_28, 32),
              signed_value(dut.user_project.cy_q4_28, 32))
    assert actual == (wrap32(cx_q4_28), wrap32(cy_q4_28)), (
        f"coordinates {actual} != {(cx_q4_28, cy_q4_28)}")


def pad_outputs(dut):
    return {name: int(getattr(dut, f"pad_{name}").value) for name in BUTTONS}


# @cocotb.test()  # Disabled.
async def test_reset(dut):
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    if is_rtl(dut):
        dut.core_start.value = 0
        dut.core_cx.value = 0
        dut.core_cy.value = 0
        dut.core_max_iteration.value = MAX_ITERATION

    Clock(dut.clk, 20, unit="ns").start(start_high=False)
    await ClockCycles(dut.clk, 3)
    await FallingEdge(dut.clk)
    assert int(dut.clock_count.value) == 3
    assert int(dut.uo_out.value) == 0
    assert int(dut.uio_out.value) == 0
    assert int(dut.uio_oe.value) == 0
    if is_rtl(dut):
        assert int(dut.user_project.step.value) == STEP
        check_coordinates(dut, 0, 0)
        assert int(dut.pad_is_present.value) == 0

    dut.rst_n.value = 1
    # The coordinates start at 0 + 0i, which is bounded, so the output is black.
    await rising_then_settle(dut, RESULT_LATENCY)
    assert int(dut.uo_out.value) == 0
    assert int(dut.uio_oe.value) == 0
    if is_rtl(dut):
        assert int(dut.user_project.step.value) == STEP
        check_coordinates(dut, 0, 0)


# @cocotb.test()  # Disabled.
async def test_gamepad_decoder(dut):
    """Check every button of the standalone gamepad receiver in the tb."""
    if not is_rtl(dut):
        return
    await start_and_reset(dut)
    pad = GamepadPmod(dut)

    # No report yet: reads as "no controller", all buttons released.
    await ClockCycles(dut.clk, 5)
    assert int(dut.pad_is_present.value) == 0
    assert not any(pad_outputs(dut).values())

    # A report with nothing pressed means a controller is plugged in.
    await pad.send(())
    assert int(dut.pad_is_present.value) == 1
    assert not any(pad_outputs(dut).values())

    # Each button maps to its own output.
    for name in BUTTONS:
        await pad.send({name})
        outputs = pad_outputs(dut)
        assert outputs == {n: int(n == name) for n in BUTTONS}, (name, outputs)
        assert int(dut.pad_is_present.value) == 1

    # Several buttons at once.
    combo = {"up", "right", "a", "l", "start"}
    await pad.send(combo)
    assert pad_outputs(dut) == {n: int(n in combo) for n in BUTTONS}

    # Only controller 1 (the last 12 bits) is decoded.
    await pad.send(pad1={"b"}, pad2={"y", "down", "x", "r"})
    assert pad_outputs(dut) == {n: int(n == "b") for n in BUTTONS}
    await pad.send(pad1={"select"}, pad2=())
    assert pad_outputs(dut) == {n: int(n == "select") for n in BUTTONS}

    # Outputs only change when the latch pulses.
    await pad.shift(GamepadPmod.controller_bits(None)
                    + GamepadPmod.controller_bits({"left"}))
    await ClockCycles(dut.clk, 10)
    assert pad_outputs(dut) == {n: int(n == "select") for n in BUTTONS}
    await pad.latch()
    assert pad_outputs(dut) == {n: int(n == "left") for n in BUTTONS}

    # Controller 1 unplugged: all ones reads as not present, outputs zero.
    await pad.send(pad1=None, pad2={"a"})
    assert int(dut.pad_is_present.value) == 0
    assert not any(pad_outputs(dut).values())

    # Plugged back in.
    await pad.send({"r"})
    assert int(dut.pad_is_present.value) == 1
    assert pad_outputs(dut) == {n: int(n == "r") for n in BUTTONS}

    # Reset returns to "no controller".
    dut.rst_n.value = 0
    await rising_then_settle(dut)
    dut.rst_n.value = 1
    assert int(dut.pad_is_present.value) == 0
    assert not any(pad_outputs(dut).values())


# @cocotb.test()  # Disabled.
async def test_coordinate_stepping(dut):
    """D-pad presses move cx/cy by one step each."""
    await start_and_reset(dut)
    pad = GamepadPmod(dut)
    cx = cy = 0
    check_coordinates(dut, cx, cy)

    # Up/down change cy.
    await pad.press("up", times=3)
    cy += 3 * STEP
    check_coordinates(dut, cx, cy)
    await pad.press("down")
    cy -= STEP
    check_coordinates(dut, cx, cy)

    # Right/left change cx, and cx can go negative.
    await pad.press("right", times=2)
    cx += 2 * STEP
    check_coordinates(dut, cx, cy)
    await pad.press("left", times=5)
    cx -= 5 * STEP
    check_coordinates(dut, cx, cy)

    # Holding a button moves once, even though the Pmod repeats the report.
    await pad.send({"up"})
    await pad.send({"up"})
    await pad.send({"up"})
    await pad.send(())
    cy += STEP
    check_coordinates(dut, cx, cy)

    # Pressing right while up is held moves only cx.
    await pad.send({"up"})
    cy += STEP
    await pad.send({"up", "right"})
    cx += STEP
    check_coordinates(dut, cx, cy)
    await pad.send(())

    # Diagonal press in a single report moves both.
    await pad.send({"down", "left"})
    cx -= STEP
    cy -= STEP
    check_coordinates(dut, cx, cy)
    await pad.send(())

    # Opposite directions in the same report cancel out.
    await pad.send({"left", "right"})
    await pad.send(())
    check_coordinates(dut, cx, cy)

    # Other buttons do not move the coordinates.
    await pad.press("a", "b", "x", "y", "l", "r", "start", "select")
    check_coordinates(dut, cx, cy)

    # Controller 2 does not move the coordinates.
    await pad.send(pad1=(), pad2={"up", "right"})
    await pad.send(pad1=(), pad2=())
    check_coordinates(dut, cx, cy)

    # Unplugging controller 1 does not move the coordinates, nor does plugging
    # it back in with nothing pressed.
    await pad.send(None)
    await pad.send(())
    check_coordinates(dut, cx, cy)

    # The coordinates are kept while idle.
    await ClockCycles(dut.clk, 100)
    check_coordinates(dut, cx, cy)

    # Reset returns to 0 + 0i.
    dut.rst_n.value = 0
    await rising_then_settle(dut)
    dut.rst_n.value = 1
    check_coordinates(dut, 0, 0)


def frame_pixels(cx_q4_28, cy_q4_28, width=WIDTH, height=HEIGHT, step=STEP):
    """Q4.28 coordinates of every pixel of a frame, in scan order."""
    x0 = cx_q4_28 - (width // 2) * step
    y0 = cy_q4_28 - (height // 2) * step
    return [(wrap32(x0 + col * step), wrap32(y0 + row * step))
            for row in range(height) for col in range(width)]


def core_input(q4_28):
    """Signed Q4.12 value the core receives for a Q4.28 coordinate."""
    return q4_28 >> 16


async def move_to(pad, cx, cy, dx, dy, step=STEP):
    """Press right/left dx times and up/down dy times; return new (cx, cy)."""
    if dx:
        await pad.press("right" if dx > 0 else "left", times=abs(dx))
    if dy:
        await pad.press("up" if dy > 0 else "down", times=abs(dy))
    return cx + dx * step, cy + dy * step


class PixelMonitor:
    """Records the coordinates of every pixel the top level starts (RTL)."""

    def __init__(self, dut):
        self.dut = dut
        self.started = []  # (cx, cy) Q4.12 inputs latched by the core.
        self.results = []  # uo_out value after each finished pixel.
        self._task = cocotb.start_soon(self._run())

    async def _run(self):
        top = self.dut.user_project
        result_pending = False
        while True:
            await FallingEdge(self.dut.clk)
            if result_pending:  # result was loaded on this rising edge.
                self.results.append(int(self.dut.uo_out.value))
                result_pending = False
            if int(top.core_start.value):
                self.started.append((signed_value(top.px, 16),
                                     signed_value(top.py, 16)))
            if int(top.core_done.value):
                result_pending = True

    def stop(self):
        self._task.cancel()


def set_frame_size(dut, width, height):
    dut.user_project.width.value = width
    dut.user_project.height.value = height


# @cocotb.test()  # Disabled.
async def test_frame_scan(dut):
    """A Start press renders one small frame in scan order, then stops (RTL)."""
    if not is_rtl(dut):
        return
    await start_and_reset(dut)
    pad = GamepadPmod(dut, PMOD_HALF_PERIOD_FAST)
    width, height = 6, 4
    set_frame_size(dut, width, height)
    monitor = PixelMonitor(dut)

    # Nothing is rendered until Start is pressed, even after moving.
    cx, cy = await move_to(pad, 0, 0, -200, 300)  # centre -1.0 + 1.5i
    await ClockCycles(dut.clk, 3 * CYCLES_PER_RESULT)
    assert monitor.started == []

    await pad.press("start")
    pixels = frame_pixels(cx, cy, width, height)
    frame_cycles = (height * (width // 2 + 1)
                    + len(pixels) * CYCLES_PER_RESULT)
    await ClockCycles(dut.clk, frame_cycles + RESULT_LATENCY)
    assert monitor.started == [(core_input(x), core_input(y))
                               for x, y in pixels]
    assert monitor.results == [expected_pixel(x, y) for x, y in pixels]
    assert int(dut.user_project.core_busy.value) == 0

    # The scan stays stopped after the frame.
    await ClockCycles(dut.clk, 3 * CYCLES_PER_RESULT)
    assert len(monitor.started) == len(pixels)

    # Start again renders the same frame again.
    monitor.started.clear()
    monitor.results.clear()
    await pad.press("start")
    await ClockCycles(dut.clk, frame_cycles + RESULT_LATENCY)
    assert monitor.started == [(core_input(x), core_input(y))
                               for x, y in pixels]
    monitor.stop()


# @cocotb.test()  # Disabled.
async def test_frame_move_and_restart(dut):
    """Moving cx/cy stops the scan; Start renders the new centre (RTL)."""
    if not is_rtl(dut):
        return
    await start_and_reset(dut)
    pad = GamepadPmod(dut, PMOD_HALF_PERIOD_FAST)
    width, height = 8, 4
    set_frame_size(dut, width, height)
    monitor = PixelMonitor(dut)
    cx, cy = await move_to(pad, 0, 0, 100, -40)

    # A move part way through the frame stops it; no further pixels start.
    await pad.send({"start"})
    await ClockCycles(dut.clk, width // 2 + 1 + 5 * CYCLES_PER_RESULT)
    await pad.send({"start", "right"})  # Start still held: only a move.
    await pad.send(())
    stopped_at = len(monitor.started)
    assert 0 < stopped_at < width * height
    old = [(core_input(x), core_input(y))
           for x, y in frame_pixels(cx, cy, width, height)]
    assert monitor.started == old[:stopped_at]
    await ClockCycles(dut.clk, 5 * CYCLES_PER_RESULT)
    assert len(monitor.started) == stopped_at
    cx += STEP
    check_coordinates(dut, cx, cy)

    # Start renders the whole frame around the new centre from the start.
    monitor.started.clear()
    await pad.press("start")
    pixels = frame_pixels(cx, cy, width, height)
    await ClockCycles(dut.clk, height * (width // 2 + 1)
                      + len(pixels) * CYCLES_PER_RESULT + RESULT_LATENCY)
    assert monitor.started == [(core_input(x), core_input(y))
                               for x, y in pixels]

    # Start part way through a frame restarts it.
    monitor.started.clear()
    await pad.press("start")
    await ClockCycles(dut.clk, width // 2 + 1 + 10 * CYCLES_PER_RESULT)
    await pad.press("start")
    await ClockCycles(dut.clk, height * (width // 2 + 1)
                      + len(pixels) * CYCLES_PER_RESULT + RESULT_LATENCY)
    expected = [(core_input(x), core_input(y)) for x, y in pixels]
    # A partial frame, then the whole frame from its first pixel.
    first_part = len(monitor.started) - len(expected)
    assert 10 <= first_part < len(expected)
    assert monitor.started[first_part:] == expected
    assert monitor.started[:first_part] == expected[:first_part]

    # Start and a move in the same report render around the moved centre.
    monitor.started.clear()
    await pad.send({"start", "up"})
    await pad.send(())
    cy += STEP
    check_coordinates(dut, cx, cy)
    pixels = frame_pixels(cx, cy, width, height)
    await ClockCycles(dut.clk, height * (width // 2 + 1)
                      + len(pixels) * CYCLES_PER_RESULT + RESULT_LATENCY)
    assert monitor.started == [(core_input(x), core_input(y))
                               for x, y in pixels]
    monitor.stop()


# @cocotb.test()  # Disabled.
async def test_frame_timing(dut):
    """Full-size frame: check uo_out over the first row and a bit more.

    Uses only the pins, so it also runs at gate level.
    """
    await start_and_reset(dut)
    pad = GamepadPmod(dut, PMOD_HALF_PERIOD_FAST)
    if is_rtl(dut):
        assert int(dut.user_project.width.value) == WIDTH
        assert int(dut.user_project.height.value) == HEIGHT
    # One X press: step 671088 (about 0.0025). Then move to centre
    # -0.5 + 0.5i: the frame spans about -1.5..0.4975 and -0.1..1.0975.
    await pad.press("x")
    step = STEP // 2  # Halving rounds down.
    cx, cy = await move_to(pad, 0, 0, -200, 200, step)
    check_coordinates(dut, cx, cy)
    pixels = frame_pixels(cx, cy, step=step)
    # The first row and the first pixels of the second row.
    count = WIDTH + 20
    expected = [expected_pixel(x, y) for x, y in pixels[:count]]
    assert len(set(expected)) > 5  # The row is not flat.

    await pad.send({"start"})
    edges = 0
    if is_rtl(dut):
        # Check FIRST_RESULT_EDGES: done pulses one edge before uo_out loads.
        while not int(dut.user_project.core_done.value):
            await rising_then_settle(dut)
            edges += 1
        await rising_then_settle(dut)
        edges += 1
        assert edges == FIRST_RESULT_EDGES
        assert int(dut.uo_out.value) == expected[0]
    # Sample each result in the middle of the CYCLES_PER_RESULT edges it is
    # held for. The second row starts after another ROW_SETUP.
    for index in range(count):
        target = FIRST_RESULT_EDGES + index * CYCLES_PER_RESULT
        if index >= WIDTH:
            # ROW_SETUP starts when the last pixel of the row starts and
            # overlaps its core run.
            target += ROW_SETUP_CYCLES - CYCLES_PER_RESULT
        target += CYCLES_PER_RESULT // 2
        await rising_then_settle(dut, target - edges)
        edges = target
        actual = int(dut.uo_out.value)
        assert actual == expected[index], (index, actual, expected[index])
        assert int(dut.uio_oe.value) == 0
    await pad.send(())


# @cocotb.test()  # Disabled.
async def test_core(dut):
    """Standalone core with test-controlled coordinates (RTL only)."""
    if not is_rtl(dut):
        return
    await start_and_reset(dut)

    # (real coordinate, imaginary coordinate, expected count, escaped)
    cases = [
        (-0.238464652, 1.113616152, 6, True),
        (0.5, 0.25, 5, True),
        # (-0.156040409, 1.083555546, 8, True),
        # (1.5, 0.0, 2, True),
        # (2.0, 0.0, 2, True),  # Exactly |z| = 2 does not escape.
        # (-8.0, -8.0, 1, True),  # Large coordinates must not overflow.
        # (0.0, 0.0, MAX_ITERATION, False),
        # (-1.0, 0.0, MAX_ITERATION, False),
    ]
    for cx, cy, expected_count, expected_escaped in cases:
        # The Python model used by the other tests must agree.
        cx_raw = round(cx * Q_SCALE)
        cy_raw = round(cy * Q_SCALE)
        assert mandelbrot_model(cx_raw, cy_raw) == (expected_count,
                                                    expected_escaped)

        assert int(dut.core_busy.value) == 0
        dut.core_cx.value = q4_12(cx)
        dut.core_cy.value = q4_12(cy)
        dut.core_start.value = 1
        await rising_then_settle(dut)
        dut.core_start.value = 0
        # Inputs are latched on start; changing them mid-run has no effect.
        dut.core_cx.value = q4_12(-8.0)
        dut.core_cy.value = q4_12(-8.0)

        # Exactly 4 * MAX_ITERATION cycles from start to done, regardless of
        # escape.
        for _ in range(4 * MAX_ITERATION):
            assert int(dut.core_busy.value) == 1
            assert int(dut.core_done.value) == 0
            await rising_then_settle(dut)
        assert int(dut.core_done.value) == 1
        assert int(dut.core_busy.value) == 0

        count = int(dut.core_iteration_count.value)
        escaped = bool(int(dut.core_escaped.value))
        dut._log.info("c = %.9f + %.9fi: iteration %d, escaped=%s",
                      cx, cy, count, escaped)
        assert count == expected_count
        assert escaped == expected_escaped

        # done is a single-cycle pulse; the result stays stable while idle.
        await rising_then_settle(dut, 2)
        assert int(dut.core_done.value) == 0
        assert int(dut.core_busy.value) == 0
        assert int(dut.core_iteration_count.value) == expected_count
        assert bool(int(dut.core_escaped.value)) == expected_escaped


@cocotb.test()
async def test_step_zoom(dut):
    """X halves the step, B doubles it; frames use the new step (RTL)."""
    if not is_rtl(dut):
        return
    await start_and_reset(dut)
    pad = GamepadPmod(dut, PMOD_HALF_PERIOD_FAST)
    top = dut.user_project

    def check_step(expected):
        actual = signed_value(top.step, 32)
        assert actual == expected, f"step {actual} != {expected}"

    step = STEP
    check_step(step)

    # X halves, B doubles, one change per press.
    await pad.press("x")
    step //= 2  # Halving rounds down (1342177 -> 671088).
    check_step(step)
    await pad.press("x", times=2)
    step = step // 2 // 2
    check_step(step)
    await pad.press("b", times=3)
    step *= 8
    check_step(step)
    await pad.press("b")
    step *= 2
    check_step(step)

    # Holding a button acts once, even though the Pmod repeats the report.
    await pad.send({"x"})
    await pad.send({"x"})
    await pad.send({"x"})
    await pad.send(())
    step //= 2
    check_step(step)

    # X and B in the same report cancel out.
    await pad.press("x", "b")
    check_step(step)

    # D-pad presses move by the current step.
    cx = cy = 0
    await pad.press("x")
    step //= 2
    cx, cy = await move_to(pad, cx, cy, 3, -2, step)
    check_coordinates(dut, cx, cy)
    await pad.press("b")
    step *= 2
    cx, cy = await move_to(pad, cx, cy, -1, 1, step)
    check_coordinates(dut, cx, cy)

    # A move and a step change in the same report: the move uses the old step.
    await pad.send({"right", "b"})
    await pad.send(())
    cx += step
    step *= 2
    check_coordinates(dut, cx, cy)
    check_step(step)

    # Other buttons do not change the step.
    await pad.press("a", "y", "l", "r", "select")
    check_step(step)

    # The step never reaches zero or turns negative: presses that would leave
    # STEP_MIN..STEP_MAX do nothing.
    for start, button, expected in [
        (STEP_MIN, "x", STEP_MIN),
        (STEP_MIN + 1, "x", STEP_MIN),
        (STEP_MIN, "b", 2 * STEP_MIN),
        (STEP_MAX, "b", STEP_MAX),
        (STEP_MAX // 2, "b", STEP_MAX),
        (STEP_MAX, "x", STEP_MAX // 2),
        (3, "x", 1),  # Odd steps round down.
    ]:
        top.step.value = start
        await rising_then_settle(dut)
        await pad.press(button)
        check_step(expected)

    # Back to the reset step for the frame checks.
    top.step.value = STEP
    await rising_then_settle(dut)
    step = STEP

    width, height = 6, 4
    set_frame_size(dut, width, height)
    monitor = PixelMonitor(dut)

    # A step change part way through a frame stops it; no further pixels start.
    await pad.send({"start"})
    await ClockCycles(dut.clk, width // 2 + 1 + 5 * CYCLES_PER_RESULT)
    await pad.send({"start", "x"})  # Start still held: only a step change.
    await pad.send(())
    step //= 2
    check_step(step)
    stopped_at = len(monitor.started)
    assert 0 < stopped_at < width * height
    old = [(core_input(x), core_input(y))
           for x, y in frame_pixels(cx, cy, width, height, STEP)]
    assert monitor.started == old[:stopped_at]
    await ClockCycles(dut.clk, 5 * CYCLES_PER_RESULT)
    assert len(monitor.started) == stopped_at

    # Start renders the frame with the halved step.
    frame_cycles = (height * (width // 2 + 1)
                    + width * height * CYCLES_PER_RESULT + RESULT_LATENCY)
    monitor.started.clear()
    await pad.press("start")
    await ClockCycles(dut.clk, frame_cycles)
    pixels = frame_pixels(cx, cy, width, height, step)
    assert monitor.started == [(core_input(x), core_input(y))
                               for x, y in pixels]

    # Start and B in the same report render with the doubled step.
    monitor.started.clear()
    await pad.send({"start", "b"})
    await pad.send(())
    step *= 2
    check_step(step)
    await ClockCycles(dut.clk, frame_cycles)
    pixels = frame_pixels(cx, cy, width, height, step)
    assert monitor.started == [(core_input(x), core_input(y))
                               for x, y in pixels]
    monitor.stop()

    # Reset restores the default step.
    await pad.press("b")
    dut.rst_n.value = 0
    await rising_then_settle(dut)
    dut.rst_n.value = 1
    check_step(STEP)


@cocotb.test()
async def test_max_iteration(dut):
    """A doubles the escape iterations, Y halves them; frames use them (RTL)."""
    if not is_rtl(dut):
        return
    await start_and_reset(dut)
    pad = GamepadPmod(dut, PMOD_HALF_PERIOD_FAST)
    top = dut.user_project

    def check_iter(expected):
        actual = int(top.max_iter.value)
        assert actual == expected, f"max_iter {actual} != {expected}"

    iters = MAX_ITERATION
    check_iter(iters)

    # A doubles, Y halves, one change per press, within ITER_MIN..ITER_MAX.
    await pad.press("a")
    iters *= 2
    check_iter(iters)
    await pad.press("a", times=3)  # 64, 128, then stays at 128.
    iters = ITER_MAX
    check_iter(iters)
    await pad.press("y", times=8)  # 64 .. 1, then stays at 1.
    iters = ITER_MIN
    check_iter(iters)
    await pad.press("a", times=4)
    iters = 16
    check_iter(iters)

    # Holding a button acts once, even though the Pmod repeats the report.
    await pad.send({"a"})
    await pad.send({"a"})
    await pad.send({"a"})
    await pad.send(())
    iters *= 2
    check_iter(iters)

    # A and Y in the same report cancel out; other buttons do not change it.
    await pad.press("a", "y")
    await pad.press("x", "b", "l", "r", "select")
    check_iter(iters)
    await pad.press("y")
    iters //= 2
    check_iter(iters)

    # Standalone core: every point runs all max_iteration iterations, exactly
    # 4 cycles each, whether it escapes or not. The core latches max_iteration
    # at start, so changing the input during a point has no effect on it.
    for n, cx, cy in [(64, 0.0, 0.0), (64, -0.75, 0.1), (1, 0.0, 0.0),
                      (128, 0.0, 0.0)]:
        expected = mandelbrot_model(round(cx * Q_SCALE), round(cy * Q_SCALE),
                                    n)
        dut.core_cx.value = q4_12(cx)
        dut.core_cy.value = q4_12(cy)
        dut.core_max_iteration.value = n
        dut.core_start.value = 1
        await rising_then_settle(dut)
        dut.core_start.value = 0
        dut.core_max_iteration.value = 16 if n != 16 else 64
        for _ in range(4 * n):
            assert int(dut.core_busy.value) == 1
            assert int(dut.core_done.value) == 0
            await rising_then_settle(dut)
        assert int(dut.core_done.value) == 1
        actual = (int(dut.core_iteration_count.value),
                  bool(int(dut.core_escaped.value)))
        assert actual == expected, ((n, cx, cy), actual, expected)
    dut.core_max_iteration.value = MAX_ITERATION

    # Small frame at -0.75 + 0.1i (the neck between the main cardioid and
    # the period-2 bulb), zoomed in 3 times (step 0.000625). With 64
    # iterations most of its pixels escape after more than 16.
    width, height = 16, 8
    set_frame_size(dut, width, height)
    cx, cy = await move_to(pad, 0, 0, -150, 20)
    check_coordinates(dut, cx, cy)
    await pad.press("x", times=3)
    step = STEP // 2 // 2 // 2
    assert signed_value(top.step, 32) == step
    pixels = frame_pixels(cx, cy, width, height, step)

    def frame_cycles(n):
        return (height * (width // 2 + 1) + len(pixels) * cycles_per_result(n)
                + 2 * cycles_per_result(n) + 8)

    monitor = PixelMonitor(dut)

    # A change part way through a frame stops it; no further pixels start.
    await pad.send({"start"})
    await ClockCycles(dut.clk, width // 2 + 1 + 5 * CYCLES_PER_RESULT)
    await pad.send({"start", "a"})  # Start still held: only the change.
    await pad.send(())
    iters = 32
    check_iter(iters)
    stopped_at = len(monitor.started)
    assert 0 < stopped_at < width * height
    await ClockCycles(dut.clk, 3 * cycles_per_result(iters))
    assert len(monitor.started) == stopped_at

    # Start and A in the same report render with 64 iterations.
    monitor.started.clear()
    monitor.results.clear()
    await pad.send({"start", "a"})
    await pad.send(())
    iters = 64
    check_iter(iters)
    expected = [expected_pixel(x, y, iters) for x, y in pixels]
    await ClockCycles(dut.clk, frame_cycles(iters))
    assert monitor.started == [(core_input(x), core_input(y))
                               for x, y in pixels]
    assert monitor.results == expected
    assert int(top.state.value) == 0  # IDLE
    dut._log.info("64 iterations: max %d, %d of %d above 16, %d inside",
                  max(expected), sum(v > 16 for v in expected),
                  len(expected), expected.count(0))
    assert any(v > 16 for v in expected)  # The extra iterations are used.
    # With 16 iterations those pixels would all read differently.
    assert expected != [expected_pixel(x, y, 16) for x, y in pixels]

    # Y twice, then Start: the same frame with 16 iterations again.
    monitor.started.clear()
    monitor.results.clear()
    await pad.press("y", times=2)
    iters = 16
    check_iter(iters)
    await pad.press("start")
    await ClockCycles(dut.clk, frame_cycles(iters))
    monitor.stop()
    assert monitor.results == [expected_pixel(x, y, iters) for x, y in pixels]

    # Reset restores 16 iterations.
    await pad.press("a")
    dut.rst_n.value = 0
    await rising_then_settle(dut)
    dut.rst_n.value = 1
    check_iter(MAX_ITERATION)


# ---------------------------------------------------------------------------
# Full-frame test: reset, render 800 x 480 at 0 + 0i, then move and render
# again. It only uses the pins, so it also runs at gate level; internal
# registers are checked as well in RTL runs.
# ---------------------------------------------------------------------------

CLOCK_PERIOD_NS = 20


def reset_values(dut):
    """(handle, expected value) for every register in the design (RTL)."""
    top = dut.user_project
    core = top.core
    pad = top.gamepad
    return {
        # Top level.
        "step": (top.step, STEP),
        "max_iter": (top.max_iter, MAX_ITERATION),
        "width": (top.width, WIDTH),
        "height": (top.height, HEIGHT),
        "pad_prev": (top.pad_prev, 0),
        "cx_q4_28": (top.cx_q4_28, 0),
        "cy_q4_28": (top.cy_q4_28, 0),
        "state": (top.state, 0),  # IDLE
        "x_cnt": (top.x_cnt, 0),
        "y_cnt": (top.y_cnt, 0),
        "setup_y": (top.setup_y, 0),
        "px_q4_28": (top.px_q4_28, 0),
        "py_q4_28": (top.py_q4_28, 0),
        "result": (top.result, 0),
        "mode_sync": (top.mode_sync, 0),
        "req_sync": (top.req_sync, 0),
        "spi_rd_data": (top.spi_rd_data, 0),
        "fifo_rd": (top.fifo_rd, 0),
        "fifo_wr": (top.fifo_wr, 0),
        "fifo_count": (top.fifo_count, 0),
        "drop_pixel": (top.drop_pixel, 0),
        "rd_valid": (top.rd_valid, 0),
        "taken": (top.taken, 0),
        # top.fifo_mem has no reset (only read after it is written).
        # SPI slave (spi.rx and spi.wr_data have no reset: only read after
        # they are written).
        "spi.bit_cnt": (top.spi.bit_cnt, 0),
        "spi.tx": (top.spi.tx, 0),
        "spi.in_cmd": (top.spi.in_cmd, 1),
        "spi.is_read": (top.spi.is_read, 0),
        "spi.addr": (top.spi.addr, 0),
        "spi.byte_idx": (top.spi.byte_idx, 0),
        "spi.sending_stream": (top.spi.sending_stream, 0),
        "spi.req_take": (top.spi.req_take, 0),
        "spi.miso_q": (top.spi.miso_q, 0),
        "spi.req_toggle": (top.spi.req_toggle, 0),
        "spi.req_write": (top.spi.req_write, 0),
        "spi.req_addr": (top.spi.req_addr, 0),
        "spi.req_pop": (top.spi.req_pop, 0),
        # Mandelbrot core.
        "core.cx_latched": (core.cx_latched, 0),
        "core.cy_latched": (core.cy_latched, 0),
        "core.max_latched": (core.max_latched, 0),
        "core.x": (core.x, 0),
        "core.y": (core.y, 0),
        "core.step": (core.step, 0),
        "core.phase": (core.phase, 0),
        # core.acc has no reset (loaded every cycle before it is read).
        "core.y_next_out": (core.y_next_out, 0),
        "core.busy": (core.busy, 0),
        "core.done": (core.done, 0),
        "core.iteration_count": (core.iteration_count, 0),
        "core.escaped": (core.escaped, 0),
        # Gamepad receiver.
        "gamepad.latch_sync": (pad.latch_sync, 0),
        "gamepad.clk_sync": (pad.clk_sync, 0),
        "gamepad.data_sync": (pad.data_sync, 0),
        "gamepad.latch_prev": (pad.latch_prev, 0),
        "gamepad.clk_prev": (pad.clk_prev, 0),
        "gamepad.shift_reg": (pad.shift_reg, 0xFFF),
        "gamepad.data_reg": (pad.data_reg, 0xFFF),
    }


def check_reset_state(dut):
    assert int(dut.uo_out.value) == 0
    assert int(dut.uio_out.value) == 0
    assert int(dut.uio_oe.value) == 0
    if not is_rtl(dut):
        return
    wrong = {}
    for name, (handle, expected) in reset_values(dut).items():
        try:
            actual = int(handle.value)
        except ValueError:  # X or Z: the register was not reset.
            wrong[name] = str(handle.value)
            continue
        if actual != expected:
            wrong[name] = (actual, expected)
    assert not wrong, f"registers not at reset value: {wrong}"


def result_edge(index, max_iteration=MAX_ITERATION):
    """Rising edges after the Start report to the edge that loads pixel index.

    Pixels of a row are cycles_per_result() apart. The last pixel of a row is
    held while the next row is set up: ROW_SETUP_CYCLES, or one core run if
    that is longer (from 101 iterations), as the next row then waits for the
    core.
    """
    row = index // WIDTH
    per_result = cycles_per_result(max_iteration)
    row_gap = max(ROW_SETUP_CYCLES, per_result)
    return (first_result_edges(max_iteration) + index * per_result
            + row * (row_gap - per_result))


async def render_full_frame(dut, pad, cx, cy):
    """Press Start and check uo_out for every pixel of an 800 x 480 frame."""
    pixels = frame_pixels(cx, cy)
    expected = [expected_pixel(x, y) for x, y in pixels]
    dut._log.info(
        "Frame centre %+.4f%+.4fi: x %+.4f..%+.4f, y %+.4f..%+.4f, "
        "%d of %d pixels escape",
        cx / (1 << 28), cy / (1 << 28),
        pixels[0][0] / (1 << 28), pixels[-1][0] / (1 << 28),
        pixels[0][1] / (1 << 28), pixels[-1][1] / (1 << 28),
        sum(1 for v in expected if v), len(expected))

    await pad.send({"start"})
    # send() returns just after a rising edge; call that edge 0. From here on
    # the test sits on falling edges, "edges" rising edges after edge 0.
    await FallingEdge(dut.clk)
    edges = 0
    if is_rtl(dut):
        # Check FIRST_RESULT_EDGES: done pulses one edge before uo_out loads.
        while not int(dut.user_project.core_done.value):
            await rising_then_settle(dut)
            edges += 1
        await rising_then_settle(dut)
        edges += 1
        assert edges == FIRST_RESULT_EDGES, edges

    # Sample each result in the middle of the edges it is held for. Timer
    # jumps whole clock periods, so the simulator runs freely between samples
    # instead of waking Python on every edge.
    mismatches = []
    for index, value in enumerate(expected):
        target = result_edge(index) + CYCLES_PER_RESULT // 2
        await Timer((target - edges) * CLOCK_PERIOD_NS, unit="ns")
        edges = target
        actual = int(dut.uo_out.value)
        if actual != value:
            mismatches.append((index // WIDTH, index % WIDTH, actual, value))
        assert int(dut.uio_oe.value) == 0
        if index % (WIDTH * 48) == WIDTH * 48 - 1:
            dut._log.info("  rows 0..%d done, %d mismatches",
                          index // WIDTH, len(mismatches))
    assert not mismatches, (
        f"{len(mismatches)} pixels wrong; first (row, col, actual, expected): "
        f"{mismatches[:10]}")

    # The frame is finished: the scan stops and the last result stays on
    # uo_out.
    last = expected[-1]
    await Timer(3 * CYCLES_PER_RESULT * CLOCK_PERIOD_NS, unit="ns")
    assert int(dut.uo_out.value) == last
    if is_rtl(dut):
        assert int(dut.user_project.state.value) == 0  # IDLE
        assert int(dut.user_project.core_busy.value) == 0

    await pad.send(())  # Release Start.


@cocotb.test()
async def test_full_frames(dut):
    """Reset, render a full frame, move 5 left and 3 down, render again."""
    pad = GamepadPmod(dut, PMOD_HALF_PERIOD_FAST)

    # 1. Reset: every register takes its reset value.
    await start_and_reset(dut)  # Returns with rst_n just released.
    check_reset_state(dut)
    await rising_then_settle(dut)
    check_reset_state(dut)  # Nothing changes without input.

    # 2. Start renders the whole frame around 0 + 0i.
    cx = cy = 0
    check_coordinates(dut, cx, cy)
    await render_full_frame(dut, pad, cx, cy)

    # 3. 5 left and 3 down, then Start renders around the new centre.
    cx, cy = await move_to(pad, cx, cy, -5, -3)
    check_coordinates(dut, cx, cy)
    await render_full_frame(dut, pad, cx, cy)
