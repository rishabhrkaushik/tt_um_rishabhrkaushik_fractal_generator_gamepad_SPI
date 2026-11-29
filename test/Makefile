# Test entry point: cocotb + Icarus Verilog (tests 1-10), Verilator (test 11).
# See README.md, and the "Simulation Testing" pages of the project wiki.
#
# Plain `make`, like CI, runs every test bench in TBS but not test 11.
#
#   make                      SPI unit tests + chip tests 1-10 (~25 s)
#   make TB=chip              chip tests 1-10 only
#   make TB=chip COCOTB_TEST_FILTER=test_06     one chip test
#   make TB=spi               SPI slave unit tests only
#   make streams              test 11: full-size frames (Verilator, ~3 min)
#   make streams STREAM_ARGS=--all              every full-size frame (~18 min)
#   make FULL=1               everything, test 11 included
#   make TB=spi TRACE=1       SPI unit tests, logging every SCK edge
#   make GATES=yes            gate level, as the Tiny Tapeout GL job runs it:
#                             the chip smoke test only
#   make clean
#
# With TB=..., results go to results.xml. Plain `make` runs each test bench
# (and test 11 with FULL=1) and combines their results into results.xml; it
# fails if any test failed. Waveforms: tb.fst (TB=chip), tb_spi_slave.fst
# (TB=spi); test 11 writes frames to test_stream/out/.

SIM ?= icarus
TOPLEVEL_LANG ?= verilog
FST ?= -fst
SRC_DIR = $(CURDIR)/../src
PROJECT_SOURCES = tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI.v \
                  mandelbrot_core.v gamepad_pmod.v spi_slave.v

# Passed to the tests through the environment.
FULL ?= 0
TRACE ?= 0
export FULL TRACE

# Test benches that plain `make` runs.
ifeq ($(GATES),yes)
TBS ?= chip
else
TBS ?= spi chip
endif

# FULL=1 adds test 11 (RTL only).
RUN_STREAMS =
ifneq ($(FULL),0)
ifneq ($(GATES),yes)
RUN_STREAMS = 1
endif
endif

ifeq ($(TB),)
# ---------------------------------------------------------------------------
# No TB: run every test bench in TBS (and test 11 with FULL=1), then combine
# the results. Everything runs even if something earlier failed (a failed
# test or a build error), so results.xml covers it all; then fail.
# ---------------------------------------------------------------------------
.PHONY: all clean streams
all:
	@rm -f results.xml sim_build/results_*.xml
	@status=0; for tb in $(TBS); do \
	  echo "=== TB=$$tb ==="; \
	  $(MAKE) --no-print-directory TB=$$tb \
	    COCOTB_RESULTS_FILE=sim_build/results_$$tb.xml || status=1; \
	done; \
	$(if $(RUN_STREAMS),$(MAKE) --no-print-directory streams || status=1;) \
	python -m cocotb_tools.combine_results -i 'results_.*\.xml' \
	  -o results.xml sim_build || status=1; \
	exit $$status

# Test 11: full-size frames recorded from the SPI stream (Verilator
# harness, test_stream/test_stream.py), as a pytest test with JUnit results.
streams:
	@mkdir -p sim_build
	python -m pytest -s -q -p no:cacheprovider test_stream/test_stream.py \
	  --junitxml=sim_build/results_streams.xml

clean:
	rm -rf sim_build results.xml

else
# ---------------------------------------------------------------------------
# One test bench.
# ---------------------------------------------------------------------------
COMPILE_ARGS += -I$(SRC_DIR)

ifeq ($(TB),spi)
ifeq ($(GATES),yes)
$(error TB=spi tests src/spi_slave.v itself; at gate level use TB=chip)
endif
# src/spi_slave.v alone; cocotb plays the SPI master and the clk domain.
COCOTB_TOPLEVEL = tb_spi_slave
VERILOG_SOURCES = $(SRC_DIR)/spi_slave.v $(CURDIR)/spi/tb_spi_slave.v
COCOTB_TEST_MODULES ?= test_spi_slave
SIM_BUILD = sim_build/spi
export PYTHONPATH := $(CURDIR)/spi:$(PYTHONPATH)

else ifeq ($(TB),chip)
# The whole chip through its pins (Tiny Tapeout layout). RTL: tests 1-10
# (chip/test_chip.py). Gate level: the smoke test, which only uses pins.
COCOTB_TOPLEVEL = tb
ifneq ($(GATES),yes)
SIM_BUILD = sim_build/chip_rtl
VERILOG_SOURCES = $(addprefix $(SRC_DIR)/,$(PROJECT_SOURCES))
COCOTB_TEST_MODULES ?= test_chip
else
SIM_BUILD = sim_build/chip_gl
COMPILE_ARGS += -DGL_TEST
COMPILE_ARGS += -DFUNCTIONAL
COMPILE_ARGS += -DUSE_POWER_PINS
COMPILE_ARGS += -DSIM
COMPILE_ARGS += -DUNIT_DELAY=\#1
VERILOG_SOURCES += $(PDK_ROOT)/sky130A/libs.ref/sky130_fd_sc_hd/verilog/primitives.v
VERILOG_SOURCES += $(PDK_ROOT)/sky130A/libs.ref/sky130_fd_sc_hd/verilog/sky130_fd_sc_hd.v
# Copied in by the GDS action workflow.
VERILOG_SOURCES += $(CURDIR)/gate_level_netlist.v
COCOTB_TEST_MODULES ?= test_chip_smoke
endif
VERILOG_SOURCES += $(CURDIR)/tb.v
# test/ holds the shared helpers (mandel_model.py, tt_drivers.py).
export PYTHONPATH := $(CURDIR)/chip:$(CURDIR):$(PYTHONPATH)

else
$(error Unknown TB=$(TB); test benches: spi chip)
endif

include $(shell cocotb-config --makefiles)/Makefile.sim
endif

# Disabled (superseded by the tests above; every @cocotb.test in them is
# commented out, see README.md): test_1_spi, test_2_gamepad,
# test_3_small_views, test_spi and test, on the chip test bench, e.g.
#   make TB=chip COCOTB_TEST_MODULES=test_1_spi
