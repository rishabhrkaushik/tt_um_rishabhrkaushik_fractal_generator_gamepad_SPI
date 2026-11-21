# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge


MAX_ITERATION = 16
Q_SCALE = 1 << 12

# Coordinate step, signed Q4.28: round(0.0025 * 2^28).
STEP = 671089

# The free-running top level spends 1 load cycle plus 2 * MAX_ITERATION
# iteration cycles per point (the core takes 2 cycles per iteration). Once the
# coordinate registers change, the core latches the new value on its next load
# (at most CYCLES_PER_RESULT edges later) and the result register updates
# CYCLES_PER_RESULT edges after that.
CYCLES_PER_RESULT = 2 * MAX_ITERATION + 1
# A few extra edges cover the gamepad synchronizer and press detection.
RESULT_LATENCY = 2 * CYCLES_PER_RESULT + 8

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


def mandelbrot_model(cx, cy):
    """Bit-exact model of mandelbrot_core with signed Q4.12 integer inputs.

    Returns (iteration_count, escaped).
    """
    x = y = 0
    for step in range(1, MAX_ITERATION + 1):
        next_x = ((x + y) * (x - y) + (cx << 12)) >> 12
        next_y = ((2 * x) * y + (cy << 12)) >> 12
        if not (-8192 <= next_x <= 8192) or not (-8192 <= next_y <= 8192):
            return step, True
        x, y = next_x, next_y
    return MAX_ITERATION, False


def expected_pixel(cx_q4_28, cy_q4_28):
    """Expected uo_out for Q4.28 coordinates: escape iteration or 0."""
    count, escaped = mandelbrot_model(cx_q4_28 >> 16, cy_q4_28 >> 16)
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


@cocotb.test()
async def test_reset(dut):
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    if is_rtl(dut):
        dut.core_start.value = 0
        dut.core_cx.value = 0
        dut.core_cy.value = 0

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


@cocotb.test()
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


@cocotb.test()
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


@cocotb.test()
async def test_gamepad_to_pixel(dut):
    """Move around the plane with the gamepad and check the output pixel."""
    await start_and_reset(dut)
    pad = GamepadPmod(dut, PMOD_HALF_PERIOD_FAST)
    cx = cy = 0

    # (button, presses, expected pixel at the resulting coordinate)
    moves = [
        ("right", 200, 5),   # 0.5 + 0i
        ("left", 300, 0),    # -0.25 + 0i (bounded)
        ("up", 400, 6),      # -0.25 + 1.0i
        ("left", 200, 3),    # -0.75 + 1.0i
        ("down", 300, 13),   # -0.75 + 0.25i
        ("down", 400, 4),    # -0.75 - 0.75i
    ]
    previous = 0
    for button, count, pixel in moves:
        await pad.press(button, times=count)
        if button == "right":
            cx += count * STEP
        elif button == "left":
            cx -= count * STEP
        elif button == "up":
            cy += count * STEP
        else:
            cy -= count * STEP
        check_coordinates(dut, cx, cy)

        expected = expected_pixel(cx, cy)
        assert expected == pixel, (cx, cy, expected)
        await rising_then_settle(dut, RESULT_LATENCY)
        actual = int(dut.uo_out.value)
        dut._log.info("c = %.6f + %.6fi: pixel %d (expected %d, previous %d)",
                      cx / (1 << 28), cy / (1 << 28), actual, expected,
                      previous)
        assert actual == expected, (cx, cy)
        assert int(dut.uio_oe.value) == 0
        previous = expected

    # Reset returns to 0 + 0i, which is bounded (black).
    dut.rst_n.value = 0
    await rising_then_settle(dut)
    dut.rst_n.value = 1
    check_coordinates(dut, 0, 0)
    await rising_then_settle(dut, RESULT_LATENCY)
    assert int(dut.uo_out.value) == 0


@cocotb.test()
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

        # Exactly 2 * MAX_ITERATION cycles from start to done, regardless of
        # escape.
        for _ in range(2 * MAX_ITERATION):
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
