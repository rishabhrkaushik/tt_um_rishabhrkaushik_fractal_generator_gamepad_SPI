/* SPDX-License-Identifier: Apache-2.0 */
`default_nettype none
`timescale 1ns / 1ps

// Combinational escape calculation. Coordinates are signed Q4.12 values.
module mandelbrot_core #(
    parameter integer max_iteration = 16
) (
    input wire signed [15:0] cx,
    input wire signed [15:0] cy,
    output reg [7:0] iteration_count,
    output reg escaped
);
  reg signed [15:0] x;
  reg signed [15:0] y;
  reg signed [31:0] x_squared;
  reg signed [31:0] y_squared;
  reg signed [31:0] xy_product;
  reg signed [31:0] cx_scaled;
  reg signed [31:0] cy_scaled;
  reg signed [31:0] next_x;
  reg signed [31:0] next_y;
  reg signed [31:0] magnitude_squared;
  integer i;

  always @* begin
    cx_scaled = {{16{cx[15]}}, cx} <<< 12;
    cy_scaled = {{16{cy[15]}}, cy} <<< 12;

    x = 16'sd0;
    y = 16'sd0;
    x_squared = 32'sd0;
    y_squared = 32'sd0;
    xy_product = 32'sd0;
    next_x = 32'sd0;
    next_y = 32'sd0;
    magnitude_squared = 32'sd0;
    // A point that stays bounded has reached the maximum iteration count.
    iteration_count = max_iteration[7:0];
    escaped = 1'b0;

    for (i = 1; i <= max_iteration; i = i + 1) begin
      if (!escaped) begin
        x_squared = $signed(x) * $signed(x);
        y_squared = $signed(y) * $signed(y);
        xy_product = $signed(x) * $signed(y);
        next_x = (x_squared - y_squared + cx_scaled) >>> 12;
        next_y = ((xy_product <<< 1) + cy_scaled) >>> 12;

        // Check before narrowing: an escaped result can exceed Q4.12 range.
        if (next_x > 32'sd8192 || next_x < -32'sd8192 ||
            next_y > 32'sd8192 || next_y < -32'sd8192) begin
          iteration_count = i[7:0];
          escaped = 1'b1;
        end else begin
          x = next_x[15:0];
          y = next_y[15:0];
          x_squared = $signed(x) * $signed(x);
          y_squared = $signed(y) * $signed(y);
          magnitude_squared = x_squared + y_squared;
          if (magnitude_squared > 32'sd67108864) begin
            iteration_count = i[7:0];
            escaped = 1'b1;
          end
        end
      end
    end
  end
endmodule
