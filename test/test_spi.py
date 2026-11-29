# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0
"""SPI mode tests: register access and the pixel stream.

The SPI master (spi_master.py) is bit-banged from cocotb with its own clock,
unrelated to the 50 MHz design clock, at the RP2040's fastest SPI master
clock (62.5 MHz) unless a test says otherwise. Only pins are used, so the
tests also run at gate level; internal registers are checked as well in RTL
runs.
"""

import cocotb
from cocotb.triggers import ClockCycles, FallingEdge, Timer

from spi_master import (
    CTRL,
    CX,
    CY,
    FIFO_DEPTH,
    HEIGHT_REG,
    MAX_ITER,
    NO_PIXEL,
    READ,
    RP2040_SCK_HZ,
    SPI_MISO,
    STATUS_BUSY,
    STATUS_SPI_MODE,
    STEP_REG,
    STREAM,
    WIDTH_REG,
    SpiMaster,
    be32,
    fifo_level,
    read_reg,
    read_regs,
    read_stream,
    set_mode,
    write_regs,
)
# Helpers shared with test/test.py. Only helpers are imported, so cocotb does
# not also discover and run that module's tests from here.
from test import (
    GamepadPmod,
    MAX_ITERATION,
    PMOD_HALF_PERIOD_FAST,
    STEP,
    frame_pixels,
    expected_pixel,
    is_rtl,
    signed_value,
    start_and_reset,
    wrap32,
)


async def reset_spi(dut, mode=0, sck_hz=RP2040_SCK_HZ):
    """Reset in SPI mode and return the master."""
    await start_and_reset(dut)
    set_mode(dut, True)
    spi = SpiMaster(dut, sck_hz, mode)
    await ClockCycles(dut.clk, 3)  # Mode synchronizer.
    return spi


RESET_REGS = [0, 0, STEP, MAX_ITERATION, 800, 480, STATUS_SPI_MODE]


def u32(value):
    return value & 0xFFFFFFFF


def check_internal(dut, cx, cy, step, max_iter, width, height):
    if not is_rtl(dut):
        return
    top = dut.user_project
    actual = (signed_value(top.cx_q4_28, 32), signed_value(top.cy_q4_28, 32),
              signed_value(top.step, 32), int(top.max_iter.value),
              int(top.width.value), int(top.height.value))
    expected = (wrap32(cx), wrap32(cy), wrap32(step), max_iter, width, height)
    assert actual == expected, (actual, expected)


