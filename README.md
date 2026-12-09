# pad-parity-lab

Tools to capture **everything a game sends to a DualSense** on a PS5 and on a PC port or emulator, in one file format, and to compare the two: haptics audio, speaker audio, adaptive trigger effects, rumble, light bar, and (optionally) each sound the game feeds into the haptics mix.

It was built to bring [larp](https://github.com/larpcity/larp) (the Xbox build of GTA VI running on PC) to parity with the PS5 on a DualSense. The capture format, decoder, web app, replay and analysis scripts don't depend on any game. Only the PS5 payloads hold one title's addresses; see [Porting to another title](#porting-to-another-title).

## What's here

| Folder | What it does |
|---|---|
| `ps5/padcap/` | **PS5 capture payload** (`padcap.elf`). It hooks the game's `scePadSetVibration`, `scePadSetTriggerEffect`, `scePadSetLightBar`/`ResetLightBar` and `sceAudioOut2PortSetAttributes` imports (GOT slots), and the game's own PadHaptics send. It also records the pad speaker and haptics audio ports block by block. Everything goes into a ring buffer inside the game, which is drained and streamed to TCP 9110; a connection to 9111 stops it. It writes into the game's memory, so play offline. |
| `ps5/padlog/` | Read-only PS5 payload: it polls the game's pad objects every millisecond and logs each trigger effect, motor level and light bar change (TCP 9099). The first, simpler tool, and a cross-check for padcap. Its `setup-sdk.sh` installs the toolchain used by every payload. |
| `ps5/peek/` | Read-only PS5 payload: it reads a few globals from the game and serves them as text and binary blocks (TCP 9113). `larp_peek.py` takes the same snapshot from the Xbox title inside larp on the PC (ReadProcessMemory), so state can be diffed between the consoles. |
| `ps5/libdump/` | Read-only PS5 payload: it dumps a loaded system library's image (here `libScePad.sprx`) with its symbols (TCP 9112), for static analysis of what the system does with an effect (`dis.py`). |
| `host/` | PC side. `padcap_web.py` is a local web app (127.0.0.1:8765) that sends the payload, captures, starts and stops the larp capture, browses and plays captures and their waveforms, compares a PS5 and a larp capture, and replays a capture on a wired DualSense. Also `padcap_receive.py` (command-line receiver), `padcap_decode.py` (a `.bin` becomes WAVs and event lists), `padcap_replay.py` (haptics on channels 3/4, triggers and motors through SDL3; can change the gain, the power level and the trigger force) and `haptics_clicks.py` (finds and describes haptic events). |
| `analysis/` | Comparison scripts over decoded captures (see below). |
| `larp/` | `padcap.rs`, the capture module for larp (`LARP_PADCAP=1`) that writes the same format from the PC side, and `HOOKS.md`, where to call it from. A larp branch with it already wired in: [`a-elkaim/larp@dualsense-padcap`](https://github.com/a-elkaim/larp/tree/dualsense-padcap). |

## Requirements

- **PS5 payloads:** a PS5 that can run homebrew ELFs (an ELF loader on port 9021) and the [ps5-payload-sdk](https://github.com/ps5-payload-dev/sdk) with LLVM 18, built in WSL Ubuntu: `bash ps5/padlog/setup-sdk.sh` once, then `bash ps5/<tool>/build.sh`. `ps5/padcap/build.sh` first compiles `hooks.c` into a position-independent blob, checks it has no relocations, external symbols or data sections, and only then builds the payload.
- **Host tools:** Python 3.10+. The web app, receiver and decoder use the standard library only. The analysis scripts need `numpy`. Replay needs an `SDL3.dll` (larp ships one; set `PADCAP_SDL3`). `dis.py` needs `capstone`.
- **Run Python with `python -I`**: captures and dumps are data from another machine.

## Capturing

1. Start the web app: `python -I host/padcap_web.py`, then open http://127.0.0.1:8765.
2. **PS5:** enter the console's IP and press *Start capture* (it sends `ps5/padcap/padcap.elf` to the ELF loader and receives the stream), play the sequence, then *Stop capture*. Without the web app, use `ps5/padcap/send-payload.ps1 -Ps5 <ip>`, `host/padcap_receive.py <ip>` and `ps5/padcap/stop-capture.ps1 -Ps5 <ip>`.
3. **larp:** run a larp build that includes `larp/padcap.rs` (build the [`dualsense-padcap`](https://github.com/a-elkaim/larp/tree/dualsense-padcap) branch, or wire it in yourself with `larp/HOOKS.md`), with `LARP_PADCAP=1` and `LARP_PADCAP_DIR=<this repo>/captures`. The capture stays idle until the web app's *Start larp capture* (through `larpcap.ctl` / `larpcap.state` in that folder).
4. Captures are saved as `captures/<yyyymmdd-hhmmss>-ps5cap|larpcap-<name>.bin` (or `$PADCAP_CAPTURES`) and decoded into a folder of the same name:
   - `haptics.wav`: the haptics port, 2 ch float32 48 kHz (what drives the actuators);
   - `speaker.wav`: the speaker port, mono;
   - `events.txt` / `events.jsonl`: vibration, trigger effects (as `ScePadTriggerEffectParam`) and light bar;
   - `audio-blocks.csv`;
   - `sends.csv`: each sound sent to the haptics mix (category, route, level, pan gains), with the send hook;
   - from larp also `haptics-sent.wav` / `speaker-sent.wav` (what larp handed WASAPI, after gain and the rumble wave) and `hid.txt` (each HID output report).

Record **the same short sequence on both** (same menu moves, the same action), and name both captures alike.

## Comparing

| Script | Question it answers |
|---|---|
| `analysis/compare_caps.py PS5 LARP` | Levels, spectra and event shapes of two captures of the same sequence. |
| `analysis/align_clicks.py PS5 LARP` | Aligns discrete events and fits PS5 = clip(g × larp). This is how the global haptics gain (+20.0 dB) was found. |
| `analysis/fit_events.py PS5 LARP` | The same gain fit, per event (one gain per sound). |
| `analysis/boat_compare.py PS5 LARP` | Gameplay that isn't sample-identical: motors, trigger effects, haptics and speaker levels over time. |
| `analysis/session_summary.py DIR...` | One line set per capture: active time, median/p90/peak level, L−R balance, spectrum share per band, rumble and trigger statistics. |
| `analysis/session_pair.py PS5 LARP [p0 p1 l0 l1]` | Per-second level timeline with trigger and rumble events, and optionally a matched segment's level and per-band difference. It removes larp's 70/160 Hz rumble tones first. |
| `analysis/rumble_share.py DIR...` | How much of the haptics energy is larp's rumble wave (70 Hz left, 160 Hz right). |
| `analysis/impact_spectrum.py DIR...` | Finds the strong events (impacts, shots): length, peak, RMS, clipping and energy per band. |
| `analysis/compare_effects.py PS5_PADLOG [LARP_LOG]` | Distinct trigger effects on each side, and the DualSense bytes larp encodes for them. |
| `host/haptics_clicks.py haptics.wav` | Lists the haptic events of one capture and saves the distinct shapes. |

The web app's *Replay* plays any capture on a wired pad: a larp capture's game mix at another gain, without the rumble wave, or at another motor power level or trigger force. Use it to decide by feel without the game. Two of the larp fixes were found this way.

## Porting to another title

Only the PS5 payloads know the game. In `ps5/padcap/main.c` (and the other payloads' `main.c`):

- `TITLE_ID`, and the two constants checked in the eboot before anything is written (`CHECK_ONE`, `CHECK_65535`): the payload refuses another build.
- `GOT[]`: the import slots of the five hooked functions. Find them from the eboot's relocation table by NID.
- `CAVE`/`CAVE_END`: unused padding at the end of the code segment, for the hook blob. `CTRL`: an unused zero tail of the data segment, for the control block.
- `MGR_PTR`: the game's audio mixer manager, which tells the speaker port from the haptics port. Without it, tell them apart by `sceAudioOut2PortSetAttributes` / channel count.
- `SEND_FN` / `SEND_SITES[]` (optional): the engine's "send this voice to the haptics mix" function and its call sites. Leave the list empty to skip per-sound logging.

The record format (`ps5/padcap/padcap.h`) and everything under `host/` and `analysis/` are game-independent. A PC port gets the same format by emitting the same records (`larp/padcap.rs` is a complete example in Rust).
