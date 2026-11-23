# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0
"""SPI mode tests: register access and the pixel stream.

The SPI master below is bit-banged from cocotb with its own clock, unrelated
to the 50 MHz design clock, at the RP2040's fastest SPI master clock
(62.5 MHz) unless a test says otherwise. Only pins are used, so the tests also
run at gate level; internal registers are checked as well in RTL runs.
"""

import cocotb
from cocotb.triggers import ClockCycles, Timer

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

# uio pins (Pmod SPI pinout) and the mode select on ui_in.
SPI_CS_N = 0
SPI_MOSI = 1
SPI_MISO = 2
SPI_SCK = 3
SPI_MODE = 7

RP2040_SCK_HZ = 62.5e6  # clk_peri / 2 at the default 125 MHz.

# Register addresses.
CX, CY, STEP_REG, MAX_ITER, WIDTH_REG, HEIGHT_REG, CTRL, STREAM = range(8)
READ = 0x80
NO_PIXEL = 0xFF
FIFO_DEPTH = 8

# Status register (CTRL read).
STATUS_BUSY = 1 << 0
STATUS_SPI_MODE = 1 << 1


def fifo_level(status):
    return (status >> 8) & 0xF


class SpiMaster:
    """Bit-banged SPI master on uio_in/uio_out, mode 0 or mode 3."""

    def __init__(self, dut, sck_hz=RP2040_SCK_HZ, mode=0):
        assert mode in (0, 3)
        self.dut = dut
        self.half_ps = round(1e12 / sck_hz / 2)
        self.cpol = 1 if mode == 3 else 0
        # Pin values are kept here: a write to uio_in only shows up when read
        # back after the simulator has applied it, so read-modify-write of
        # the signal within one time step would lose earlier changes.
        self.pins = 0
        self._drive(cs_n=1, sck=self.cpol, mosi=0)
        self.expect_miso = True  # False in gamepad mode: MISO stays off.

    def _drive(self, **bits):
        for name, pin in (("cs_n", SPI_CS_N), ("sck", SPI_SCK),
                          ("mosi", SPI_MOSI)):
            if name in bits:
                self.pins = (self.pins & ~(1 << pin)) | (bits[name] << pin)
        self.dut.uio_in.value = self.pins

    def select(self, selected):
        """Drive CS_N without clocking."""
        self._drive(cs_n=int(not selected))

    def _miso(self):
        oe = (int(self.dut.uio_oe.value) >> SPI_MISO) & 1
        if not self.expect_miso:
            assert not oe, "MISO driven in gamepad mode"
            return 0
        assert oe, "MISO not driven while CS_N is low"
        return (int(self.dut.uio_out.value) >> SPI_MISO) & 1

    async def _half(self):
        await Timer(self.half_ps, unit="ps")

    async def transfer(self, data):
        """One transaction: CS_N low, exchange the bytes, CS_N high."""
        received = []
        self._drive(cs_n=0)
        await self._half()
        for byte in data:
            value = 0
            for i in range(7, -1, -1):
                bit = (byte >> i) & 1
                if self.cpol == 0:
                    # Data changes while SCK is low; sampled on the rise.
                    self._drive(mosi=bit)
                    await self._half()
                    value = (value << 1) | self._miso()
                    self._drive(sck=1)
                    await self._half()
                    self._drive(sck=0)
                else:
                    # Data changes on the fall; sampled on the rise.
                    self._drive(sck=0, mosi=bit)
                    await self._half()
                    value = (value << 1) | self._miso()
                    self._drive(sck=1)
                    await self._half()
            received.append(value)
        await self._half()
        self._drive(cs_n=1, mosi=0)
        await self._half()  # Minimum CS_N high time.
        return received


def be32(value):
    return list((value & 0xFFFFFFFF).to_bytes(4, "big"))


async def write_regs(spi, addr, *values):
    """Write consecutive registers from addr in one burst."""
    data = [addr]
    for value in values:
        data += be32(value)
    received = await spi.transfer(data)
    assert received == [0] * len(data), received


async def read_regs(spi, addr, count=1):
    """Read count consecutive registers from addr in one burst."""
    received = await spi.transfer([READ | addr, 0] + [0] * (4 * count))
    assert received[:2] == [0, 0], received[:2]
    return [int.from_bytes(bytes(received[2 + 4 * i:6 + 4 * i]), "big")
            for i in range(count)]


async def read_reg(spi, addr):
    return (await read_regs(spi, addr))[0]


