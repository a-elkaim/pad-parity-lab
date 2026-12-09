#!/bin/bash
# Builds john-tornblom's PS5 payload SDK from source into ~/ps5-tools/ps5-payload-sdk (no sudo),
# with the LLVM 18 release unpacked in ~/ps5-tools/llvm18. Run inside WSL Ubuntu.
set -e
T=$HOME/ps5-tools
export PATH=$T/llvm18/bin:$PATH
[ -d $T/sdk-src ] || git clone --depth 1 https://github.com/ps5-payload-dev/sdk.git $T/sdk-src
cd $T/sdk-src
make DESTDIR=$T/ps5-payload-sdk install > $T/sdk-build.log 2>&1 || { tail -30 $T/sdk-build.log; exit 1; }
tail -3 $T/sdk-build.log
ls $T/ps5-payload-sdk
