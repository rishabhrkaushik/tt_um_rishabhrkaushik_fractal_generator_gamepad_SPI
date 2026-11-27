`default_nettype none
`timescale 1ns / 1ps

/* This testbench just instantiates the module and makes some convenient wires
   that can be driven / tested by the cocotb test.py.
*/
module tb ();

  // Dump the signals to a FST file. You can view it with gtkwave or surfer.
  initial begin
    $dumpfile("tb.fst");
    $dumpvars(0, tb);
    #1;
  end

  // Wire up the inputs and outputs:
  reg clk;
  // Count every rising edge, including those while the DUT is in reset.
  reg [63:0] clock_count = 0;
  always @(posedge clk) clock_count <= clock_count + 1'b1;

  reg rst_n;
  reg ena;
  reg [7:0] ui_in;
  reg [7:0] uio_in;
  wire [7:0] uo_out;
  wire [7:0] uio_out;
  wire [7:0] uio_oe;
`ifndef GL_TEST
  // Exercise the same core with test-controlled coordinates without using pins.
  reg core_start;
  reg signed [27:0] core_zx0 = 0;  // Q4.24 start value z0 (0: Mandelbrot)
  reg signed [27:0] core_zy0 = 0;
  reg signed [27:0] core_cx;  // Q4.24
  reg signed [27:0] core_cy;
  reg [15:0] core_max_iteration;
  wire core_busy;
  wire core_last;
  wire core_done;
  wire [15:0] core_iteration_count;
  wire core_escaped;

  mandelbrot_core test_core (
      .clk(clk),
      .rst_n(rst_n),
      .start(core_start),
      .zx0(core_zx0),
      .zy0(core_zy0),
      .cx(core_cx),
      .cy(core_cy),
      .max_iteration(core_max_iteration),
      .busy(core_busy),
      .last(core_last),
      .done(core_done),
      .iteration_count(core_iteration_count),
      .escaped(core_escaped)
  );

  // A second gamepad receiver on the same Pmod pins, so the test can check
  // every decoded button.
  wire pad_b, pad_y, pad_select, pad_start;
  wire pad_up, pad_down, pad_left, pad_right;
  wire pad_a, pad_x, pad_l, pad_r;
  wire pad_is_present;

  gamepad_pmod_single test_gamepad (
      .clk(clk),
      .rst_n(rst_n),
      .pmod_latch(ui_in[4]),
      .pmod_clk(ui_in[5]),
      .pmod_data(ui_in[6]),
      .b(pad_b),
      .y(pad_y),
      .select(pad_select),
      .start(pad_start),
      .up(pad_up),
      .down(pad_down),
      .left(pad_left),
      .right(pad_right),
      .a(pad_a),
      .x(pad_x),
      .l(pad_l),
      .r(pad_r),
      .is_present(pad_is_present)
  );
`endif
`ifdef GL_TEST
  wire VPWR = 1'b1;
  wire VGND = 1'b0;
`endif

  // Replace tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI with your module name:
  tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI user_project (

      // Include power ports for the Gate Level test:
`ifdef GL_TEST
      .VPWR(VPWR),
      .VGND(VGND),
`endif

      .ui_in  (ui_in),    // Dedicated inputs
      .uo_out (uo_out),   // Dedicated outputs
      .uio_in (uio_in),   // IOs: Input path
      .uio_out(uio_out),  // IOs: Output path
      .uio_oe (uio_oe),   // IOs: Enable path (active high: 0=input, 1=output)
      .ena    (ena),      // enable - goes high when design is selected
      .clk    (clk),      // clock
      .rst_n  (rst_n)     // not reset
  );

endmodule
