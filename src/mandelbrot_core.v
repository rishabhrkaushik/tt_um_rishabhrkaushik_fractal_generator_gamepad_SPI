/* SPDX-License-Identifier: Apache-2.0 */
`default_nettype none
`timescale 1ns / 1ps

// Sequential escape calculation: one iteration every four clock cycles, using
// a single shared squarer (no multiplier).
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
//     input the core runs exactly 4 * N cycles (it does not stop early;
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
  reg [10:0] step;  // Iteration number being computed (1-based, 1 .. 1024).
  reg [1:0] phase;
  reg [28:0] acc;    // Holds a square, or the new y between phases 1 and 2.
  reg y_next_out;    // New y fails the escape test.

  // Each iteration squares four values with one squarer:
  //   phase 0: acc = (x + y)^2
  //   phase 1: (x + y)^2 - (x - y)^2 = 4xy -> new y = 4xy / 2^13 + cy.
  //            The new y is parked in acc.
  //   phase 2: acc = y^2; y takes the new y (y^2 still sees the old y).
  //   phase 3: x^2 - y^2                    -> new x = (x^2 - y^2) / 2^12 + cx.
  // All squares are exact (no truncation), so the results are bit-identical
  // to the multiplier form (x + y) * (x - y) and (2x) * y with the same
  // rounding toward minus infinity.
  //
  // Ranges: before a point escapes, |x|, |y| <= 2.0 (8192), because an
  // iteration whose new x or y fails the escape test ends the point. So
  // |x +/- y| <= 16384 (15-bit magnitude), squares are <= 2^28 (29 bits) and
  // their differences fit in 30 signed bits. After escaping, x and y may
  // overflow, but those iterations no longer affect the result.

  // Squarer operand: x + y, x - y, y or x, from one adder.
  //   x - y = x + ~y + 1. The carry-in rides on an extra LSB.
  wire signed [15:0] sq_a = (phase == 2'd2) ? 16'sd0 : x;
  wire signed [15:0] sq_b = (phase == 2'd3) ? 16'sd0 :
                            (phase == 2'd1) ? ~y : y;
  wire sq_cin = (phase == 2'd1);
  wire [16:0] sq_sum = {sq_a, 1'b1} + {sq_b, sq_cin};
  wire signed [15:0] sq_in = sq_sum[16:1];
  wire [15:0] sq_abs = sq_in[15] ? 16'd0 - sq_in : sq_in;
  wire [14:0] m = sq_abs[14:0];

  // Squarer: m^2 = sum_i m[i] * 4^i + sum_{i<j} m[i] * m[j] * 2^(i+j+1).
  // Folding the symmetric partial products leaves one row per bit:
  //   row i = m[i] * ({m >> (i + 1), 2'b01} << 2i)
  // which is about half the partial products of a 15x15 multiplier.
  reg [28:0] sq;
  reg [28:0] sq_row;
  integer i;
  always @* begin
    sq = 29'd0;
    for (i = 0; i < 15; i = i + 1) begin
      sq_row = {12'd0, m >> (i + 1), 2'b01} & {29{m[i]}};
      sq = sq + (sq_row << (2 * i));
    end
  end

  // One subtractor: e = acc - sq - 1 + cin.
  //   phase 1 (cin = 1): e = acc - sq            = 4xy
  //   phase 3 (cin = 0): e = acc - sq - 1, and ~e = sq - acc = x^2 - y^2
  // Inverting the result avoids swapping the operands.
  wire diff_cin = (phase == 2'd1);
  wire [30:0] diff_sum = {1'b0, acc, 1'b1} + {1'b1, ~sq, diff_cin};
  wire [29:0] e = diff_sum[30:1];

  // Rescale (floor division) and add c. Only meaningful in phases 1 and 3.
  // 18 bits hold any pre-escape result: |4xy / 2^13| <= 32768 and
  // |(x^2 - y^2) / 2^12| <= 16384, plus |c| <= 32768.
  wire signed [17:0] scaled = phase[1] ? ~e[29:12] : {e[29], e[29:13]};
  wire signed [15:0] c_sel = phase[1] ? cx : cy;
  wire signed [17:0] c_ext = {{2{c_sel[15]}}, c_sel};
  wire signed [17:0] next_v = scaled + c_ext;

  // Escape test: |x| > 2 or |y| > 2 (a box around the radius-2 circle).
  // There is no separate |z|^2 > 4 check. Any point outside the circle
  // still escapes, so the set is the same; some points just escape a little
  // later. Check before narrowing: an escaped result can exceed Q4.12 range.
  wire next_v_out = next_v > 18'sd8192 || next_v < -18'sd8192;

  // acc needs no reset: it is loaded every cycle and only read in phases 1
  // and 3, after phase 0/2 of the same iteration has written it.
  always @(posedge clk) begin
    acc <= sq;
    if (phase == 2'd1) acc[15:0] <= next_v[15:0];
  end

  // The last iteration's phase 3, the final cycle of the run: iteration
  // number step > max_iteration, i.e. step >= N.
  assign last = busy && phase == 2'd3 && step > {1'b0, max_iteration};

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
        phase <= 2'd0;
        busy <= 1'b1;
        escaped <= 1'b0;
      end
    end else begin
      phase <= phase + 2'd1;

      case (phase)
        2'd1: y_next_out <= next_v_out;
        2'd2: y <= acc[15:0];
        2'd3: begin
          x <= next_v[15:0];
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
        default: ;
      endcase
    end

    if (!rst_n) begin
      busy <= 1'b0;
      done <= 1'b0;
    end
  end
endmodule