async def read_stream(spi, count):
    received = await spi.transfer([READ | STREAM, 0] + [0] * count)
    assert received[:2] == [0, 0], received[:2]
    return received[2:]


def set_mode(dut, spi_mode):
    value = int(dut.ui_in.value) & ~(1 << SPI_MODE)
    dut.ui_in.value = value | (int(spi_mode) << SPI_MODE)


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


@cocotb.test()
@cocotb.parametrize(
    (("mode", "sck_hz"),
     [(0, RP2040_SCK_HZ), (3, RP2040_SCK_HZ),
      (0, 66.5e6),   # RP2040 at 133 MHz.
      (3, 90e6),     # Near the clk > SCK / 2 limit of the CDC.
      (3, 1e6)]))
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
              MAX_ITER: 200, WIDTH_REG: 640, HEIGHT_REG: 360}
    for addr, value in values.items():
        await write_regs(spi, addr, value)
        assert await read_reg(spi, addr) == u32(value), addr
    check_internal(dut, values[CX], values[CY], values[STEP_REG], 200, 640,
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

    # Fields are truncated to their width; max_iter keeps 1..254 so a pixel
    # can never read as the 0xFF "no pixel" filler.
    for value, expected in [(0, 1), (255, 254), (254, 254), (1, 1),
                            (0x1234, 0x34), (0x100, 1)]:
        await write_regs(spi, MAX_ITER, value)
        assert await read_reg(spi, MAX_ITER) == expected, value
    await write_regs(spi, WIDTH_REG, 0xFFFFFC01, 0xFFFFFE02)
    assert await read_regs(spi, WIDTH_REG, 2) == [0x001, 0x002]

    # The stream address is read only, and a burst read that reaches it
    # continues as a stream (no frame: only 0xFF filler).
    await write_regs(spi, STREAM, 0x12345678)
    assert await read_regs(spi, CTRL, 2) == [STATUS_SPI_MODE, 0xFFFFFFFF]
    assert await read_stream(spi, 5) == [NO_PIXEL] * 5

    # Reset restores the defaults.
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 2)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 3)
    assert await read_regs(spi, CX, 7) == RESET_REGS


@cocotb.test()
async def test_spi_mode_select(dut):
    """Gamepad mode: SPI inactive. SPI mode: gamepad ignored."""
    await start_and_reset(dut)
    spi = SpiMaster(dut)
    pad = GamepadPmod(dut, PMOD_HALF_PERIOD_FAST)

    # Gamepad mode: the gamepad moves the view; SPI writes are ignored and
    # MISO is never driven (the master checks that on every bit).
    await pad.press("right", times=3)
    await pad.press("x")
    await pad.press("a")
    step = STEP // 2
    spi.expect_miso = False
    await spi.transfer([CX] + be32(0x5555) + be32(0x6666))
    await spi.transfer([CTRL] + be32(1))
    await spi.transfer([READ | CX, 0] + [0] * 8)
    spi.select(True)
    await ClockCycles(dut.clk, 2)
    assert int(dut.uio_oe.value) == 0
    spi.select(False)
    await ClockCycles(dut.clk, 1000)
    assert int(dut.uo_out.value) == 0  # The start write did nothing.
    if is_rtl(dut):
        assert int(dut.user_project.state.value) == 0  # IDLE

    # SPI mode: the view chosen with the gamepad reads back, writes work and
    # gamepad presses are ignored.
    set_mode(dut, True)
    spi.expect_miso = True
    await ClockCycles(dut.clk, 3)
    expected = [3 * STEP, 0, step, 32, 800, 480, STATUS_SPI_MODE]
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
    set_mode(dut, True)
    await ClockCycles(dut.clk, 3)
    expected[CX] = 3 * STEP + step
    expected[CY] = u32(-STEP + step)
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
    """Read count pixels in fixed-size stream reads, dropping 0xFF filler."""
    pixels = []
    for _ in range(timeout_cycles // 50):
        if len(pixels) >= count:
            break
        pixels += [p for p in await read_stream(spi, chunk) if p != NO_PIXEL]
        await ClockCycles(dut.clk, 50)
    return pixels


def frame_cycles(width, height, max_iter):
    return height * (width // 2 + 2) + width * height * (4 * max_iter + 1)


@cocotb.test()
@cocotb.parametrize(mode=[0, 3])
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
    pixels = await collect_by_level(dut, spi, len(expected), timeout)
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


@cocotb.test()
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