# @cocotb.test()  # Disabled.
# @cocotb.parametrize(
#     (("mode", "sck_hz"),
#      [(0, RP2040_SCK_HZ), (3, RP2040_SCK_HZ),
#       (0, 66.5e6),   # RP2040 at 133 MHz.
#       (3, 90e6),     # Near the clk > SCK / 2 limit of the CDC.
#       (3, 1e6)]))
async def test_spi_registers(dut, mode, sck_hz):
    """Every register reads and writes over SPI, singly and in bursts."""
    spi = await reset_spi(dut, mode, sck_hz)

    # MISO is only driven while CS_N is low.
    assert int(dut.uio_oe.value) == 0
    spi.select(True)
    await Timer(1, unit="ns")
    assert int(dut.uio_oe.value) == 1 << SPI_MISO
    spi.select(False)
    await Timer(1, unit="ns")
    assert int(dut.uio_oe.value) == 0

    # Reset values, one at a time and as one burst.
    for addr, expected in enumerate(RESET_REGS):
        assert await read_reg(spi, addr) == expected, addr
    assert await read_regs(spi, CX, 7) == RESET_REGS

    # Single writes, each read back.
    values = {CX: -0x12345678, CY: 0x7EDCBA98, STEP_REG: 0x00ABCDEF,
              MAX_ITER: 40000, WIDTH_REG: 640, HEIGHT_REG: 360}
    for addr, value in values.items():
        await write_regs(spi, addr, value)
        assert await read_reg(spi, addr) == u32(value), addr
    check_internal(dut, values[CX], values[CY], values[STEP_REG], 40000, 640,
                   360)

    # A burst write of all six, then a burst read.
    burst = [0x0F00F00F, -1, 0x40000000, 77, 1023, 511]
    await write_regs(spi, CX, *burst)
    assert await read_regs(spi, CX, 6) == [u32(v) for v in burst]
    check_internal(dut, *burst)
    # A burst starting part way, back-to-back with the minimum CS_N gap.
    await write_regs(spi, MAX_ITER, 9, 32, 16)
    await write_regs(spi, CY, 0x11111111)
    assert await read_regs(spi, CY, 5) == [0x11111111, 0x40000000, 9, 32, 16]

    # Fields are truncated to their width; max_iter keeps 1..0xFFFE so a
    # pixel can never read as the 0xFFFF "no pixel" filler.
    for value, expected in [(0, 1), (0xFFFF, 0xFFFE), (0xFFFE, 0xFFFE),
                            (1, 1), (255, 255), (0x12345, 0x2345),
                            (0x10000, 1), (0xFFFFFFFF, 0xFFFE)]:
        await write_regs(spi, MAX_ITER, value)
        assert await read_reg(spi, MAX_ITER) == expected, value
    await write_regs(spi, WIDTH_REG, 0xFFFFFC01, 0xFFFFFE02)
    assert await read_regs(spi, WIDTH_REG, 2) == [0x001, 0x002]

    # A zero width or height (also after truncation) stores 1, so the scan
    # never compares against 0 - 1.
    for value in [0, 0x400, 0xFFFFFC00]:
        await write_regs(spi, WIDTH_REG, value, value & ~0x200)
        assert await read_regs(spi, WIDTH_REG, 2) == [1, 1], hex(value)
    await write_regs(spi, WIDTH_REG, 1023, 511)
    assert await read_regs(spi, WIDTH_REG, 2) == [1023, 511]

    # step is clamped to the gamepad's range 1 .. 2^30.
    for value, expected in [(0, 1), (-1, 1), (-0x80000000, 1),
                            (-STEP, 1), (1, 1), (2, 2), (STEP, STEP),
                            (0x3FFFFFFF, 0x3FFFFFFF),
                            (0x40000000, 0x40000000),
                            (0x40000001, 0x40000000),
                            (0x7FFFFFFF, 0x40000000)]:
        await write_regs(spi, STEP_REG, value)
        assert await read_reg(spi, STEP_REG) == expected, hex(u32(value))

    # The stream address is read only, and a burst read that reaches it
    # continues as a stream (no frame: only 0xFFFF filler).
    await write_regs(spi, STREAM, 0x12345678)
    assert await read_regs(spi, CTRL, 2) == [STATUS_SPI_MODE, 0xFFFFFFFF]
    assert await read_stream(spi, 5) == [NO_PIXEL] * 5

    # Reset restores the defaults.
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 2)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 3)
    assert await read_regs(spi, CX, 7) == RESET_REGS


