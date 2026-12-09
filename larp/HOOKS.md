# Wiring `padcap.rs` into larp

The branch [`a-elkaim/larp@dualsense-padcap`](https://github.com/a-elkaim/larp/tree/dualsense-padcap) already has all of this wired in (commit [`c701bf2`](https://github.com/a-elkaim/larp/commit/c701bf2)), except the optional per-sound sends below. The steps here are for another larp branch.

Copy `padcap.rs` to `crates/larp-hle/src/modules/gameinput/padcap.rs` and add these calls. Each one is a single line. While the capture is idle, each call costs one atomic load. These calls aren't part of larp's PR: keep them on a local test branch.

| File (`crates/larp-hle/src/modules/gameinput/…`) | Where | Call |
|---|---|---|
| `../gameinput.rs` | module list | `mod padcap;` |
| `../gameinput.rs` | `set_rumble`, after the motor levels are computed | `padcap::rumble(device.index, low, high);` |
| `haptics.rs` | `install()`, first line after the `INSTALLED` check | `super::padcap::init();` |
| `haptics.rs` | `take()`: add a `capture_kind: u16` parameter (`super::padcap::K_HAPTICS` for PadHaptics, `K_SPEAKER` for the Pad group); after `ring.push(left, right)` | `super::padcap::group_frame(capture_kind, left, right);` |
| `haptics.rs` | the player loop, after the rumble wave is added to `out` and before it is copied to WASAPI | `crate::modules::gameinput::padcap::sent(out, channels, got);` |
| `playstation.rs` | `capture()`, where each trigger effect is decoded | `super::padcap::effect(ty, target, &values);` |
| `playstation.rs` | the host thread, before each HID output report is written | `crate::modules::gameinput::padcap::hid(report);` |

Optional, per-sound sends (`R_SEND`, decoded to `sends.csv`). In `haptics.rs`'s `voice_sends` wrapper (the hook on the title's `voice_sends`), before the title's function runs:

```rust
if voice != 0 && gains4 != 0 && super::padcap::on() {
    unsafe {
        let flags = *((voice + VOICE_FLAGS) as *const u8);
        let level = read_unaligned((voice + VOICE_LEVEL) as *const f32);
        if flags & VOICE_FEEDS_PAD != 0 && level > 0.0 {
            super::padcap::pad_send(
                read_unaligned((voice + VOICE_CATEGORY) as *const i16), // +0x5c0
                voice, route, level, read_unaligned(gains4 as *const [f32; 4]),
            );
        }
    }
}
```

For Xbox 1.0.2.1: `VOICE_FLAGS` +0x5cc, flag 0x10 (feeds the pad); `VOICE_LEVEL` +0x538 (linear); `VOICE_CATEGORY` +0x5c0 (i16, an index into the runtime category array `*(0x9f148e8)`, stride 0x70). On the PS5 the same index is `u16 [voice+0x226]`, into `*(0xdd548d0)`. The two arrays are in the same order.

Run with `LARP_PADCAP=1` and `LARP_PADCAP_DIR=<pad-parity-lab>/captures`.
