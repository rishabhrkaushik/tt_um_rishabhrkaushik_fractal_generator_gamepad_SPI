# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0
"""Record the iteration stream of full frames, without checking it.

Renders the 800 x 480 frames listed in FRAMES, each after its reset, D-pad,
X/B (step) and A/Y (escape iterations) presses, and only samples uo_out for
every pixel (nothing is checked against a model). The frames are saved to
mandelbrot_frames.npz in this directory; view them with view_frames.py.

Run from the test/ directory, which uses test/Makefile and test/tb.v:

    make COCOTB_TEST_MODULES=test_stream.test_stream            # RTL
    make COCOTB_TEST_MODULES=test_stream.test_stream GATES=yes  # gate level
    python test_stream/view_frames.py

A frame takes about 4 * iterations + 1 cycles per pixel, so a 64-iteration
frame takes about 4 times as long as a 16-iteration one.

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
    HEIGHT,
    ITER_MAX,
    ITER_MIN,
    MAX_ITERATION,
    PMOD_HALF_PERIOD_FAST,
    STEP,
    STEP_MAX,
    STEP_MIN,
    WIDTH,
    GamepadPmod,
    cycles_per_result,
    first_result_edges,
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
                 "mandelbrot_frames.npz"))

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


def presses_to(target, step, start=0.0):
    """D-pad presses that move a centre from start to nearest target, with
    one step (Q4.28) per press."""
    return round((target - start) * (1 << 28) / step)


# (label, reset, dx, dy, zoom, iterations) for each frame. Each frame starts
# from the state of the previous one; reset first, then zoom, iterations and
# the pan, so the pan moves by the new step:
#   reset       pulse rst_n first: centre 0 + 0i, default step, 16 iterations
#   dx, dy      D-pad presses (one pixel each, right/up positive)
#   zoom        positive: X presses (halve the step); negative: B (double it)
#   iterations  positive: A presses (double max_iter); negative: Y (halve it)
# Add entries for more frames.
STEP_ZOOM_4 = zoomed_step(STEP, 4)  # Step after 4 X presses from reset.
FRAMES = [
    # ("default", False, 0, 0, 0, 0),
    # ("pan 50 left, 30 up", False, -50, 30, 0, 0),
    # ("zoom in x2", False, 0, 0, 2, 0),
    # ("zoom out x3", False, 0, 0, -3, 0),
    # # Halving rounded the step off, so only a reset gets the default view
    # # back.
    # ("64 iterations, default view", True, 0, 0, 0, 2),
    # 4 X presses (step / 16), 3 A presses (16 -> 128 iterations), then pan
    # to the nearest point to -0.01292524 + 0.685001634i reachable in steps
    # of the zoomed step. About 1 hour of simulation: 513 cycles per pixel.
    ("128 iterations, zoom in x4, -0.0129 + 0.6850i", True,
     presses_to(-0.01292524, STEP_ZOOM_4),
     presses_to(0.685001634, STEP_ZOOM_4), 4, 3),
    # Reset view (0 + 0i, step 0.005) with 3 A presses (128 iterations).
    # Also about 1 hour.
    ("128 iterations, default view", True, 0, 0, 0, 3),
]


def changed_iterations(max_iter, presses):
    """max_iter after A (positive) or Y (negative) presses, as in the RTL."""
    for _ in range(abs(presses)):
        if presses > 0 and max_iter < ITER_MAX:
            max_iter *= 2
        elif presses < 0 and max_iter > ITER_MIN:
            max_iter //= 2
    return max_iter


async def change_iterations(pad, max_iter, presses):
    """Press A (presses > 0) or Y (< 0) abs(presses) times; return max_iter."""
    if presses:
        await pad.press("a" if presses > 0 else "y", times=abs(presses))
    return changed_iterations(max_iter, presses)


async def reset(dut):
    dut.rst_n.value = 0
    await rising_then_settle(dut)
    dut.rst_n.value = 1
    await rising_then_settle(dut)


async def capture_frame(dut, pad, max_iter):
    """Press Start and return uo_out for every pixel as a HEIGHT x WIDTH array.

    max_iter is the design's current escape iterations, which set the timing.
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
        assert edges == first_result_edges(max_iter), edges

    stream = np.zeros(WIDTH * HEIGHT, dtype=np.uint8)
    for index in range(WIDTH * HEIGHT):
        # Middle of the edges this result is held on uo_out.
        target = (result_edge(index, max_iter)
                  + cycles_per_result(max_iter) // 2)
        await Timer((target - edges) * CLOCK_PERIOD_NS, unit="ns")
        edges = target
        stream[index] = int(dut.uo_out.value)
        if index % (WIDTH * 48) == WIDTH * 48 - 1:
            dut._log.info("  rows 0..%d captured", index // WIDTH)

    await pad.send(())  # Release Start.
    return stream.reshape(HEIGHT, WIDTH)


def save(frames, centres, steps, labels, iterations):
    np.savez_compressed(
        STREAM_FILE,
        frames=np.stack(frames),           # (n, HEIGHT, WIDTH) uint8 uo_out
        centres=np.array(centres) / (1 << 28),  # (n, 2) cx, cy as floats
        steps=np.array(steps) / (1 << 28),  # (n,) distance between pixels
        labels=np.array(labels),           # (n,) what changed before a frame
        max_iterations=np.array(iterations),  # (n,) escape iterations
    )


@cocotb.test()
async def test_stream_frames(dut):
    """Render the frames in FRAMES and save the uo_out stream of each."""
    pad = GamepadPmod(dut, PMOD_HALF_PERIOD_FAST)
    await start_and_reset(dut)
    await rising_then_settle(dut)

    cx = cy = 0
    step = STEP
    max_iter = MAX_ITERATION
    frames, centres, steps, labels, iterations = [], [], [], [], []
    for number, (label, do_reset, dx, dy, zoom, iter_presses) in enumerate(
            FRAMES, 1):
        if do_reset:
            await reset(dut)
            cx = cy = 0
            step = STEP
            max_iter = MAX_ITERATION
        step = await zoom_by(pad, step, zoom)
        max_iter = await change_iterations(pad, max_iter, iter_presses)
        cx, cy = await move_to(pad, cx, cy, dx, dy, step)
        if is_rtl(dut):
            # Make sure the view is the one recorded with the frame.
            top = dut.user_project
            actual = (signed_value(top.cx_q4_28, 32),
                      signed_value(top.cy_q4_28, 32),
                      signed_value(top.step, 32), int(top.max_iter.value))
            assert actual == (cx, cy, step, max_iter), (
                actual, (cx, cy, step, max_iter))
        dut._log.info("Frame %d/%d (%s): centre %+.4f%+.4fi, step %.6f, "
                      "%d iterations", number, len(FRAMES), label,
                      cx / (1 << 28), cy / (1 << 28), step / (1 << 28),
                      max_iter)
        frames.append(await capture_frame(dut, pad, max_iter))
        centres.append((cx, cy))
        steps.append(step)
        labels.append(label)
        iterations.append(max_iter)
        # After every frame, so partial runs are kept.
        save(frames, centres, steps, labels, iterations)
        dut._log.info("Saved %d frame(s) to %s", len(frames), STREAM_FILE)
