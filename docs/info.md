<!---

This file is used to generate your project datasheet. Please fill in the information below and delete any unused
sections.

You can also include images in this folder and reference them in the markdown. Each image must be less than
512 kb in size, and the combined size of all images must be less than 1 MB.
-->

## How it works

The design calculates the Mandelbrot escape iteration for a complex coordinate.
The real coordinate is supplied on `ui_in[7:0]` and the imaginary coordinate on
`uio_in[7:0]`. Both are signed two's-complement Q4.4 values, with a range of
-8 to 7.9375 and a resolution of 1/16. All bidirectional pins are configured
as inputs (`uio_oe` is zero).

Both coordinates are captured together on each rising edge of `clk`. A low
`rst_n` synchronously clears them, the core and the output to zero instead.

The captured values are converted to Q4.12 and evaluated by a sequential
Mandelbrot core that computes one iteration per clock cycle. It runs
free: whenever it is idle it latches the current coordinates, spends one load
cycle plus 16 iteration cycles on them (always 16, even if the point escapes
earlier), then starts on the coordinates present at that time. A new result is
therefore produced every 17 clock cycles.

The output `uo_out` is registered and holds the escape iteration of the last
finished point, or zero when that point remained bounded through 16 iterations.

## How to test

Apply Q4.4 coordinates to both input buses while the clock runs. After the
inputs change, `uo_out` keeps the previous result for at least 18 rising edges
and shows the new result within 35 rising edges. For example, `ui_in = 0x18` and
`uio_in = 0x00` represent 1.5 + 0i and produce 2 on `uo_out`.

## External hardware

List external hardware used in your project (e.g. PMOD, LED display, etc), if any
