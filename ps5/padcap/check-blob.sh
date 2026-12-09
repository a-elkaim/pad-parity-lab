# Disassembles hooks.o: counts the control-block placeholders, lists RIP-relative operands and calls.
export PATH=$HOME/ps5-tools/llvm18/bin:$PATH
cd "$(dirname "$0")"
llvm-objdump -d --no-show-raw-insn hooks.o > hooks.dis
echo "placeholders: $(grep -c 0x1122334455667788 hooks.dis)"
echo "rip-relative: $(grep -c 'rip' hooks.dis)"
echo "calls:"; grep -E 'call|jmp.*\*' hooks.dis
echo "rdtsc: $(grep -c rdtsc hooks.dis)"
