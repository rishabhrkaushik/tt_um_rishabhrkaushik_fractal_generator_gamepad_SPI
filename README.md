![](../../workflows/gds/badge.svg) ![](../../workflows/docs/badge.svg) ![](../../workflows/test/badge.svg) ![](../../workflows/fpga/badge.svg)

# Fractal Generator with Gamepad and SPI

A [Tiny Tapeout](https://tinytapeout.com) design (2x2 tiles, 50 MHz) that renders the Mandelbrot set or a Julia set, one escape-iteration count per pixel. You can explore the plane with an SNES-style controller on the Gamepad Pmod, or control everything over SPI. Pixels are always read out over SPI. The onboard microcontroller can stream the pixels over USB to a Python script or web ui to draw out the graphics on screen. 


The full datasheet, with register details, timing and test procedures, is in [docs/info.md](docs/info.md).

## Features

- **Mandelbrot and Julia sets.** Both iterate z → z² + c. Select (or `ctrl` bit 1) switches modes, and entering Julia mode takes the current view centre as the Julia constant.
- **Gamepad navigation.** The D-pad pans by an eighth of the frame per press (width/8 or height/8 pixels, a right shift, applied by repeated addition, so no multiplier), X/B zoom in/out (step halved/doubled), A/Y double/halve the iteration count, and Start renders.
- **SPI control and pixel stream.** Mode 0 or 3, clocked by SCK itself: the hand-over to the 50 MHz clock allows SCK up to 100 MHz, and the simulations run it at up to 62.5 MHz (the RP2040's fastest). There are 16 register addresses: view centre, step, iterations, frame size, control/status, Julia constant, and a 16-bit pixel stream behind a 4-entry FIFO. If the reader is slow, the frame pauses instead of dropping pixels.
- **Configurable frame.** Up to 2047 x 2047 pixels (800 x 480 after reset) and 1 to 1024 iterations (16 after reset; the `max_iter` register holds iterations minus 1).
- **Fixed-point arithmetic.** View coordinates are signed Q4.28 and the core computes in Q4.24, so frames stay clean to about 8192x zoom.
- **Small sequential core.** A single radix-4 Booth shift-add multiplier takes 30 cycles per iteration and stops as soon as a point escapes. The reset view at 16 iterations takes about 1.3 s per 800 x 480 frame.
- **Frame interrupt.** `FRAME_IRQ_N` goes low when a frame starts and rises once its last pixel has been read.

## Pinout

| Pin | Name | Function |
|-----|------|----------|
| `ui[4]` | GAMEPAD_LATCH | Gamepad Pmod latch |
| `ui[5]` | GAMEPAD_CLK | Gamepad Pmod clock |
| `ui[6]` | GAMEPAD_DATA | Gamepad Pmod data |
| `ui[7]` | SPI_MODE | 0: gamepad controls the view, 1: SPI controls the view |
| `uo[0]` | FRAME_IRQ_N | Active-low frame interrupt |
| `uio[0]` | SPI_CS_N | SPI chip select (input) |
| `uio[1]` | SPI_MOSI | SPI data in |
| `uio[2]` | SPI_MISO | SPI data out (driven only while CS_N is low) |
| `uio[3]` | SPI_SCK | SPI clock |

All other pins are unused.

## Quick start (SPI, MicroPython on an RP2040)

```python
from machine import SPI, Pin
spi = SPI(0, baudrate=62_500_000, polarity=0, phase=0)
cs = Pin(17, Pin.OUT, value=1)

def write(addr, *values):
    cs(0)
    spi.write(bytes([addr]) + b"".join(v.to_bytes(4, "big") for v in values))
    cs(1)

def q4_28(x):
    return round(x * (1 << 28)) & 0xFFFFFFFF

# 320 x 240 view centred on -0.5 + 0i, step 0.01, 64 iterations (max_iter = 63), then start.
write(0, q4_28(-0.5), 0, q4_28(0.01), 63, 320, 240)
write(6, 1)
# Read pixels with command 0x87 + one dummy byte; drop 0xFFFF ("not ready") words.
```

See [docs/info.md](docs/info.md#spi-mode) for the full register map, the stream protocol and a complete example.

## Repository layout

| Path | Contents |
|------|----------|
| [src/tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI.v](src/tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI.v) | Top level: view registers, frame scan, stream FIFO, frame interrupt |
| [src/mandelbrot_core.v](src/mandelbrot_core.v) | Sequential Mandelbrot/Julia iteration core with radix-4 Booth multiplier |
| [src/gamepad_pmod.v](src/gamepad_pmod.v) | Gamepad Pmod serial receiver |
| [src/spi_slave.v](src/spi_slave.v) | SCK-clocked SPI slave and register interface |
| [test/](test/) | cocotb tests, bit-exact Python model and full-frame Verilator harness |
| [tools/](tools/) | Local hardening script and build report generator |
| [docs/info.md](docs/info.md) | Project datasheet |

## Testing

The tests check the design against `test/mandel_model.py`, a bit-exact Python model of the arithmetic, frame scan, register rules and pixel timing. Eleven chip-level tests follow how the chip is used: registers, SPI edge cases, the gamepad, small frames checked clock by clock, and full-size frames.

```sh
cd test
make                                      # SPI unit tests + chip tests 1-10 (Icarus + cocotb, about 25 s), as in CI
make TB=chip COCOTB_TEST_FILTER=test_06   # one chip test
make streams                              # test 11: full-size 800x480 and 1920x1080 frames (Verilator, about 3 min; needs numpy, matplotlib)
```

See [test/README.md](test/README.md) for what each test covers, gate-level simulation, waveforms and the frame viewer.

## Local hardening reports

Run `./tools/harden.sh --comment "description of this build"` to harden locally and record an optional build comment. Set `PDK` to select a technology; it defaults to `sky130A`. The flow requires the Tiny Tapeout tools, LibreLane, Docker, and the selected PDK.

Each run appends a row to [logs/build_logs.md](logs/build_logs.md) and writes a separate UTC-timestamped log that contains the commit ID. The summary includes the target tile count, the standard-cell instance area and its percentage of core area, cell counts by category, and diagnostics. Diagnostic counts are unique captured messages, not necessarily the total number of individual violations, because one message can summarize many warnings. Area and cell counts may be missing if a build fails. A successful build means the hardening command completed; warnings and reporting errors are listed separately. Running hardening replaces `runs/wokwi`.

## About Tiny Tapeout

Tiny Tapeout is an educational project that makes it easier and cheaper than ever to get digital and analog designs manufactured on a real chip. The GitHub actions in this repository build the ASIC files with [LibreLane](https://www.zerotoasiccourse.com/terminology/librelane/), run the tests and publish the docs. If the Pages step fails, see [enabling GitHub Pages](https://tinytapeout.com/faq/#my-github-action-is-failing-on-the-pages-part).

- [FAQ](https://tinytapeout.com/faq/)
- [Digital design lessons](https://tinytapeout.com/digital_design/)
- [Build your design locally](https://www.tinytapeout.com/guides/local-hardening/)
- [Join the community](https://tinytapeout.com/discord)
