CC ?= gcc
CFLAGS ?= -O2 -Wall -Wextra -std=c11 -D_FORTIFY_SOURCE=2 -fstack-protector-strong
BUILD := build

all: $(BUILD)/probe $(BUILD)/load

$(BUILD)/probe: probe.c | $(BUILD)
	$(CC) $(CFLAGS) -o $@ $<

$(BUILD)/load: load.c | $(BUILD)
	$(CC) $(CFLAGS) -pthread -o $@ $<

$(BUILD):
	mkdir -p $(BUILD)

clean:
	rm -rf $(BUILD)

.PHONY: all clean