# @cocotb.test()  # Disabled.
async def test_spi_mode_select(dut):
    """Gamepad mode: SPI writes ignored. SPI mode: gamepad ignored.

    Reads (registers and the stream) work in both modes.
    """
    await start_and_reset(dut)
    spi = SpiMaster(dut)
    pad = GamepadPmod(dut, PMOD_HALF_PERIOD_FAST)

    # Gamepad mode: the gamepad moves the view; SPI writes are ignored, but
    # the registers read back over SPI (MISO is driven while CS_N is low).
    await pad.press("right", times=3)
    await pad.press("x")
    await pad.press("a")
    step = STEP // 2
    await spi.transfer([CX] + be32(0x5555) + be32(0x6666))
    await spi.transfer([CTRL] + be32(1))
    await ClockCycles(dut.clk, 1000)
    expected = [3 * STEP, 0, step, 32, 800, 480, 0]
    assert await read_regs(spi, CX, 7) == expected  # Not busy: no start.
    assert await read_stream(spi, 3) == [NO_PIXEL] * 3
    assert int(dut.uo_out.value) == 0  # The dedicated outputs are unused.
    if is_rtl(dut):
        assert int(dut.user_project.state.value) == 0  # IDLE

    # SPI mode: the view chosen with the gamepad reads back, writes work and
    # gamepad presses are ignored.
    set_mode(dut, True)
    await ClockCycles(dut.clk, 3)
    expected[CTRL] = STATUS_SPI_MODE
    assert await read_regs(spi, CX, 7) == expected
    await write_regs(spi, CY, -STEP)
    expected[CY] = u32(-STEP)
    await pad.press("up", "left", "b", "y", "start")
    assert await read_regs(spi, CX, 7) == expected

    # Back to gamepad mode: the gamepad works again from the SPI-set view.
    set_mode(dut, False)
    await ClockCycles(dut.clk, 3)
    await pad.press("up")
    await pad.press("right")
    expected[CX] = 3 * STEP + step
    expected[CY] = u32(-STEP + step)
    expected[CTRL] = 0
    assert await read_regs(spi, CX, 7) == expected


async def configure(spi, cx, cy, step, max_iter, width, height):
    await write_regs(spi, CX, cx, cy, step, max_iter, width, height)


