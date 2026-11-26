/* SPDX-License-Identifier: Apache-2.0 */
`default_nettype none
`timescale 1ns / 1ps

// Sequential escape calculation of z -> z^2 + c with one radix-4 (Booth)
// shift-add multiplier: one iteration every W + 2 = 30 clock cycles.
// The start value z0 and the constant c are separate inputs, so the same
// core renders the Mandelbrot set (z0 = 0, c = pixel) and Julia sets
// (z0 = pixel, c = fixed).
// Coordinates are signed Q4.24 values (W = 28 bits: 4 integer bits including
// the sign, F = W - 4 = 24 fraction bits).
//
// Protocol:
//   - While busy is low, a high start on a rising edge begins a new point.
//     start is ignored while busy is high.
//   - zx0/zy0 (z0) are only read in the start cycle.
//   - cx/cy (c) are not latched: they are read throughout the run and must
//     stay stable from start until the cycle in which last is high (the
//     last cycle that reads them). They may change from the cycle after.
//   - If z0 is already outside the escape box (|zx0| > 2 or |zy0| > 2), the
//     run is a single busy cycle (last in it) and reports escaped with
//     iteration_count 1. This keeps the multiplier operands in range (see
//     Ranges below); with z0 = 0 (Mandelbrot) it never happens.
//   - max_iteration is the iteration count minus 1: 0 .. 1023 means
//     N = 1 .. 1024 iterations. It is not latched either. If it changes
//     during a point, the run ends after the first iteration whose number is
//     > max_iteration, so it never runs past the new limit.
//   - The run ends as soon as the point escapes (early exit). Iteration k
//     is cycles 30 * (k - 1) .. 30 * k - 1 of the run: the new y is known
//     in its cycle 14 and the new x in its cycle 29. With a stable input a
//     point runs
//       30 * (k - 1) + 15 cycles  if the new y of iteration k escapes,
//       30 * k cycles             if only the new x of iteration k escapes,
//       30 * N cycles             if it does not escape,
//       1 cycle                   if z0 is outside the box.
//   - last is high in the final cycle of the run; done pulses high for one
//     cycle after it, when iteration_count/escaped are final. They stay
//     stable until the next start. iteration_count is the escape iteration
//     (1 .. 1024); for a point that does not escape it is the number of
//     iterations run (N).
module mandelbrot_core #(
    parameter W = 28  // Coordinate width, Q4.(W - 4). Even, 16 .. 30.
) (
    input wire clk,
    input wire rst_n,
    input wire start,
    input wire signed [W-1:0] zx0,
    input wire signed [W-1:0] zy0,
    input wire signed [W-1:0] cx,
    input wire signed [W-1:0] cy,
    input wire [9:0] max_iteration,
    output reg busy,
    output wire last,
    output reg done,
    output wire [10:0] iteration_count,
    output reg escaped
);
  localparam F = W - 4;      // Fraction bits.
  localparam STEPS = W / 2;  // Booth digits per product.
  localparam V = W + 2;      // Rescaled result + c, before the escape test.
  // 2.0, the escape bound.
  localparam signed [V-1:0] TWO = {{(V - F - 2){1'b0}}, 1'b1, {(F + 1){1'b0}}};
  localparam signed [W-1:0] TWO_W = TWO[W-1:0];

  // Per-point state.
  reg signed [W-1:0] x;
  reg signed [W-1:0] y;
  reg signed [W-1:0] y_new;  // New y, parked until the new x is ready.
  reg z0_esc;                // z0 was outside the box: one-cycle run.
  // Iteration number being computed (1-based, 1 .. 1024). It stops counting
  // in the run's last cycle, so it is also the result.
  reg [10:0] step;
  assign iteration_count = step;

  // Each iteration is two signed W x W multiplications, both of the old
  // x and y:
  //   product 0 (sel = 0): (2x) * y          -> new y = 2xy / 2^F + cy
  //   product 1 (sel = 1): (x + y) * (x - y) -> new x = (x^2 - y^2) / 2^F + cx
  // Both are exact and rounded toward minus infinity (floor) only when
  // rescaled.
  //
  // Each product takes STEPS + 1 cycles: bcnt = 0 .. STEPS - 1 adds radix-4
  // Booth digit bcnt of the multiplier, and bcnt = STEPS uses the finished
  // product and loads the multiplier of the next product. The start cycle
  // loads the first one, so a point is at most 2 * (STEPS + 1) * N busy
  // cycles; it ends at the first load cycle whose new value escapes.
  //
  // Ranges: before a point escapes, |x|, |y| <= 2.0 (2^(F+1)), because an
  // iteration whose new x or y fails the escape test ends the point, and a
  // z0 outside the box never starts a multiplication (z0_esc). So
  // |2x|, |x +/- y| <= 4.0 fit the W-bit multiplicand and multiplier and the
  // products are <= 2^(2F+4). An escaping value (which may not fit W bits)
  // ends the run, so it is never used as an operand.
  reg sel;
  reg [3:0] bcnt;
  wire load = bcnt == STEPS[3:0];

  // Product register, shifted right two bits per step: hi accumulates the
  // multiples of the multiplicand, lo starts with the multiplier and fills
  // with product bits. After STEPS steps {hi, lo} is the 2W-bit product.
  // b_prev is the multiplier bit just below lo[0] (0 below bit 0).
  reg signed [W-1:0] hi;
  reg [W-1:0] lo;
  reg b_prev;

  // One adder makes x + y (multiplicand of product 1, while it runs) and
  // x - y (its multiplier, loaded at the end of product 0).
  //   x - y = x + ~y + 1. The carry-in rides on an extra LSB.
  wire [W:0] xy_sum = {x, 1'b1} + {y ^ {W{load}}, load};
  wire signed [W-1:0] xy = xy_sum[W:1];

  wire signed [W-1:0] mcand = sel ? xy : {x[W-2:0], 1'b0};

  // Booth digit from multiplier bits {lo[1], lo[0], b_prev}:
  //   000, 111: 0    001, 010: +1    011: +2    100: -2    101, 110: -1
  // A negative digit adds the inverted multiple plus a carry-in (111 adds
  // ~0 + 1 = 0).
  wire booth_neg = lo[1];
  wire booth_one = lo[0] ^ b_prev;
  wire booth_two = (lo[1] ^ lo[0]) & (lo[0] ~^ b_prev);
  wire [W+1:0] mcand_ext = {{2{mcand[W-1]}}, mcand};
  wire [W+1:0] multiple = ({(W + 2){booth_one}} & mcand_ext) |
                          ({(W + 2){booth_two}} & {mcand_ext[W:0], 1'b0});

  // Shift-add step. |hi| <= |multiplicand| / 2 and |multiple| <= 2 *
  // |multiplicand|, so the (W + 2)-bit sum never overflows.
  wire [W+1:0] acc = {{2{hi[W-1]}}, hi} + (multiple ^ {(W + 2){booth_neg}}) +
                     {{(W + 1){1'b0}}, booth_neg};

  // Rescale (floor division by 2^F) and add c. Only meaningful at load.
  // V = W + 2 bits hold any pre-escape result: |2xy / 2^F| <= 8.0 and
  // |(x^2 - y^2) / 2^F| <= 4.0, plus |c| <= 8.0.
  // scaled = product[F + V - 1 : F] = {hi[W-3:0], lo[W-1:F]}.
  wire signed [V-1:0] scaled = {hi[W-3:0], lo[W-1:F]};
  wire signed [W-1:0] c_sel = sel ? cx : cy;
  wire signed [V-1:0] c_ext = {{2{c_sel[W-1]}}, c_sel};
  wire signed [V-1:0] next_v = scaled + c_ext;

  // Escape test: |x| > 2 or |y| > 2 (a box around the radius-2 circle).
  // There is no separate |z|^2 > 4 check. Any point outside the circle
  // still escapes, so the set is the same; some points just escape a little
  // later. Check before narrowing: an escaped result can exceed Q4.F range.
  wire next_v_out = next_v > TWO || next_v < -TWO;

  // The same test on z0, in the start cycle.
  wire z0_out = zx0 > TWO_W || zx0 < -TWO_W || zy0 > TWO_W || zy0 < -TWO_W;

  // The product register needs no reset: the start cycle and every load
  // cycle load it before a step reads it.
  //   start:           multiplier y = zy0 (product 0 of iteration 1)
  //   load, sel = 0:   multiplier x - y (product 1)
  //   load, sel = 1:   multiplier new y (product 0 of the next iteration)
  always @(posedge clk) begin
    if (!busy || load) begin
      hi <= {W{1'b0}};
      lo <= !busy ? zy0 : sel ? y_new : xy;
      b_prev <= 1'b0;
    end else begin
      hi <= acc[W+1:2];
      lo <= {acc[1:0], lo[W-1:2]};
      b_prev <= lo[1];
    end
  end

  // The final cycle of the run: the only cycle of a z0_esc run, a load
  // cycle whose new value (y for product 0, x for product 1) escapes, or
  // the product 1 load cycle of iteration number step > max_iteration,
  // i.e. step >= N.
  assign last = busy && (z0_esc || (load &&
                (next_v_out || (sel && step > {1'b0, max_iteration}))));

  // Only busy and done are reset (the reset is applied last, so it overrides
  // just those two). Everything else is loaded by start, or written in the
  // first iteration, before it is read: step (iteration_count) and escaped
  // are only used once done has pulsed.
  always @(posedge clk) begin
    done <= 1'b0;

    if (!busy) begin
      if (start) begin
        x <= zx0;
        y <= zy0;
        z0_esc <= z0_out;
        step <= 11'd1;
        sel <= 1'b0;
        bcnt <= 4'd0;
        busy <= 1'b1;
      end
    end else if (last) begin
      // Escaped, or bounded after N iterations: step is the result.
      busy <= 1'b0;
      done <= 1'b1;
      escaped <= z0_esc || next_v_out;
    end else if (!load) begin
      bcnt <= bcnt + 4'd1;
    end else begin
      bcnt <= 4'd0;
      sel <= !sel;

      if (!sel) begin
        y_new <= next_v[W-1:0];
      end else begin
        x <= next_v[W-1:0];
        y <= y_new;
        step <= step + 11'd1;
      end
    end

    if (!rst_n) begin
      busy <= 1'b0;
      done <= 1'b0;
    end
  end
endmodule
