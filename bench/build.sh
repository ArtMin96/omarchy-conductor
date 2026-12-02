#!/bin/sh
# Build the native benchmark helpers into bench/build/ (no make required).
set -eu
cd "$(dirname "$0")"
mkdir -p build
FLAGS="-O2 -Wall -Wextra -std=c11 -D_FORTIFY_SOURCE=2 -fstack-protector-strong"
gcc $FLAGS -o build/probe probe.c
gcc $FLAGS -pthread -o build/load load.c
echo "built: $(pwd)/build/probe $(pwd)/build/load"
