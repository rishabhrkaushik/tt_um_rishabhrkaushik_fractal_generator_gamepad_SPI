# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0

import cocotb
from cocotb.triggers import Timer


MAX_ITERATION = 16
Q_SCALE = 1 << 12


def q4_12(value):
    """Convert a coordinate to a 16-bit two's-complement Q4.12 value."""
    scaled = round(value * Q_SCALE)
    assert -(1 << 15) <= scaled < (1 << 15)
    return scaled & 0xFFFF


@cocotb.test()
async def test_project(dut):
    dut.ena.value = 1
    dut.clk.value = 0
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 1
    await Timer(1, unit="ns")
    # The fixed top-level coordinate escapes at iteration 8.
    assert int(dut.uo_out.value) == 8
    assert int(dut.uio_out.value) == 0
    assert int(dut.uio_oe.value) == 0

    # Unused inputs must not affect the fixed-coordinate result.
    dut.ui_in.value = 0xFF
    dut.uio_in.value = 0xFF
    dut.ena.value = 0
    dut.rst_n.value = 0
    dut.clk.value = 1
    await Timer(1, unit="ns")
    assert int(dut.uo_out.value) == 8

    # The standalone core is available in RTL simulation, not gate-level runs.
    if not hasattr(dut, "core_cx"):
        return

    # (real coordinate, imaginary coordinate, expected count, escaped)
    cases = [
        (-0.238464652, 1.113616152, 6, True),
        (-0.156040409, 1.083555546, 8, True),
        (1.5, 0.0, 2, True),
        (2.0, 0.0, 2, True),  # Exactly |z| = 2 does not escape.
        (-8.0, -8.0, 1, True),  # Large coordinates must not overflow.
        (0.0, 0.0, MAX_ITERATION, False),
        (-1.0, 0.0, MAX_ITERATION, False),
    ]
    for cx, cy, expected_count, expected_escaped in cases:
        dut.core_cx.value = q4_12(cx)
        dut.core_cy.value = q4_12(cy)
        await Timer(1, unit="ns")
        count = int(dut.core_iteration_count.value)
        escaped = bool(int(dut.core_escaped.value))
        dut._log.info("c = %.9f + %.9fi: iteration %d, escaped=%s",
                      cx, cy, count, escaped)
        assert count == expected_count
        assert escaped == expected_escaped
