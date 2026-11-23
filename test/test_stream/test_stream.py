# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0
"""Record the iteration stream of full frames, without checking it.

Renders the 800 x 480 frames listed in FRAMES, each after its D-pad and
X/B presses, and only samples uo_out for every pixel (nothing is checked
against a model). The frames are saved to mandelbrot_frames.npz in this
directory; view them with view_frames.py.

Run from the test/ directory, which uses test/Makefile and test/tb.v:

    make COCOTB_TEST_MODULES=test_stream.test_stream            # RTL
    make COCOTB_TEST_MODULES=test_stream.test_stream GATES=yes  # gate level
    python test_stream/view_frames.py

With more escape iterations than the chip's 16 (RTL only, about 4x slower
for 64), the frames go to mandelbrot_frames_mi<n>.npz instead:

    make COCOTB_TEST_MODULES=test_stream.test_stream MAX_ITERATION=64
    python test_stream/view_frames.py test_stream/mandelbrot_frames_mi64.npz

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
    MAX_ITERATION,
    PMOD_HALF_PERIOD_FAST,
    STEP,
    STEP_MAX,
    STEP_MIN,
    WIDTH,
    GamepadPmod,
    is_rtl,
    move_to,
    result_edge,
    rising_then_settle,
    signed_value,
    start_and_reset,
)

STREAM_FILE = os.environ.get(
    "STREAM_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "mandelbrot_frames.npz" if MAX_ITERATION == 16
                 else f"mandelbrot_frames_mi{MAX_ITERATION}.npz"))

# (label, dx, dy, zoom) for each frame, applied to the view of the previous
# frame: dx/dy D-pad presses (one pixel each, right/up positive), then zoom
# presses (positive: X, halve the step; negative: B, double it). Add entries
# for more frames.
FRAMES = [
    ("default", 0, 0, 0),
    # Disabled for now; uncomment to render them too.
    ("pan 50 left, 30 up", -50, 30, 0),
    ("zoom in x2", 0, 0, 2),
    ("zoom out x3", 0, 0, -3),
]


def zoomed_step(step, zoom):
    """Step after zoom X (positive) or B (negative) presses, as in the RTL."""
    for _ in range(abs(zoom)):
        if zoom > 0 and step > STEP_MIN:
            step //= 2  # Halving rounds down.
        elif zoom < 0 and step < STEP_MAX:
            step *= 2
    return step


async def zoom_by(pad, step, zoom):
    """Press X (zoom > 0) or B (zoom < 0) abs(zoom) times; return the step."""
    if zoom:
        await pad.press("x" if zoom > 0 else "b", times=abs(zoom))
    return zoomed_step(step, zoom)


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


def save(frames, centres, steps, labels):
    np.savez_compressed(
        STREAM_FILE,
        frames=np.stack(frames),           # (n, HEIGHT, WIDTH) uint8 uo_out
        centres=np.array(centres) / (1 << 28),  # (n, 2) cx, cy as floats
        steps=np.array(steps) / (1 << 28),  # (n,) distance between pixels
        labels=np.array(labels),           # (n,) what changed before a frame
        max_iteration=MAX_ITERATION,       # largest uo_out value
    )


@cocotb.test()
async def test_stream_frames(dut):
    """Render the frames in FRAMES and save the uo_out stream of each."""
    pad = GamepadPmod(dut, PMOD_HALF_PERIOD_FAST)
    await start_and_reset(dut)
    await rising_then_settle(dut)

    cx = cy = 0
    step = STEP
    frames, centres, steps, labels = [], [], [], []
    for number, (label, dx, dy, zoom) in enumerate(FRAMES, 1):
        cx, cy = await move_to(pad, cx, cy, dx, dy, step)
        step = await zoom_by(pad, step, zoom)
        if is_rtl(dut):
            # Make sure the view is the one recorded with the frame.
            top = dut.user_project
            actual = (signed_value(top.cx_q4_28, 32),
                      signed_value(top.cy_q4_28, 32),
                      signed_value(top.step, 32))
            assert actual == (cx, cy, step), (actual, (cx, cy, step))
        dut._log.info("Frame %d/%d (%s): centre %+.4f%+.4fi, step %.6f",
                      number, len(FRAMES), label, cx / (1 << 28),
                      cy / (1 << 28), step / (1 << 28))
        frames.append(await capture_frame(dut, pad))
        centres.append((cx, cy))
        steps.append(step)
        labels.append(label)
        # After every frame, so partial runs are kept.
        save(frames, centres, steps, labels)
        dut._log.info("Saved %d frame(s) to %s", len(frames), STREAM_FILE)
