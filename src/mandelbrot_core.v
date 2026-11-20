/* SPDX-License-Identifier: Apache-2.0 */
`default_nettype none
`timescale 1ns / 1ps

// Sequential escape calculation: one iteration per clock cycle.
// Coordinates are signed Q4.12 values.
//
// Protocol:
//   - While busy is low, a high start on a rising edge latches cx/cy and
//     begins a new point. start is ignored while busy is high.
//   - The core then runs exactly max_iteration cycles (it does not stop early;
//     after escaping, the state is frozen as in the original unrolled loop).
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
  reg [7:0] step;  // Iteration number being computed this cycle (1-based).

  // One iteration of the original loop body, evaluated on the registered x/y.
  reg signed [31:0] x_squared;
  reg signed [31:0] y_squared;
  reg signed [31:0] xy_product;
  reg signed [31:0] cx_scaled;
  reg signed [31:0] cy_scaled;
  reg signed [31:0] next_x;
  reg signed [31:0] next_y;
  reg signed [31:0] magnitude_squared;
  reg signed [15:0] x_update;
  reg signed [15:0] y_update;
  reg step_escaped;

  always @* begin
    cx_scaled = {{16{cx_latched[15]}}, cx_latched} <<< 12;
    cy_scaled = {{16{cy_latched[15]}}, cy_latched} <<< 12;

    x_update = x;
    y_update = y;
    magnitude_squared = 32'sd0;
    step_escaped = 1'b0;

    x_squared = $signed(x) * $signed(x);
    y_squared = $signed(y) * $signed(y);
    xy_product = $signed(x) * $signed(y);
    next_x = (x_squared - y_squared + cx_scaled) >>> 12;
    next_y = ((xy_product <<< 1) + cy_scaled) >>> 12;

    // Check before narrowing: an escaped result can exceed Q4.12 range.
    if (next_x > 32'sd8192 || next_x < -32'sd8192 ||
        next_y > 32'sd8192 || next_y < -32'sd8192) begin
      step_escaped = 1'b1;
    end else begin
      x_update = next_x[15:0];
      y_update = next_y[15:0];
      x_squared = $signed(x_update) * $signed(x_update);
      y_squared = $signed(y_update) * $signed(y_update);
      magnitude_squared = x_squared + y_squared;
      if (magnitude_squared > 32'sd67108864) begin
        step_escaped = 1'b1;
      end
    end
  end

  always @(posedge clk) begin
    if (!rst_n) begin
      cx_latched <= 16'sd0;
      cy_latched <= 16'sd0;
      x <= 16'sd0;
      y <= 16'sd0;
      step <= 8'd0;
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
          busy <= 1'b1;
          // A point that stays bounded has reached the maximum iteration count.
          iteration_count <= max_iteration[7:0];
          escaped <= 1'b0;
        end
      end else begin
        if (!escaped) begin
          x <= x_update;
          y <= y_update;
          if (step_escaped) begin
            iteration_count <= step;
            escaped <= 1'b1;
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
