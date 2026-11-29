# SPDX-License-Identifier: Apache-2.0
"""Tiny whole-chip smoke test through the pins (test bench: ../tb.v).

It only uses pins, so it runs at RTL and at gate level (GATES=yes, which
the Tiny Tapeout GL job runs on the flattened netlist, where the unit test
benches cannot). It checks that the chip comes out of reset and that SPI
reaches the register file through the clock-domain crossing; the modules
themselves are tested by their own test benches (see ../README.md).
"""

import os

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, ReadOnly, Timer

GATES = os.environ.get("GATES") == "yes"
CLK_NS = 20          # 50 MHz, info.yaml clock_hz.
SCK_HALF_PS = 8000   # 62.5 MHz, the RP2040's fastest SPI clock.
CS_N, MOSI, MISO, SCK = 0, 1, 2, 3  # uio pins (Pmod SPI pinout).
SPI_MODE = 7         # ui_in[7]: 1 = the view is controlled over SPI.
REG_WIDTH, REG_CTRL = 4, 6


class PinSpi:
    """SPI master (mode 0) on uio_in, reading MISO from uio_out[2]."""

    def __init__(self, dut):
        self.dut = dut
        self.uio = 1 << CS_N  # CS_N idle high, SCK low.
        dut.uio_in.value = self.uio

    def _set(self, pin, v):
        self.uio = (self.uio & ~(1 << pin)) | (v << pin)
        self.dut.uio_in.value = self.uio

    async def _half(self):
        await Timer(SCK_HALF_PS, unit="ps")

    async def xfer(self, data):
        dut = self.dut
        self._set(CS_N, 0)
        await ReadOnly()
        assert int(dut.uio_oe.value) == 1 << MISO, \
            f"uio_oe {int(dut.uio_oe.value):#04x}: only MISO drives (CS_N low)"
        await self._half()
        bits = []
        for byte in data:
            for i in range(7, -1, -1):
                self._set(MOSI, (byte >> i) & 1)
                await self._half()
                bits.append((int(dut.uio_out.value) >> MISO) & 1)
                self._set(SCK, 1)
                await self._half()
                self._set(SCK, 0)
        self._set(MOSI, 0)
        await self._half()
        self._set(CS_N, 1)
        await ReadOnly()
        assert int(dut.uio_oe.value) == 0, "MISO driven while CS_N is high"
        await self._half()
        return [int("".join(map(str, bits[i:i + 8])), 2)
                for i in range(0, len(bits), 8)]

    async def write(self, addr, value):
        miso = await self.xfer([addr] + list(value.to_bytes(4, "big")))
        assert miso == [0] * 5, f"MISO during a write: {miso}"

    async def read(self, addr):
        miso = await self.xfer([0x80 | addr] + [0] * 5)
        assert miso[:2] == [0, 0], f"MISO during command/dummy: {miso[:2]}"
        return int.from_bytes(bytes(miso[2:]), "big")


@cocotb.test()
async def tiny_01_reset_and_spi(dut):
    """Reset in SPI mode: FRAME_IRQ_N high and uo_out[7:1] low, MISO not
    driven; ctrl reads 0x2 (SPI mode, idle, FIFO empty); a write to width
    reads back."""
    Clock(dut.clk, CLK_NS, unit="ns").start()
    dut.ena.value = 1
    dut.ui_in.value = 1 << SPI_MODE
    spi = PinSpi(dut)
    if not GATES:
        # tb.v's spare core (RTL only, for the old tests): keep it idle.
        for name in ("core_start", "core_cx", "core_cy",
                     "core_max_iteration"):
            getattr(dut, name).value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)  # ui_in[7] synchronizer settles.

    uo_out, uio_oe = int(dut.uo_out.value), int(dut.uio_oe.value)
    assert uo_out == 0x01, f"uo_out {uo_out:#04x}"
    assert uio_oe == 0, f"uio_oe {uio_oe:#04x}"
    status = await spi.read(REG_CTRL)
    assert status == 0x2, f"ctrl after reset: {status:#x}"
    await spi.write(REG_WIDTH, 0x123)
    width = await spi.read(REG_WIDTH)
    assert width == 0x123, f"width read back {width:#x}"