async def collect_by_level(dut, spi, count, timeout_cycles):
    """Read count pixels, asking the status register how many are ready."""
    pixels = []
    for _ in range(timeout_cycles // 50):
        if len(pixels) == count:
            break
        ready = fifo_level(await read_reg(spi, CTRL))
        assert ready <= FIFO_DEPTH
        if ready:
            got = await read_stream(spi, ready)
            assert NO_PIXEL not in got, got
            pixels += got
        else:
            await ClockCycles(dut.clk, 50)
    return pixels


async def collect_by_filler(dut, spi, count, chunk, timeout_cycles):
    """Read count pixels in fixed-size stream reads, dropping the filler."""
    pixels = []
    for _ in range(timeout_cycles // 50):
        if len(pixels) >= count:
            break
        pixels += [p for p in await read_stream(spi, chunk) if p != NO_PIXEL]
        await ClockCycles(dut.clk, 50)
    return pixels


def frame_cycles(width, height, max_iter):
    return (height // 2 + 1 + height * (width // 2 + 2) +
            width * height * (4 * max_iter + 1))


# @cocotb.test()  # Disabled.
# @cocotb.parametrize(mode=[0, 3])
async def test_spi_stream(dut, mode):
    """Frames streamed over SPI match the model; a slow reader loses nothing."""
    spi = await reset_spi(dut, mode)

    # -1.25 + 0.2i, step about 0.02, 32 iterations, 16 x 8 pixels.
    cx, cy = -335544320, 53687091
    step, max_iter, width, height = STEP * 4, 32, 16, 8
    await configure(spi, cx, cy, step, max_iter, width, height)
    expected = [expected_pixel(x, y, max_iter)
                for x, y in frame_pixels(cx, cy, width, height, step)]
    assert len(set(expected)) > 10  # Not a flat frame.
    timeout = 2 * frame_cycles(width, height, max_iter)

    # Nothing is streamed before a start.
    await ClockCycles(dut.clk, 500)
    assert await read_stream(spi, 4) == [NO_PIXEL] * 4

    # Start, then read nothing for a while: the FIFO fills and the frame
    # waits for the reader instead of dropping pixels.
    await write_regs(spi, CTRL, 1)
    await ClockCycles(dut.clk, 30 * (4 * max_iter + 1))
    status = await read_reg(spi, CTRL)
    assert status & STATUS_BUSY
    assert fifo_level(status) == FIFO_DEPTH, hex(status)
    if is_rtl(dut):
        assert int(dut.user_project.core_busy.value) == 0  # Stalled.
    # A read that ends part way through a pixel: the first pixel is sent
    # completely, then only the high byte of the second. The next stream
    # read sends the second pixel again in full.
    received = await spi.transfer([READ | STREAM, 0, 0, 0, 0])
    assert received[:2] == [0, 0]
    assert (received[2] << 8) | received[3] == expected[0]
    assert received[4] == expected[1] >> 8
    assert fifo_level(await read_reg(spi, CTRL)) == FIFO_DEPTH - 1
    pixels = [expected[0]]
    pixels += await collect_by_level(dut, spi, len(expected) - 1, timeout)
    assert pixels == expected

    # The frame is over: not busy, nothing left, filler only.
    await ClockCycles(dut.clk, 10)
    assert await read_reg(spi, CTRL) == STATUS_SPI_MODE
    assert await read_stream(spi, 3) == [NO_PIXEL] * 3

    # Same frame again, read with fixed-size reads and the filler dropped.
    await write_regs(spi, CTRL, 1)
    pixels = await collect_by_filler(dut, spi, len(expected), 12, timeout)
    assert pixels == expected

    # A different view (64 iterations, moved, odd width).
    cx, cy, max_iter, width, height = cx + 5 * step, cy - 3 * step, 64, 9, 3
    await configure(spi, cx, cy, step, max_iter, width, height)
    await write_regs(spi, CTRL, 1)
    expected = [expected_pixel(x, y, max_iter)
                for x, y in frame_pixels(cx, cy, width, height, step)]
    pixels = await collect_by_level(
        dut, spi, len(expected), 2 * frame_cycles(width, height, max_iter))
    assert pixels == expected
    dut._log.info("64 iterations: %s", expected)

    # A column at -0.75 + 0.009i .. 0.018i (near the neck) with 1000
    # iterations: pixels above 255 use both bytes.
    cx, cy, step, max_iter, width, height = (-201326592, 4026532, 805306,
                                             1000, 1, 4)
    await configure(spi, cx, cy, step, max_iter, width, height)
    await write_regs(spi, CTRL, 1)
    expected = [expected_pixel(x, y, max_iter)
                for x, y in frame_pixels(cx, cy, width, height, step)]
    assert any(v > 255 for v in expected), expected
    pixels = await collect_by_level(
        dut, spi, len(expected), 2 * frame_cycles(width, height, max_iter))
    assert pixels == expected
    dut._log.info("1000 iterations: %s", expected)


# @cocotb.test()  # Disabled.
async def test_spi_param_limits(dut):
    """Zero sizes render one pixel; a clamped step; frames wrap at +/-8."""
    spi = await reset_spi(dut)
    max_iter = 16

    # Width and height 0 store 1: a single pixel at the centre.
    cx, cy = -201326592, 26843546
    await configure(spi, cx, cy, STEP, max_iter, 0, 0)
    assert await read_regs(spi, WIDTH_REG, 2) == [1, 1]
    await write_regs(spi, CTRL, 1)
    expected = [expected_pixel(cx, cy, max_iter)]
    pixels = await collect_by_level(
        dut, spi, 1, 2 * frame_cycles(1, 1, max_iter))
    assert pixels == expected
    await ClockCycles(dut.clk, 100)
    assert await read_reg(spi, CTRL) == STATUS_SPI_MODE  # Done, nothing left.
    assert await read_stream(spi, 2) == [NO_PIXEL] * 2

    # A step written as 0x7FFFFFFF is clamped to 2^30 (4.0). With centre
    # -0.5 - 0.25i the 4 x 4 frame starts at -8.5 - 8.25i, which wraps to
    # 7.5 + 7.75i, and still passes through -0.5 - 0.25i (in the set).
    cx, cy, width, height = -(1 << 27), -(1 << 26), 4, 4
    await configure(spi, cx, cy, 0x7FFFFFFF, max_iter, width, height)
    assert await read_reg(spi, STEP_REG) == 1 << 30
    await write_regs(spi, CTRL, 1)
    coords = frame_pixels(cx, cy, width, height, 1 << 30)
    assert coords[0] == (15 << 27, 31 << 26), coords[0]
    expected = [expected_pixel(x, y, max_iter) for x, y in coords]
    assert 0 in expected and expected[0] == 1, expected
    pixels = await collect_by_level(
        dut, spi, len(expected), 2 * frame_cycles(width, height, max_iter))
    assert pixels == expected


# @cocotb.test()  # Disabled.
async def test_spi_restart_and_stop(dut):
    """A start mid-frame streams only the new frame; a stop ends it."""
    spi = await reset_spi(dut)
    cx, cy, step, width, height = -201326592, 26843546, STEP // 8, 8, 4

    # Frame A: 254 iterations, so each pixel takes over 1000 cycles.
    await configure(spi, cx, cy, step, 254, width, height)
    await write_regs(spi, CTRL, 1)
    await ClockCycles(dut.clk, 2 * 1017 + 300)  # Third pixel part way.
    assert fifo_level(await read_reg(spi, CTRL)) == 2
    if is_rtl(dut):
        assert int(dut.user_project.core_busy.value) == 1

    # Frame B with 16 iterations and a new centre, while A's pixel still runs:
    # neither A's queued pixels nor the one finishing later are streamed.
    cx += 3 * step
    await write_regs(spi, CX, cx)
    await write_regs(spi, MAX_ITER, 16)
    await write_regs(spi, CTRL, 1)
    expected = [expected_pixel(x, y, 16)
                for x, y in frame_pixels(cx, cy, width, height, step)]
    assert expected != [expected_pixel(x, y, 254)
                        for x, y in frame_pixels(cx, cy, width, height, step)]
    pixels = await collect_by_level(dut, spi, len(expected), 20000)
    assert pixels == expected

    # Start again part way through B, with no change: B from its first pixel.
    await write_regs(spi, CTRL, 1)
    await ClockCycles(dut.clk, 600)
    first = await read_stream(spi, 3)
    await write_regs(spi, CTRL, 1)
    assert first == expected[:3]
    pixels = await collect_by_level(dut, spi, len(expected), 20000)
    assert pixels == expected

    # Stop part way: no more pixels start, busy clears once the running one
    # is done, and what was streamed is the start of the frame.
    await write_regs(spi, CTRL, 1)
    await ClockCycles(dut.clk, 500)
    await write_regs(spi, CTRL, 0)
    await ClockCycles(dut.clk, 100)
    status = await read_reg(spi, CTRL)
    assert not status & STATUS_BUSY, hex(status)
    got = await read_stream(spi, fifo_level(status) + 2)
    assert got[-2:] == [NO_PIXEL] * 2
    got = got[:-2]
    assert 0 < len(got) < len(expected)
    assert got == expected[:len(got)]
    await ClockCycles(dut.clk, 500)
    assert await read_reg(spi, CTRL) == STATUS_SPI_MODE

    # A register write also stops a frame.
    await write_regs(spi, CTRL, 1)
    await ClockCycles(dut.clk, 200)
    await write_regs(spi, HEIGHT_REG, height)
    await ClockCycles(dut.clk, 100)
    assert not await read_reg(spi, CTRL) & STATUS_BUSY


class EdgeCounter:
    """Counts clock cycles in which cond(dut.user_project) holds (RTL only).

    Sampled at the falling edge, when the cycle's values have settled; the
    signals used are synchronous, so they hold until the next rising edge.
    """

    def __init__(self, dut, cond):
        self.hits = 0
        self._task = None
        if is_rtl(dut):
            self._task = cocotb.start_soon(self._run(dut, cond))

    async def _run(self, dut, cond):
        top = dut.user_project
        while True:
            await FallingEdge(dut.clk)
            if cond(top):
                self.hits += 1

    def stop(self):
        if self._task is not None:
            self._task.cancel()


def bit(handle):
    return int(handle.value) == 1


# @cocotb.test()  # Disabled.
async def test_spi_restart_between_pixels(dut):
    """A start in a cycle where the core is idle mid-frame (the cycle a pixel
    finishes) launches no pixel of the old frame into the new stream.

    The start is swept over many SCK/clock phases so that some land in that
    cycle. With max_iter 3 a pixel takes 13 cycles, so about one start in 13
    does; the sweep spans one pixel. max_iter 3 also keeps the FIFO from
    filling (no room, so no window) during the ~32-cycle restart write. A
    stale pixel would show up as one pixel too many.
    """
    spi = await reset_spi(dut)
    cx, cy, step, max_iter, width, height = -201326592, 26843546, STEP, 3, 8, 2
    await configure(spi, cx, cy, step, max_iter, width, height)
    expected = [expected_pixel(x, y, max_iter)
                for x, y in frame_pixels(cx, cy, width, height, step)]

    # The window: a start while RENDER has the core idle and FIFO room, which
    # is when core_start would fire without the start/stop gating.
    window = EdgeCounter(dut, lambda t: (
        bit(t.frame_start) and int(t.state.value) == 2 and
        not bit(t.core_busy) and bit(t.fifo_room)))

    for offset_ns in range(0, 280, 7):
        await write_regs(spi, CTRL, 1)
        if offset_ns:
            await Timer(offset_ns, unit="ns")
        await write_regs(spi, CTRL, 1)  # The restart under test.
        pixels = await collect_by_level(dut, spi, len(expected), 2000)
        assert pixels == expected, f"offset {offset_ns} ns"
        await ClockCycles(dut.clk, 30)
        status = await read_reg(spi, CTRL)
        assert status == STATUS_SPI_MODE, f"offset {offset_ns} ns: {status:#x}"

    window.stop()
    if is_rtl(dut):
        dut._log.info("restarts in the window: %d", window.hits)
        assert window.hits > 0, "no restart landed in the window"


# @cocotb.test()  # Disabled.
async def test_spi_busy_covers_last_pixel(dut):
    """busy stays high until the last pixel is counted in the FIFO level.

    A status read is swept across the end of a short frame (fewer pixels than
    the FIFO holds, never read). Whenever it reports not busy, every pixel of
    the frame must already be counted.
    """
    spi = await reset_spi(dut)
    cx, cy, step, max_iter, width, height = -201326592, 26843546, STEP, 1, 4, 1
    await configure(spi, cx, cy, step, max_iter, width, height)
    count = width * height
    assert count <= FIFO_DEPTH

    # The window: a status read sampled in the last pixel's done cycle, when
    # the frame has ended and the core is idle but fifo_count is one short.
    window = EdgeCounter(dut, lambda t: (
        bit(t.spi_rd) and int(t.spi_req_addr.value) == CTRL and
        bit(t.core_done) and int(t.state.value) == 0 and
        not bit(t.drop_pixel)))

    idle_reads = 0
    for offset_ns in range(0, 1400, 7):
        await write_regs(spi, CTRL, 1)
        if offset_ns:
            await Timer(offset_ns, unit="ns")
        status = await read_reg(spi, CTRL)
        if not status & STATUS_BUSY:
            idle_reads += 1
            assert fifo_level(status) == count, (
                f"offset {offset_ns} ns: not busy with {fifo_level(status)} "
                f"of {count} pixels counted")

    window.stop()
    assert idle_reads > 0  # The sweep reaches past the end of the frame.
    if is_rtl(dut):
        dut._log.info("status reads in the window: %d", window.hits)
        assert window.hits > 0, "no status read landed in the window"
