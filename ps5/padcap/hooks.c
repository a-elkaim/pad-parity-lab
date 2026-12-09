/* In-game hooks, copied into the padding at the end of the eboot's code segment.
 * Rules for this file: no data, no rodata, no calls outside the file (the code page is
 * execute-only and nothing is relocated). All state is in struct ctrl, whose address is an
 * immediate the payload patches in. Build: see build.sh (checks there are no relocations). */
#include "padcap.h"

typedef unsigned long u64;
typedef unsigned int u32;
typedef unsigned short u16;
typedef unsigned char u8;

static inline __attribute__((always_inline)) struct ctrl *C(void) {
  struct ctrl *p;
  __asm__("movabsq $0x1122334455667788, %0" : "=r"(p));
  return p;
}

static inline __attribute__((always_inline)) u64 tsc(void) {
  u32 lo, hi;
  __asm__ volatile("rdtsc" : "=a"(lo), "=d"(hi));
  return ((u64)hi << 32) | lo;
}

static inline __attribute__((always_inline)) void cpy(void *d, const void *s, u64 n) {
  __asm__ volatile("rep movsb" : "+D"(d), "+S"(s), "+c"(n) : : "memory");
}

static void put(u8 *ring, u64 mask, u64 pos, const void *src, u64 n) {
  u64 off = pos & mask;
  u64 first = mask + 1 - off;
  if (first > n) first = n;
  cpy(ring + off, src, first);
  if (n > first) cpy(ring, (const u8 *)src + first, n - first);
}

static int ready(struct ctrl *c) {
  u32 s = __atomic_load_n(&c->state, __ATOMIC_ACQUIRE);
  if (s == 2) return 1;
  if (s == 0 && __sync_bool_compare_and_swap(&c->state, 0, 1)) {
    typedef long (*mmap_t)(u64, u64, int, int, int, long);
    typedef long (*malloc_t)(u64);
    long r = -1;
    u64 size = RING_MAX;
    for (; size >= (1ul << 20); size >>= 2) {
      r = ((mmap_t)c->mmap_fn)(0, size, 3 /* RW */, 0x1002 /* ANON|PRIVATE */, -1, 0);
      if (r != -1 && r != 0) break;
    }
    if ((r == -1 || r == 0) && c->malloc_fn) {
      size = 1ul << 20;
      r = ((malloc_t)c->malloc_fn)(size);
    }
    c->mmap_ret = (u64)r;
    if (r == -1 || r == 0) {
      __atomic_store_n(&c->state, 3, __ATOMIC_RELEASE);
      return 0;
    }
    c->ring = (u64)r;
    c->ring_mask = size - 1;
    __atomic_store_n(&c->state, 2, __ATOMIC_RELEASE);
    return 1;
  }
  return 0;
}

static __attribute__((noinline)) void emit(u16 type, u16 extra, u64 a0, u64 a1, const void *p1,
                                           u64 n1, const void *p2, u64 n2) {
  struct ctrl *c = C();
  if (!c->enabled) return;
  if (!ready(c)) {
    __sync_fetch_and_add(&c->lost, 1);
    return;
  }
  u64 len = (sizeof(struct rec) + n1 + n2 + 7) & ~7ul;
  u64 pos = __sync_fetch_and_add(&c->head, len);
  u8 *ring = (u8 *)c->ring;
  u64 mask = c->ring_mask;
  struct rec h;
  h.stamp = 0;
  h.len = (u32)len;
  h.type = type;
  h.extra = extra;
  h.tsc = tsc();
  h.a0 = a0;
  h.a1 = a1;
  put(ring, mask, pos + 8, (const u8 *)&h + 8, sizeof(h) - 8);
  if (n1) put(ring, mask, pos + sizeof(h), p1, n1);
  if (n2) put(ring, mask, pos + sizeof(h) + n1, p2, n2);
  __atomic_store_n((u64 *)(ring + (pos & mask)), pos + 1, __ATOMIC_RELEASE);
}

typedef int (*fn1)(u64);
typedef int (*fn2)(u64, u64);
typedef int (*fn3)(u64, u64, u64);

int h_vib(u64 handle, const u8 *p) {
  struct ctrl *c = C();
  __sync_fetch_and_add(&c->calls[H_VIB], 1);
  if (p) emit(R_VIB, 0, (u32)handle, 0, p, 2, 0, 0);
  return ((fn2)c->orig[H_VIB])(handle, (u64)p);
}

int h_trig(u64 handle, const u8 *p) {
  struct ctrl *c = C();
  __sync_fetch_and_add(&c->calls[H_TRIG], 1);
  if (p) emit(R_TRIG, 0, (u32)handle, 0, p, 0x78, 0, 0);
  return ((fn2)c->orig[H_TRIG])(handle, (u64)p);
}

int h_light(u64 handle, const u8 *p) {
  struct ctrl *c = C();
  __sync_fetch_and_add(&c->calls[H_LIGHT], 1);
  if (p) emit(R_LIGHT, 0, (u32)handle, 0, p, 4, 0, 0);
  return ((fn2)c->orig[H_LIGHT])(handle, (u64)p);
}

