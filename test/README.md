# Testbench for the Mandelbrot renderer

All tests are written from `src/*.v` and check the design only through its
pins (plus, on RTL, a few internal signals for cycle-exact checks), against
`mandel_model.py`, a bit-exact Python model of the core arithmetic, frame
scan, register rules and pixel timing.

| # | File | What it checks | Runtime |
|---|------|----------------|---------|
| 1 | `test_1_spi.py` | Every register incl. jx/jy (patterns, walking bits, clamps, Q4.24 low bits), reads of 10..15 as ctrl, bursts (6 -> 7 stream crossing, 8 -> 15 -> 0 wrap), aborted/garbage transactions, SPI mode 0/3 at 1 to 100 MHz SCK and clock phases, gamepad-mode write lock, hand-off latency (RTL, exact cycle), ctrl start/stop/restart and the Julia bit, FIFO stall, partial-pixel resend | ~20 s |
| 2 | `test_2_gamepad.py` | Pmod receiver (every button, absent pad, 24-bit reports, partial reports, 100 kHz), D-pad moves and wrap at +/-8, X/B step limits, A/Y iteration limits, Start/stop/restart, same-report combinations, SPI-mode lock, press latency (RTL, exact cycle), Select: Julia mode toggle and centre -> jx/jy | ~25 s |
| 3 | `test_3_small_views.py` | Core protocol on `tb.test_core` (30 cycles per iteration with early exit at the escaping y/x, one-cycle z0-outside runs, last/done, max_iteration changes mid-run, Q4.24 grid); small views at N = 1 .. 1024, interesting places, geometry edge cases, Julia sets (rabbit, dendrite, basilica, zoomed, wrap) and Julia changes mid-frame: every pixel against the model, and (RTL) every pixel's start cycle, px/py and done cycle; ASCII renderings in the log | ~90 s |
| 4 | `test_stream/test_stream.py` | 800x480 and 1920x1080 frames (default 1x view at N = 16/64/256/1024, seahorse/elephant valleys, triple spiral, mini Mandelbrot, deep zooms to 65536x, gamepad pans; Julia sets: gamepad Select at the seahorse valley, then pans/zoom and Select back, and rabbit, Siegel disk, dendrite and spirals over SPI) recorded from the SPI stream on a Verilator pin-level harness; registers (incl. jx/jy), status, every pixel and the frame time against the model; frames saved as `.npz` for `test_stream/view_frames.py`, plus `frame_N.png` | ~18 min (parallel) |

```sh
make -B                        # tests 1-3 (Icarus, cocotb), as in CI
make -B COCOTB_TEST_MODULES=test_2_gamepad
make full_views                # test 4 (needs verilator, numpy, matplotlib)
make full_views FULL_VIEWS_ARGS="--only seahorse --jobs 4"
python test_stream/test_stream.py --list
python test_stream/view_frames.py test_stream/out/mandelbrot_frames.npz            # Space: next
python test_stream/view_frames.py test_stream/out/mandelbrot_frames_1920x1080.npz
```

Tests 1-3 are written to run at gate level too (`GATES=yes`): the checks
that need internal signals are skipped there (not yet run against a
netlist). Test 4 uses `test_stream/harness.cpp`, which drives the
pins with a bit-banged SPI master and a gamepad Pmod; it is independent of
cocotb because cocotb 2.1 needs Verilator 5.036+.

## Tiny Tapeout testbench notes

This is a sample testbench for a Tiny Tapeout project. It uses [cocotb](https://docs.cocotb.org/en/stable/) to drive the DUT and check the outputs.
See below to get started or for more information, check the [website](https://tinytapeout.com/hdl/testing/).

## Setting up

1. Edit [Makefile](Makefile) and modify `PROJECT_SOURCES` to point to your Verilog files.
2. Edit [tb.v](tb.v) and replace `tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI` with your module name.

## How to run

To run the RTL simulation:

```sh
make -B
```

To run gatelevel simulation, first harden your project and copy `../runs/wokwi/results/final/verilog/gl/{your_module_name}.v` to `gate_level_netlist.v`.

Then run:

```sh
make -B GATES=yes
```

If you wish to save the waveform in VCD format instead of FST format, edit tb.v to use `$dumpfile("tb.vcd");` and then run:

```sh
make -B FST=
```

This will generate `tb.vcd` instead of `tb.fst`.

## How to view the waveform file

In the dev container, the VS Code Surfer extension may fail to open waveforms (it needs WebGL). Use the virtual desktop instead:

```sh
.devcontainer/waveform-desktop.sh   # optionally: SCREEN_SIZE=2560x1440
```

Then open forwarded port 6080 at `/vnc.html?autoconnect=true&resize=scale` (the display scales to fit the browser window) and run the commands below in the desktop terminal.

Using GTKWave

```sh
gtkwave tb.fst tb.gtkw
```

Using Surfer

```sh
surfer tb.fst
```
