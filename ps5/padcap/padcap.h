/* Shared by the in-game hooks (hooks.c) and the payload (main.c). */
#pragma once

#define PADCAP_MAGIC 0x3150414344415050ull /* "PPADCAP1" */
#define RING_MAX (16ull << 20) /* first size tried; then 4 MB, 1 MB, then malloc(1 MB) */
#define CTRL_PLACEHOLDER 0x1122334455667788ull

enum {
  H_VIB = 0,    /* scePadSetVibration(handle, {u8 large, u8 small}) */
  H_TRIG = 1,   /* scePadSetTriggerEffect(handle, ScePadTriggerEffectParam 0x78 bytes) */
  H_LIGHT = 2,  /* scePadSetLightBar(handle, {r, g, b, pad}) */
  H_LRESET = 3, /* scePadResetLightBar(handle) */
  H_ATTR = 4,   /* sceAudioOut2PortSetAttributes(port, attrs, n) */
  H_COUNT = 5
};
/* Not an import: the game's own PadHaptics send (0x83587f0), reached from three call sites in
 * the voice update (0x1c57a50) that are pointed at h_send_tramp. Its slot in orig[] / calls[]. */
#define H_SEND 5

/* Record types. Ring records: 1..5. Added by the payload: 100, 101. Added by the PC: 200. */
enum {
  R_VIB = 1, R_TRIG = 2, R_LIGHT = 3, R_LRESET = 4, R_AUDIO = 5,
  R_SEND = 7, /* (6 is larp's HID report) extra = category index, a0 = voice, a1 = call site; body: struct send_body */
  R_SYNC = 100, /* a0 = tsc, a1 = PS5 realtime ns; body: counters */
  R_TEXT = 101, /* body: text */
  R_PCTIME = 200 /* a0 = tsc of the sync record, a1 = PC unix time ns at arrival */
};

/* Audio kinds (extra & 0xff), from the mixer manager [0xe7bb860]. */
enum { K_SPEAKER = 1, K_HAPTICS = 2 };
#define SPEAKER_BYTES 0x400 /* 256 frames x 1 ch x float */
#define HAPTICS_BYTES 0x800 /* 256 frames x 2 ch x float */

/* A record: header, then the body; len (whole record) is a multiple of 8. In the ring, stamp is
 * written last and equals the record's ring position + 1 once the record is complete. */
struct rec {
  unsigned long stamp;
  unsigned int len;
  unsigned short type;
  unsigned short extra;
  unsigned long tsc;
  unsigned long a0;
  unsigned long a1;
};

/* One PadHaptics send: the level the game passes (xmm0), the 4 pan gains (xmm1), the voice's
 * linear level (frame +0x7a8) and the route (r12d), all as raw float / int bits. */
struct send_body {
  unsigned int level, gain[4], voice_level, route, pad;
};

/* Lives in the zero tail of the game's data segment. */
struct ctrl {
  unsigned long magic;       /* 0x00 */
  unsigned long head;        /* 0x08 bytes reserved so far */
  unsigned long ring;        /* 0x10 ring address in the game, 0 until allocated */
  unsigned int state;        /* 0x18 0 none, 1 allocating, 2 ready, 3 mmap failed */
  unsigned int enabled;      /* 0x1c */
  unsigned long orig[8];     /* 0x20 original functions */
  unsigned long mmap_fn;     /* 0x60 libkernel mmap */
  unsigned long mgr_ptr;     /* 0x68 address of the mixer manager pointer */
  unsigned long lost;        /* 0x70 records dropped before the ring was ready */
  unsigned long calls[8];    /* 0x78 calls per hook */
  unsigned long blob_hash;   /* 0xb8 hook code identity */
  unsigned long mmap_ret;    /* 0xc0 last allocation result, for diagnosis */
  unsigned long ring_mask;   /* 0xc8 ring size - 1 (a power of two), valid once state is 2 */
  unsigned long malloc_fn;   /* 0xd0 the game's libc malloc, fallback (0 if not found) */
};
