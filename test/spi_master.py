# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0
"""Bit-banged SPI master and pixel-stream helpers shared by the tests.

The master runs from cocotb with its own clock, unrelated to the design
clock, at the RP2040's fastest SPI master clock (62.5 MHz) unless told
otherwise. It only uses pins, so it also works at gate level.
"""

import cocotb
from cocotb.triggers import ClockCycles, Timer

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
NO_PIXEL = 0xFFFF  # Stream filler: no pixel ready.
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
    """Read count 16-bit stream words (pixels or NO_PIXEL filler)."""
    received = await spi.transfer([READ | STREAM, 0] + [0] * (2 * count))
    assert received[:2] == [0, 0], received[:2]
    data = received[2:]
    return [(data[i] << 8) | data[i + 1] for i in range(0, len(data), 2)]


def set_mode(dut, spi_mode):
    value = int(dut.ui_in.value) & ~(1 << SPI_MODE)
    dut.ui_in.value = value | (int(spi_mode) << SPI_MODE)


class StreamReader:
    """Drains the pixel stream in the background, like a host would.

    Every gap_cycles design clock cycles it reads chunk stream pixels and
    keeps the real ones (0xFFFF filler dropped) in self.pixels. Keep gap_cycles
    short enough that the FIFO does not fill, or the frame is paused (no
    pixel is lost either way, only the timing changes).
    """

    def __init__(self, dut, gap_cycles=100, chunk=FIFO_DEPTH,
                 sck_hz=RP2040_SCK_HZ):
        self.dut = dut
        self.spi = SpiMaster(dut, sck_hz)
        self.gap_cycles = gap_cycles
        self.chunk = chunk
        self.pixels = []
        self._stopping = False
        self._task = cocotb.start_soon(self._run())

    async def _run(self):
        while not self._stopping:
            got = await read_stream(self.spi, self.chunk)
            self.pixels += [p for p in got if p != NO_PIXEL]
            await ClockCycles(self.dut.clk, self.gap_cycles)

    async def wait_for(self, count, timeout_cycles):
        """Wait until at least count pixels have been read."""
        waited = 0
        while len(self.pixels) < count:
            assert waited < timeout_cycles, (
                f"only {len(self.pixels)} of {count} pixels streamed")
            await ClockCycles(self.dut.clk, 50)
            waited += 50

    async def stop(self):
        """Finish the current transaction (CS_N ends high) and stop."""
        self._stopping = True
        await self._task
