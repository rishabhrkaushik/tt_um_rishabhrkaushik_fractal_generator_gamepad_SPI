/* SPDX-License-Identifier: Apache-2.0 */
`default_nettype none
`timescale 1ns / 1ps

// Sequential escape calculation: one iteration every two clock cycles, using
// a single shared multiplier.
// Coordinates are signed Q4.12 values.
//
// Protocol:
//   - While busy is low, a high start on a rising edge latches cx/cy and
//     begins a new point. start is ignored while busy is high.
//   - The core then runs exactly 2 * max_iteration cycles (it does not stop
//     early; after escaping, the state is frozen as in the original unrolled
//     loop).
//   - done pulses high for one cycle when iteration_count/escaped are final.
//     They stay stable until the next start.
//   - max_iteration must be 1..255 (iteration_count and the step counter are
//     8 bits wide).
module mandelbrot_core #(
    parameter integer max_iteration = 16
) (
    input wire clk,
    input wire rst_n,
    input wire start,
    input wire signed [15:0] cx,
    input wire signed [15:0] cy,
    output reg busy,
    output reg done,
    output reg [7:0] iteration_count,
    output reg escaped
);
  // Per-point state.
  reg signed [15:0] cx_latched;
  reg signed [15:0] cy_latched;
  reg signed [15:0] x;
  reg signed [15:0] y;
  reg [7:0] step;  // Iteration number being computed (1-based).
  // Phase 0 computes the new x, phase 1 the new y. x and y are updated at the
  // end of phase 1, so both phases see the same z.
  reg phase;
  reg signed [15:0] x_next;  // New x computed in phase 0.
  reg x_next_out;            // New x fails the escape test.

  // Shared datapath: one multiply, add, rescale and range check.
  //   phase 0: (x + y) * (x - y) + cx = x^2 - y^2 + cx
  //   phase 1: (2x) * y + cy          = 2xy + cy
  // x and y only ever hold values with |v| <= 2.0 (8192), because a point that
  // fails the escape test freezes its state. So x + y, x - y and 2x stay
  // within +/-16384 and fit in 16 bits.
  reg signed [15:0] mul_a;
  reg signed [15:0] mul_b;
  reg signed [15:0] c_sel;
  reg signed [31:0] product;
  reg signed [31:0] c_scaled;
  reg signed [31:0] next_v;
  reg next_v_out;
  reg step_escaped;

  always @* begin
    if (!phase) begin
      mul_a = x + y;
      mul_b = x - y;
      c_sel = cx_latched;
    end else begin
      mul_a = x <<< 1;
      mul_b = y;
      c_sel = cy_latched;
    end

    product = $signed(mul_a) * $signed(mul_b);
    c_scaled = {{16{c_sel[15]}}, c_sel} <<< 12;
    next_v = (product + c_scaled) >>> 12;

    // Escape test: |x| > 2 or |y| > 2 (a box around the radius-2 circle).
    // There is no separate |z|^2 > 4 check. Any point outside the circle
    // still escapes, so the set is the same; some points just escape a little
    // later. Check before narrowing: an escaped result can exceed Q4.12 range.
    next_v_out = next_v > 32'sd8192 || next_v < -32'sd8192;
    step_escaped = x_next_out || next_v_out;
  end

  always @(posedge clk) begin
    if (!rst_n) begin
      cx_latched <= 16'sd0;
      cy_latched <= 16'sd0;
      x <= 16'sd0;
      y <= 16'sd0;
      step <= 8'd0;
      phase <= 1'b0;
      x_next <= 16'sd0;
      x_next_out <= 1'b0;
      busy <= 1'b0;
      done <= 1'b0;
      iteration_count <= max_iteration[7:0];
      escaped <= 1'b0;
    end else begin
      done <= 1'b0;

      if (!busy) begin
        if (start) begin
          cx_latched <= cx;
          cy_latched <= cy;
          x <= 16'sd0;
          y <= 16'sd0;
          step <= 8'd1;
          phase <= 1'b0;
          busy <= 1'b1;
          // A point that stays bounded has reached the maximum iteration count.
          iteration_count <= max_iteration[7:0];
          escaped <= 1'b0;
        end
      end else if (!phase) begin
        x_next <= next_v[15:0];
        x_next_out <= next_v_out;
        phase <= 1'b1;
      end else begin
        phase <= 1'b0;
        if (!escaped) begin
          if (step_escaped) begin
            iteration_count <= step;
            escaped <= 1'b1;
          end else begin
            x <= x_next;
            y <= next_v[15:0];
          end
        end

        if (step == max_iteration[7:0]) begin
          busy <= 1'b0;
          done <= 1'b1;
        end else begin
          step <= step + 8'd1;
        end
      end
    end
  end
endmodule
