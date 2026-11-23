# Makefile
# See https://docs.cocotb.org/en/stable/quickstart.html for more info

# defaults
SIM ?= icarus
FST ?= -fst # Use more efficient FST format
TOPLEVEL_LANG ?= verilog
SRC_DIR = $(PWD)/../src
PROJECT_SOURCES = tt_um_example.v mandelbrot_core.v gamepad_pmod.v

# Escape iterations per pixel (RTL only): make MAX_ITERATION=64 ...
# The tests read it from the environment.
MAX_ITERATION ?= 16
export MAX_ITERATION

ifneq ($(GATES),yes)

# RTL simulation. Each MAX_ITERATION gets its own build directory, because a
# parameter change alone does not trigger a rebuild.
ifeq ($(MAX_ITERATION),16)
SIM_BUILD				= sim_build/rtl
else
SIM_BUILD				= sim_build/rtl_mi$(MAX_ITERATION)
endif
VERILOG_SOURCES += $(addprefix $(SRC_DIR)/,$(PROJECT_SOURCES))
COMPILE_ARGS    += -Ptb.MAX_ITERATION=$(MAX_ITERATION)

else

# Gate level simulation:
ifneq ($(MAX_ITERATION),16)
$(error The gate-level netlist has MAX_ITERATION 16; MAX_ITERATION=$(MAX_ITERATION) is RTL only)
endif
SIM_BUILD				= sim_build/gl
COMPILE_ARGS    += -DGL_TEST
COMPILE_ARGS    += -DFUNCTIONAL
COMPILE_ARGS    += -DUSE_POWER_PINS
COMPILE_ARGS    += -DSIM
COMPILE_ARGS    += -DUNIT_DELAY=\#1
VERILOG_SOURCES += $(PDK_ROOT)/sky130A/libs.ref/sky130_fd_sc_hd/verilog/primitives.v
VERILOG_SOURCES += $(PDK_ROOT)/sky130A/libs.ref/sky130_fd_sc_hd/verilog/sky130_fd_sc_hd.v

# this gets copied in by the GDS action workflow
VERILOG_SOURCES += $(PWD)/gate_level_netlist.v

endif

# Allow sharing configuration between design and testbench via `include`:
COMPILE_ARGS 		+= -I$(SRC_DIR)

# Include the testbench sources:
VERILOG_SOURCES += $(PWD)/tb.v
TOPLEVEL = tb

# List test modules to run, separated by commas and without the .py suffix:
COCOTB_TEST_MODULES = test

# include cocotb's make rules to take care of the simulator setup
include $(shell cocotb-config --makefiles)/Makefile.sim

# Pixel-exact small frame with 64 escape iterations (RTL), about a minute.
.PHONY: max64
max64:
	$(MAKE) MAX_ITERATION=64 COCOTB_TEST_FILTER=test_max_iteration
