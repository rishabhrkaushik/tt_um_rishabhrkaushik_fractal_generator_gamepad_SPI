# Tests

Eleven tests drive the whole chip through its pins and follow how it is
used. Each test's page in the project wiki ("Simulation Testing") gives its
start clock, its steps with their clock numbers, and the signals to look at.

| # | Test | Where | Runs in |
|---|------|-------|---------|
| 1 | Read every register (reset values) | `chip/test_chip.py::test_01_read_all_registers` | `make` |
| 2 | Write every register (seahorse view, rabbit Julia constant) | `test_02_write_all_registers` | `make` |
| 3 | Read the registers back | `test_03_readback_registers` | `make` |
| 4 | SPI edge cases (clamps, gamepad-mode writes, bursts, aborts, modes) | `test_04_spi_edge_cases` | `make` |
| 5 | Switch to gamepad mode | `test_05_move_to_gamepad_mode` | `make` |
| 6 | Every button alone, read back over SPI | `test_06_buttons_one_at_a_time` | `make` |
| 7 | Gamepad edge cases (+ 7b, a known issue, expected to fail) | `test_07_gamepad_edge_cases`, `test_07b_...` | `make` |
| 8 | Small Mandelbrot frame (seahorse valley), streamed | `test_08_small_frame_stream` | `make` |
| 9 | Small Julia frame (Douady rabbit), streamed | `test_09_julia_frame_stream` | `make` |
| 10 | Core and stream edge cases (FIFO, precision, N = 1 / 1024, ...) | `test_10_core_and_stream_edge_cases` | `make` |
| 11 | Full-size frames (Verilator) | `test_stream/test_stream.py` | `make streams`, `make FULL=1` |

Tests 1-10 run on Icarus Verilog with cocotb (`tb.v`, about 25 s). Test 11
runs a Verilator pin-level harness (`test_stream/harness.cpp`): eleven
800x480 and 1920x1080 frames in ten parallel jobs (about 3 min). Pixels are compared with the
bit-exact model `mandel_model.py`; register values with its `Regs`.

## Running

```sh
cd test
make                                        # SPI unit tests + tests 1-10, as CI
make TB=chip                                # tests 1-10
make TB=chip COCOTB_TEST_FILTER=test_06     # one test
make streams                                # test 11 (curated frames)
make streams STREAM_ARGS=--all              # test 11, every frame (~18 min)
make FULL=1                                 # everything
make TB=spi                                 # SPI slave unit tests (spi/README.md)
make GATES=yes                              # gate level: chip/test_chip_smoke.py
make clean
```

Results: `results.xml` (plain `make` combines every test bench, and fails if
any test failed). Log lines `[clk N | +M]` give each step's clock
(`tb.clock_count`) and its offset from the test's start. Waveform:
`tb.fst`. Test 11 writes `test_stream/out/frame_N.png` and `.npz` files
(`python test_stream/view_frames.py test_stream/out/mandelbrot_frames.npz`).

Each test resets the chip, so a test also runs on its own; the clock
numbers in the wiki are from the full `make TB=chip` run, and the `+M`
offsets are the same either way.

## Waveforms

```sh
gtkwave tb.fst chip/tb_chip.gtkw              # tests 1-10: 66 signals in 10 groups
surfer tb.fst -c chip/tb_chip.sucl            # the same in Surfer
gtkwave tb_spi_slave.fst spi/tb_spi_slave.gtkw  # SPI unit tests
```

In the dev container, the VS Code Surfer extension may fail to open
waveforms (it needs WebGL). Use the virtual desktop:
`.devcontainer/waveform-desktop.sh`, then open forwarded port 6080 at
`/vnc.html?autoconnect=true&resize=scale`.

## Other test benches

- `spi/`: `src/spi_slave.v` on its own (cocotb plays the SPI master and the
  clk domain); see `spi/README.md`.
- `chip/test_chip_smoke.py`: reset and a few SPI transactions through the
  pins only. This is what the Tiny Tapeout gate-level job runs
  (`GATES=yes make`, on the flattened netlist).

## CI

`.github/workflows/test.yaml` runs plain `make` on every push. Test 11 runs
only when asked for: Actions > test > Run workflow, tick "full" (it needs
`test_stream/harness.cpp` in the repository).

## Disabled tests

`test_1_spi.py`, `test_2_gamepad.py`, `test_3_small_views.py`,
`test_spi.py` and `test.py` are the earlier tests; every `@cocotb.test` in
them is commented out (`# Disabled.`). The suite above replaces them and
reuses their helpers, `tt_drivers.py` and `mandel_model.py`.
