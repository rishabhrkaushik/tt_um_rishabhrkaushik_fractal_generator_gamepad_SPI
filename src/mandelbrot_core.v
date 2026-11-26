/* SPDX-License-Identifier: Apache-2.0 */
`default_nettype none
`timescale 1ns / 1ps

// Sequential escape calculation with one radix-4 (Booth) shift-add
// multiplier: one iteration every 18 clock cycles.
// Coordinates are signed Q4.12 values.
//
// Protocol:
//   - While busy is low, a high start on a rising edge begins a new point.
//     start is ignored while busy is high.
//   - cx/cy are not latched: they are read throughout the run and must stay
//     stable from start until the cycle in which last is high (the last
//     cycle that reads them). They may change from the cycle after.
//   - max_iteration is the iteration count minus 1: 0 .. 1023 means
//     N = 1 .. 1024 iterations. It is not latched either. With a stable
//     input the core runs exactly 18 * N cycles (it does not stop early;
//     after escaping, the remaining iterations are ignored). If it changes
//     during a point, the run ends after the first iteration whose number is
//     > max_iteration, so it never runs past the new limit.
//   - last is high in the final cycle of the run; done pulses high for one
//     cycle after it, when iteration_count/escaped are final. They stay
//     stable until the next start. iteration_count is the escape iteration
//     (1 .. 1024); for a point that does not escape it is the number of
//     iterations run (N).
module mandelbrot_core (
    input wire clk,
    input wire rst_n,
    input wire start,
    input wire signed [15:0] cx,
    input wire signed [15:0] cy,
    input wire [9:0] max_iteration,
    output reg busy,
    output wire last,
    output reg done,
    output reg [10:0] iteration_count,
    output reg escaped
);
  // Per-point state.
  reg signed [15:0] x;
  reg signed [15:0] y;
  reg signed [15:0] y_new;  // New y, parked until the new x is ready.
  reg y_next_out;           // New y fails the escape test.
  reg [10:0] step;  // Iteration number being computed (1-based, 1 .. 1024).

  // Each iteration is two signed 16 x 16 multiplications, both of the old
  // x and y:
  //   product 0 (sel = 0): (2x) * y          -> new y = 2xy / 2^12 + cy
  //   product 1 (sel = 1): (x + y) * (x - y) -> new x = (x^2 - y^2) / 2^12 + cx
  // Both are exact and rounded toward minus infinity, so the results are
  // bit-identical to the squarer form (x + y)^2 - (x - y)^2 = 4xy.
  //
  // Each product takes 9 cycles: bcnt = 0 .. 7 adds radix-4 Booth digit
  // bcnt of the multiplier, and bcnt = 8 uses the finished product and
  // loads the multiplier of the next product. The start cycle loads the
  // first one, so a point is 18 * N busy cycles.
  //
  // Ranges: before a point escapes, |x|, |y| <= 2.0 (8192), because an
  // iteration whose new x or y fails the escape test ends the point. So
  // |2x|, |x +/- y| <= 16384 fit the 16-bit multiplicand and multiplier and
  // the products are <= 2^28. After escaping, x and y may overflow, but
  // those iterations no longer affect the result.
  reg sel;
  reg [3:0] bcnt;
  wire load = bcnt[3];  // bcnt == 8.

  // Product register, shifted right two bits per step: hi accumulates the
  // multiples of the multiplicand, lo starts with the multiplier and fills
  // with product bits. After 8 steps {hi, lo} is the 32-bit product.
  // b_prev is the multiplier bit just below lo[0] (0 below bit 0).
  reg signed [15:0] hi;
  reg [15:0] lo;
  reg b_prev;

  // One adder makes x + y (multiplicand of product 1, while it runs) and
  // x - y (its multiplier, loaded at the end of product 0).
  //   x - y = x + ~y + 1. The carry-in rides on an extra LSB.
  wire [16:0] xy_sum = {x, 1'b1} + {y ^ {16{load}}, load};
  wire signed [15:0] xy = xy_sum[16:1];

  wire signed [15:0] mcand = sel ? xy : {x[14:0], 1'b0};

  // Booth digit from multiplier bits {lo[1], lo[0], b_prev}:
  //   000, 111: 0    001, 010: +1    011: +2    100: -2    101, 110: -1
  // A negative digit adds the inverted multiple plus a carry-in (111 adds
  // ~0 + 1 = 0).
  wire booth_neg = lo[1];
  wire booth_one = lo[0] ^ b_prev;
  wire booth_two = (lo[1] ^ lo[0]) & (lo[0] ~^ b_prev);
  wire [17:0] mcand_ext = {{2{mcand[15]}}, mcand};
  wire [17:0] multiple = ({18{booth_one}} & mcand_ext) |
                         ({18{booth_two}} & {mcand_ext[16:0], 1'b0});

  // Shift-add step. |hi| <= |multiplicand| / 2 and |multiple| <= 2 *
  // |multiplicand|, so the 18-bit sum never overflows.
  wire [17:0] acc = {{2{hi[15]}}, hi} + (multiple ^ {18{booth_neg}}) +
                    {17'd0, booth_neg};

  // Rescale (floor division by 2^12) and add c. Only meaningful at load.
  // 18 bits hold any pre-escape result: |2xy / 2^12| <= 32768 and
  // |(x^2 - y^2) / 2^12| <= 16384, plus |c| <= 32768.
  wire signed [17:0] scaled = {hi[13:0], lo[15:12]};
  wire signed [15:0] c_sel = sel ? cx : cy;
  wire signed [17:0] c_ext = {{2{c_sel[15]}}, c_sel};
  wire signed [17:0] next_v = scaled + c_ext;

  // Escape test: |x| > 2 or |y| > 2 (a box around the radius-2 circle).
  // There is no separate |z|^2 > 4 check. Any point outside the circle
  // still escapes, so the set is the same; some points just escape a little
  // later. Check before narrowing: an escaped result can exceed Q4.12 range.
  wire next_v_out = next_v > 18'sd8192 || next_v < -18'sd8192;

  // The product register needs no reset: the start cycle and every load
  // cycle load it before a step reads it.
  //   start:           multiplier y = 0 (product 0 of iteration 1)
  //   load, sel = 0:   multiplier x - y (product 1)
  //   load, sel = 1:   multiplier new y (product 0 of the next iteration)
  always @(posedge clk) begin
    if (!busy || load) begin
      hi <= 16'sd0;
      lo <= !busy ? 16'd0 : sel ? y_new : xy;
      b_prev <= 1'b0;
    end else begin
      hi <= acc[17:2];
      lo <= {acc[1:0], lo[15:2]};
      b_prev <= lo[1];
    end
  end

  // The last iteration's product 1 load cycle, the final cycle of the run:
  // iteration number step > max_iteration, i.e. step >= N.
  assign last = busy && sel && load && step > {1'b0, max_iteration};

  // Only busy and done are reset (the reset is applied last, so it overrides
  // just those two). Everything else is loaded by start, or written in the
  // first iteration, before it is read: iteration_count and escaped are only
  // used once done has pulsed.
  always @(posedge clk) begin
    done <= 1'b0;

    if (!busy) begin
      if (start) begin
        x <= 16'sd0;
        y <= 16'sd0;
        step <= 11'd1;
        sel <= 1'b0;
        bcnt <= 4'd0;
        busy <= 1'b1;
        escaped <= 1'b0;
      end
    end else if (!load) begin
      bcnt <= bcnt + 4'd1;
    end else begin
      bcnt <= 4'd0;
      sel <= !sel;

      if (!sel) begin
        y_new <= next_v[15:0];
        y_next_out <= next_v_out;
      end else begin
        x <= next_v[15:0];
        y <= y_new;
        // iteration_count follows step until the point escapes, so it
        // ends at the escape iteration, or at N for a bounded point.
        if (!escaped) begin
          iteration_count <= step;
          if (y_next_out || next_v_out) escaped <= 1'b1;
        end

        if (last) begin
          busy <= 1'b0;
          done <= 1'b1;
        end else begin
          step <= step + 11'd1;
        end
      end
    end

    if (!rst_n) begin
      busy <= 1'b0;
      done <= 1'b0;
    end
  end
endmodule
