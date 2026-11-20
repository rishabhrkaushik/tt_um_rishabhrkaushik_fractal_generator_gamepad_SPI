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
`rst_n` synchronously clears them to zero instead. The captured values are
converted to Q4.12 and evaluated by the combinational Mandelbrot core. The
output `uo_out` is the escape iteration, or zero when the point remains bounded
through 16 iterations. Allow time for the combinational result to settle after
the clock edge.

## How to test

Apply Q4.4 coordinates to both input buses and pulse the clock. For example,
`ui_in = 0x18` and `uio_in = 0x00` represent 1.5 + 0i and produce 2 on
`uo_out` once the output settles.

## External hardware

List external hardware used in your project (e.g. PMOD, LED display, etc), if any