int h_lreset(u64 handle) {
  struct ctrl *c = C();
  __sync_fetch_and_add(&c->calls[H_LRESET], 1);
  emit(R_LRESET, 0, (u32)handle, 0, 0, 0, 0, 0);
  return ((fn1)c->orig[H_LRESET])(handle);
}

struct attr {
  u32 id;
  u32 pad;
  const void *value;
  u64 size;
};

/* Only the pad speaker and pad haptics ports are recorded: their attributes (id, size, first 8
 * bytes of the value) and, for attribute 0 (the PCM buffer pointer), the block itself. */
int h_attr(u64 port, const struct attr *a, u64 n) {
  struct ctrl *c = C();
  __sync_fetch_and_add(&c->calls[H_ATTR], 1);
  u64 mgr = c->mgr_ptr ? *(volatile u64 *)c->mgr_ptr : 0;
  u32 kind = 0;
  u64 bytes = 0;
  if (mgr && a && c->enabled) {
    if (port == *(volatile u64 *)(mgr + 0x3cf08)) {
      kind = K_SPEAKER;
      bytes = SPEAKER_BYTES;
    } else if (port == *(volatile u64 *)(mgr + 0x3cf30)) {
      kind = K_HAPTICS;
      bytes = HAPTICS_BYTES;
    }
  }
  if (kind) {
    u64 sum[8]; /* up to 4 attributes x (id | size << 32, value) */
    u32 m = (u32)n > 4 ? 4 : (u32)n;
    const void *pcm = 0;
    for (u32 i = 0; i < m; i++) {
      u64 v = 0;
      u64 sz = a[i].size;
      if (a[i].value && sz && sz <= 8) cpy(&v, a[i].value, sz);
      sum[2 * i] = (u64)a[i].id | (sz << 32);
      sum[2 * i + 1] = v;
      if (a[i].id == 0 && sz == 8 && v) pcm = (const void *)v;
    }
    emit(R_AUDIO, (u16)(kind | (m << 8)), port, n, sum, 16ul * m, pcm, pcm ? bytes : 0);
  }
  return ((fn3)c->orig[H_ATTR])(port, (u64)a, n);
}

/* The PadHaptics send (0x83587f0) as the voice update calls it: edi = submix id, rsi = send
 * list, xmm0 = level, xmm1 = 4 pan gains; rbx = the voice update's frame, r12d = the route.
 * The trampoline saves every argument register, hands rbx, r12, xmm0/xmm1 and the return address
 * to h_send, restores them and jumps to the real function, which returns to the call site. */
static __attribute__((used, noinline)) void h_send(u64 frame, u64 r12, const u32 *x, u64 ret) {
  struct ctrl *c = C();
  __sync_fetch_and_add(&c->calls[H_SEND], 1);
  if (!c->enabled) return;
  u64 voice = *(volatile u64 *)(frame + 0x48);
  u32 cat = 0xffff;
  if (voice >= 0x100000000ul && voice < 0x10000000000ul && !(voice & 7))
    cat = *(volatile unsigned short *)(voice + 0x226);
  struct send_body b;
  b.level = x[0];
  b.gain[0] = x[4];
  b.gain[1] = x[5];
  b.gain[2] = x[6];
  b.gain[3] = x[7];
  b.voice_level = *(volatile u32 *)(frame + 0x7a8);
  b.route = (u32)r12;
  b.pad = 0;
  emit(R_SEND, (u16)cat, voice, ret, &b, sizeof(b), 0, 0);
}

__asm__(
    ".text\n"
    ".globl h_send_tramp\n"
    ".type h_send_tramp,@function\n"
    "h_send_tramp:\n"
    "  pushq %rbp\n"
    "  movq %rsp, %rbp\n"
    "  pushq %rdi\n"
    "  pushq %rsi\n"
    "  pushq %rdx\n"
    "  pushq %rcx\n"
    "  pushq %r8\n"
    "  pushq %r9\n"
    "  pushq %r10\n"
    "  pushq %r11\n"
    "  pushq %rax\n"
    "  subq $0x48, %rsp\n"
    "  movups %xmm0, 0x00(%rsp)\n"
    "  movups %xmm1, 0x10(%rsp)\n"
    "  movups %xmm2, 0x20(%rsp)\n"
    "  movups %xmm3, 0x30(%rsp)\n"
    "  movq %rbx, %rdi\n"
    "  movq %r12, %rsi\n"
    "  movq %rsp, %rdx\n"
    "  movq 8(%rbp), %rcx\n"
    "  call h_send\n"
    "  movups 0x00(%rsp), %xmm0\n"
    "  movups 0x10(%rsp), %xmm1\n"
    "  movups 0x20(%rsp), %xmm2\n"
    "  movups 0x30(%rsp), %xmm3\n"
    "  addq $0x48, %rsp\n"
    "  popq %rax\n"
    "  popq %r11\n"
    "  popq %r10\n"
    "  popq %r9\n"
    "  popq %r8\n"
    "  popq %rcx\n"
    "  popq %rdx\n"
    "  popq %rsi\n"
    "  popq %rdi\n"
    "  popq %rbp\n"
    "  movabsq $0x1122334455667788, %r11\n"
    "  jmpq *0x48(%r11)\n"
    ".size h_send_tramp, .-h_send_tramp\n");
