/* SPDX-License-Identifier: Apache-2.0 */
`default_nettype none
`timescale 1ns / 1ps

// Receiver for the Tiny Tapeout Gamepad Pmod (single SNES-style controller).
//
// Protocol (https://github.com/psychogenic/gamepad-pmod):
//   - Three input wires from the Pmod: latch, clk and data. With the default
//     Tiny Tapeout pinout they are ui_in[4], ui_in[5] and ui_in[6].
//   - The Pmod shifts out 12 bits per controller, MSB first, on data. Each bit
//     is valid before the rising edge of clk and held past its falling edge.
//     After the last bit, latch pulses high.
//   - Bit order, first to last: B, Y, Select, Start, Up, Down, Left, Right,
//     A, X, L, R. A 1 means the button is pressed.
//   - With two controller ports the Pmod sends 24 bits. This receiver keeps
//     only the last 12 bits shifted in before latch, which are controller 1.
//   - An absent controller reports all ones (12'hfff). That is impossible for
//     a real pad, since Up and Down cannot both be pressed.
//   - The Pmod sends a report whenever a button changes, and at least once a
//     second. Its clock is 100 kHz, so the system clock must be at least
//     several times faster (every Pmod clock level must last at least two
//     system clock cycles).
//
// The Pmod signals are asynchronous to clk, so each goes through a two-flop
// synchronizer before its edges are detected.
//
// Outputs only change when a report is latched. All outputs are 0 while no
// controller is present, including after reset.
module gamepad_pmod_single (
    input wire clk,
    input wire rst_n,
    input wire pmod_latch,
    input wire pmod_clk,
    input wire pmod_data,

    output wire b,
    output wire y,
    output wire select,
    output wire start,
    output wire up,
    output wire down,
    output wire left,
    output wire right,
    output wire a,
    output wire x,
    output wire l,
    output wire r,
    output wire is_present
);
  // Synchronizers: bit 1 is the synchronized value.
  reg [1:0] latch_sync;
  reg [1:0] clk_sync;
  reg [1:0] data_sync;
  // Previous synchronized values, for rising-edge detection.
  reg latch_prev;
  reg clk_prev;

  reg [11:0] shift_reg;  // Bits are shifted in at bit 0.
  reg [11:0] data_reg;   // Last latched report.

  always @(posedge clk) begin
    if (!rst_n) begin
      latch_sync <= 2'b00;
      clk_sync   <= 2'b00;
      data_sync  <= 2'b00;
      latch_prev <= 1'b0;
      clk_prev   <= 1'b0;
      // All ones reads as "no controller" until the first report arrives.
      shift_reg  <= 12'hfff;
      data_reg   <= 12'hfff;
    end else begin
      latch_sync <= {latch_sync[0], pmod_latch};
      clk_sync   <= {clk_sync[0], pmod_clk};
      data_sync  <= {data_sync[0], pmod_data};
      latch_prev <= latch_sync[1];
      clk_prev   <= clk_sync[1];

      if (clk_sync[1] && !clk_prev) begin
        shift_reg <= {shift_reg[10:0], data_sync[1]};
      end

      if (latch_sync[1] && !latch_prev) begin
        data_reg <= shift_reg;
      end
    end
  end

  assign is_present = (data_reg != 12'hfff);
  assign {b, y, select, start, up, down, left, right, a, x, l, r} =
      is_present ? data_reg : 12'h000;

endmodule
