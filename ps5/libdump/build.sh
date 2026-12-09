#!/bin/bash
# Builds libdump.elf. Run inside WSL Ubuntu (toolchain from ../padlog/setup-sdk.sh).
set -e
export PATH=$HOME/ps5-tools/llvm18/bin:$PATH
export PS5_PAYLOAD_SDK=$HOME/ps5-tools/ps5-payload-sdk
cd "$(dirname "$0")"
make clean all
ls -la libdump.elf
