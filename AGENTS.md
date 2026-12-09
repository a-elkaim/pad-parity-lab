# AGENTS.md: working in pad-parity-lab

This repo captures what a game sends to a DualSense on a PS5 and on a PC build, in one format, and compares them. Read `README.md` first. This file holds the rules and the conventions that aren't obvious from the code.

## Hard rules

- **Never commit game or console data.** That covers captures (`captures/`, `*.bin`, decoded folders), library dumps, eboots, exes, decompiled game code, and sound data. `.gitignore` covers the usual paths; check `git status` before every commit. Code, docs, and addresses/offsets in comments are fine.
- **Run Python with `python -I`** on anything that reads captures or dumps.
- **The PS5 and the game are the user's to run.** Prepare the payload, the commands and what to record, then ask. Never send a payload, start a capture, or launch larp on your own initiative.
- `ps5/padcap` **writes into the running game** (GOT slots, a code cave, a control block): it must be played offline, and it must restore everything on stop. `padlog`, `peek` and `libdump` are read-only. Keep them that way.
- Keep the user's console IP, paths and names out of committed files (use `<ps5-ip>`, environment variables, and paths relative to the repo).

## Building the payloads

- Toolchain: WSL Ubuntu, `bash ps5/padlog/setup-sdk.sh` (LLVM 18 + ps5-payload-sdk under `~/ps5-tools`), then `bash ps5/<tool>/build.sh`.
- `ps5/padcap/hooks.c` runs **inside the game**, from an execute-only page. It must stay position-independent with no data: no relocations, no external symbols, no `.rodata`/`.data`/`.bss` (no string literals, no switch jump tables, no float constants loaded from memory). `build.sh` enforces this. Anything the hooks need (original functions, the ring, the counters) lives in `struct ctrl`, found through the `CTRL_PLACEHOLDER` constant that `main.c` patches.
- Inline asm in `hooks.c` (`h_send_tramp`): when generating it from a script, write backslashes with care. A heredoc that turns `\n` into a real newline breaks the asm string. Check with `llvm-objdump -d hooks.o` (the build writes `hooks.dis`).
- Every address in `main.c` is for one game build. The payload checks two known constants before writing anything. Keep that check, and add one when you add addresses.

## The capture format (`ps5/padcap/padcap.h`)

- Record = `struct rec` header (stamp, len, type, extra, tsc, a0, a1) + body. `len` is a multiple of 8.
- Types:
  - 1 vibration, 2 trigger effect, 3 light bar, 4 light bar reset, 5 audio block (`extra` = kind: 1 speaker, 2 haptics; larp adds 3 haptics-sent, 4 speaker-sent);
  - **6 is larp's HID report**, 7 PadHaptics send;
  - 100 sync, 101 text, 200 PC time.
- **Adding a record type** touches four places, which must agree:
  1. `padcap.h` (type number + body struct);
  2. `hooks.c` or `main.c` (emitter);
  3. `host/padcap_decode.py` (decoder: older captures must still decode);
  4. `larp/padcap.rs` (the PC emitter, same number).
  
  Don't reuse a number.
- Capture names: `<yyyymmdd-hhmmss>-ps5cap|larpcap-<name>`. The web app pairs captures by name.

## How to compare (lessons learned)

- **Record the same short sequence on both sides,** and start with something discrete and repeatable (menu moves). That gives an exact gain (the PS5's haptics port turned out to be the Xbox build's PadHaptics mix × 10, +20.0 dB, clamped). Use gameplay sequences only after that.
- **Don't treat silences as a symptom.** In vehicles the haptics go quiet while cruising at constant speed on both consoles. Compare active windows (e.g. 100 ms windows above −60 dBFS) and medians/p90, not totals.
- **larp's rumble wave** (70 Hz left, 160 Hz right) is mixed into `haptics-sent.wav`. Notch it out (as `session_pair.py` does) or use `haptics.wav` (the game's mix before gain) when you compare the game's haptics.
- The PS5 clips: its haptics port is often saturated on impacts. Compare envelopes and clipping percentages, not just peaks.
- Different results per sound (menus +20 dB, guns +16.5..+19.5, crash ≥ +24, boat about +27) mean **a per-sound difference, not a global gain**. Look for it in the game (sound data, voice state, sends), not in the output path.
- Decide by feel with *Replay* before changing larp: replay a larp capture at another gain, power level or trigger force on the real pad, and ask the user.
- In notes and reports, keep what's **confirmed** (by a capture, code or data) separate from what's a **hypothesis**.

## Static analysis notes

- The PS5 eboot and the Xbox exe are mostly the same code. Find a function on one, then match it on the other by its constants, its call pattern or its decompiled shape. Record both addresses.
- To learn what the system does with a pad command, dump the library from the console (`ps5/libdump`) and disassemble it (`dis.py`). That's how the trigger effect encoder (`scePadSetTriggerEffect` → 24-byte buffer → ioctl) was checked to match larp's own encoding.
- Runtime state can be diffed between consoles with `ps5/peek` (PS5) and `ps5/peek/larp_peek.py` (larp) when they read the same blocks.
