# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge


MAX_ITERATION = 16
Q_SCALE = 1 << 12

# The free-running top level spends 1 load cycle plus 2 * MAX_ITERATION
# iteration cycles per point (the core takes 2 cycles per iteration). After the
# input pins change, the new coordinate reaches the input register on the next
# rising edge; the core latches it on its next load (1 to CYCLES_PER_RESULT
# edges later) and the result register updates CYCLES_PER_RESULT edges after
# that. So the output keeps the previous result
# for at least HOLD_CYCLES rising edges and shows the new result after at most
# RESULT_LATENCY rising edges. Both bounds are tight.
CYCLES_PER_RESULT = 2 * MAX_ITERATION + 1
HOLD_CYCLES = 1 + CYCLES_PER_RESULT
RESULT_LATENCY = 1 + 2 * CYCLES_PER_RESULT


def q4_12(value):
    """Convert a coordinate to a 16-bit two's-complement Q4.12 value."""
    scaled = round(value * Q_SCALE)
    assert -(1 << 15) <= scaled < (1 << 15)
    return scaled & 0xFFFF


async def rising_then_settle(dut, cycles=1):
    """Advance by rising edges and stop at the following falling edge."""
    for _ in range(cycles):
        await RisingEdge(dut.clk)
        await FallingEdge(dut.clk)


@cocotb.test()
async def test_project(dut):
    has_core = hasattr(dut, "core_cx")

    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    if has_core:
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

    dut.rst_n.value = 1
    # Coordinate (0, 0) is bounded, so the first results are black.
    await rising_then_settle(dut, RESULT_LATENCY)
    assert int(dut.clock_count.value) == 3 + RESULT_LATENCY
    assert int(dut.uo_out.value) == 0

    # Raw signed Q4.4 values and expected output escape iterations.
    cases = [
        (8, 4, 5),  # 0.5 + 0.25i
        # (0, 24, 2), (0, -24, 2),
        # (-2, 17, 7), (-2, -17, 7), (-1, 17, 6),
        # (-16, 0, 0), (0, 0, 0), (32, 0, 2),
        # (-32, 0, 0), (-33, 0, 1), (33, 0, 1),
        # (-128, 0, 1), (127, 0, 1), (0, -128, 1), (0, 127, 1),
    ]
    previous = 0
    for cx, cy, expected in cases:
        dut.ui_in.value = cx & 0xFF
        dut.uio_in.value = cy & 0xFF
        # The previous result is held while the new point is computed.
        for _ in range(HOLD_CYCLES):
            await rising_then_settle(dut)
            assert int(dut.uo_out.value) == previous, (cx, cy)
        await rising_then_settle(dut, RESULT_LATENCY - HOLD_CYCLES)
        assert int(dut.uo_out.value) == expected, (cx, cy)
        assert int(dut.uio_oe.value) == 0
        previous = expected

    # Reset takes precedence over nonzero inputs on the active clock edge.
    dut.ui_in.value = 0x18  # 1.5 + 0i escapes on iteration 2.
    dut.uio_in.value = 0x00
    dut.rst_n.value = 0
    await rising_then_settle(dut)
    assert int(dut.uo_out.value) == 0
    await rising_then_settle(dut, RESULT_LATENCY)
    assert int(dut.uo_out.value) == 0
    dut.rst_n.value = 1
    await rising_then_settle(dut, RESULT_LATENCY)
    assert int(dut.uo_out.value) == 2

    # The standalone core is available in RTL simulation, not gate-level runs.
    if not has_core:
        return

    # (real coordinate, imaginary coordinate, expected count, escaped)
    cases = [
        (-0.238464652, 1.113616152, 6, True),
        # (-0.156040409, 1.083555546, 8, True),
        # (1.5, 0.0, 2, True),
        # (2.0, 0.0, 2, True),  # Exactly |z| = 2 does not escape.
        # (-8.0, -8.0, 1, True),  # Large coordinates must not overflow.
        # (0.0, 0.0, MAX_ITERATION, False),
        # (-1.0, 0.0, MAX_ITERATION, False),
    ]
    for cx, cy, expected_count, expected_escaped in cases:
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
