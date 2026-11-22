# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0
"""Record the iteration stream of full frames, without checking it.

Runs the same sequence as test.test_full_frames (reset, render 800 x 480 at
0 + 0i, move 5 left and 3 down, render again), but only samples uo_out for
every pixel and saves the frames to mandelbrot_frames.npz in this directory.
View them with view_frames.py.

Run from the test/ directory, which uses test/Makefile and test/tb.v:

    make COCOTB_TEST_MODULES=test_stream.test_stream            # RTL
    make COCOTB_TEST_MODULES=test_stream.test_stream GATES=yes  # gate level
    python test_stream/view_frames.py

Set STREAM_FILE to save somewhere else.
"""

import os

import cocotb
import numpy as np
from cocotb.triggers import FallingEdge, Timer

# Helpers shared with the checking test, test/test.py (the simulator runs in
# test/, which is on the module path). Only helpers are imported, so cocotb
# does not also discover and run test_full_frames from this module.
from test import (
    CLOCK_PERIOD_NS,
    CYCLES_PER_RESULT,
    FIRST_RESULT_EDGES,
    HEIGHT,
    PMOD_HALF_PERIOD_FAST,
    STEP,
    WIDTH,
    GamepadPmod,
    is_rtl,
    move_to,
    result_edge,
    rising_then_settle,
    start_and_reset,
)

STREAM_FILE = os.environ.get(
    "STREAM_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "mandelbrot_frames.npz"))

# (dx, dy) D-pad presses before each frame, from the centre of the previous
# frame. Same frames as test_full_frames; add entries for more frames.
MOVES = [(0, 0), (-5, -3)]


async def capture_frame(dut, pad):
    """Press Start and return uo_out for every pixel as a HEIGHT x WIDTH array.

    Row 0 is the lowest imaginary value; x increases along a row.
    """
    await pad.send({"start"})
    # send() returns just after a rising edge; call that edge 0 and sit on
    # falling edges from here on, "edges" rising edges after edge 0.
    await FallingEdge(dut.clk)
    edges = 0
    if is_rtl(dut):
        # The sampling below relies on this timing, so make sure it holds.
        while not int(dut.user_project.core_done.value):
            await rising_then_settle(dut)
            edges += 1
        await rising_then_settle(dut)
        edges += 1
        assert edges == FIRST_RESULT_EDGES, edges

    stream = np.zeros(WIDTH * HEIGHT, dtype=np.uint8)
    for index in range(WIDTH * HEIGHT):
        # Middle of the edges this result is held on uo_out.
        target = result_edge(index) + CYCLES_PER_RESULT // 2
        await Timer((target - edges) * CLOCK_PERIOD_NS, unit="ns")
        edges = target
        stream[index] = int(dut.uo_out.value)
        if index % (WIDTH * 48) == WIDTH * 48 - 1:
            dut._log.info("  rows 0..%d captured", index // WIDTH)

    await pad.send(())  # Release Start.
    return stream.reshape(HEIGHT, WIDTH)


def save(frames, centres):
    np.savez_compressed(
        STREAM_FILE,
        frames=np.stack(frames),           # (n, HEIGHT, WIDTH) uint8 uo_out
        centres=np.array(centres) / (1 << 28),  # (n, 2) cx, cy as floats
        step=STEP / (1 << 28),             # distance between pixels
    )


@cocotb.test()
async def test_stream_frames(dut):
    """Render the frames in MOVES and save the uo_out stream of each."""
    pad = GamepadPmod(dut, PMOD_HALF_PERIOD_FAST)
    await start_and_reset(dut)
    await rising_then_settle(dut)

    cx = cy = 0
    frames, centres = [], []
    for number, (dx, dy) in enumerate(MOVES, 1):
        cx, cy = await move_to(pad, cx, cy, dx, dy)
        dut._log.info("Frame %d/%d, centre %+.4f%+.4fi", number, len(MOVES),
                      cx / (1 << 28), cy / (1 << 28))
        frames.append(await capture_frame(dut, pad))
        centres.append((cx, cy))
        save(frames, centres)  # After every frame, so partial runs are kept.
        dut._log.info("Saved %d frame(s) to %s", len(frames), STREAM_FILE)
