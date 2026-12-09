/* padcap: captures everything GTA VI (01.002.001) sends to the DualSense on the PS5:
 *   - scePadSetVibration (classic rumble), scePadSetTriggerEffect (adaptive triggers),
 *     scePadSetLightBar / scePadResetLightBar;
 *   - the audio blocks of the pad speaker port and the pad haptics port (sceAudioOut2,
 *     256 frames of float at 48 kHz per block: speaker mono, haptics 2 channels).
 *
 * How: it copies small hooks (hooks.c) into the unused padding at the end of the game's code
 * segment, a control block into the unused zero tail of its data segment, and points five of the
 * game's import slots (GOT) at the hooks. Each hook stamps a record into a 16 MB ring buffer
 * (allocated inside the game on first use) and calls the real function. This payload drains the
 * ring, saves it to /data/padcap/ and streams it to TCP port 9110.
 * Stop: connect to TCP port 9111 (stop-capture.ps1), or quit the game. Stopping restores the
 * original import slots.
 * It writes into the game's memory: play offline.
 */
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <sys/types.h>
#include <sys/user.h>
#include <time.h>
#include <unistd.h>

#include <ps5/kernel.h>
#include <ps5/klog.h>

#include "hookblob.h"
#include "padcap.h"

#define TITLE_ID "PPSA38500"
#define PORT_DATA 9110
#define PORT_STOP 9111

/* eboot addresses, 01.002.001 */
#define CHECK_ONE 0x9c7a2dc   /* 1.0f */
#define CHECK_65535 0x9c7e508 /* 65535.0f */
#define CAVE 0x8f6a600        /* code segment ends at 0x8f6a5b8; its last 16K page at 0x8f6c000 */
#define CAVE_END 0x8f6c000
#define CTRL 0xe7c5600        /* data segment ends at 0xe7c54e8; its last page at 0xe7c8000 */
#define CTRL_CHECK 0x800      /* bytes that must be zero (or ours) before use */
#define MGR_PTR 0xe7bb860     /* audio mixer manager pointer */
/* The PadHaptics send and its three calls in the voice update (0x1c57a50): each `call rel32`
 * (e8) is pointed at h_send_tramp, which logs the send (R_SEND) and goes on to the function. */
#define SEND_FN 0x83587f0
static const uint64_t SEND_SITES[] = {0x1c5eb16, 0x1c5ecea, 0x1c5ee71};
#define N_SEND_SITES (sizeof(SEND_SITES) / sizeof(SEND_SITES[0]))
static bool send_hooked[N_SEND_SITES];
static const uint64_t GOT[H_COUNT] = {
    [H_VIB] = 0xa3ea7a8, [H_TRIG] = 0xa3ea7a0, [H_LIGHT] = 0xa3ea7b0, [H_LRESET] = 0xa3ea7b8,
    [H_ATTR] = 0xa3ea540};
static const char *const HOOK_NAME[H_COUNT] = {"scePadSetVibration", "scePadSetTriggerEffect",
                                               "scePadSetLightBar", "scePadResetLightBar",
                                               "sceAudioOut2PortSetAttributes"};
static const uint64_t HOOK_OFF[H_COUNT] = {OFF_h_vib, OFF_h_trig, OFF_h_light, OFF_h_lreset,
                                           OFF_h_attr};

typedef struct app_info {
  uint32_t app_id;
  uint64_t unknown1;
  uint32_t app_type;
  char title_id[10];
  char unknown2[0x3c];
} app_info_t;
int sceKernelGetAppInfo(pid_t pid, app_info_t *info);

typedef struct notify_request {
  int type, req_id, priority, msg_id, target_id, user_id, unk1, unk2, app_id, error_num, unk3;
  char use_icon_image_uri;
  char message[1024];
  char icon_uri[1024];
  char unk[1024];
} notify_request_t;
int sceKernelSendNotificationRequest(int, notify_request_t *, size_t, int);
uint64_t sceKernelGetTscFrequency(void);
uint64_t sceKernelReadTsc(void);

static FILE *g_file;
static int g_server = -1, g_stop = -1, g_client = -1;
static pid_t g_pid = -1;
static intptr_t g_base;

static void notify(const char *fmt, ...) {
  notify_request_t req;
  memset(&req, 0, sizeof(req));
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(req.message, sizeof(req.message), fmt, ap);
  va_end(ap);
  sceKernelSendNotificationRequest(0, &req, sizeof(req), 0);
}

/* ---- output: records to the file and the TCP client ---- */
static void out(const void *p, size_t n) {
  if (g_file) fwrite(p, 1, n, g_file);
  if (g_client >= 0) {
    const char *c = p;
    int stalls = 0;
    while (n) {
      ssize_t k = send(g_client, c, n, 0);
      if (k <= 0) {
        if (k < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK || errno == ENOBUFS) &&
            ++stalls < 4000) { /* send buffer full: wait, up to 2 s */
          usleep(500);
          continue;
        }
        close(g_client);
        g_client = -1;
        break;
      }
      stalls = 0;
      c += k;
      n -= (size_t)k;
    }
  }
}

static void out_rec(uint16_t type, uint64_t a0, uint64_t a1, const void *body, size_t n) {
  struct rec h;
  memset(&h, 0, sizeof(h));
  h.len = (uint32_t)((sizeof(h) + n + 7) & ~7ul);
  h.type = type;
  h.tsc = sceKernelReadTsc();
  h.a0 = a0;
  h.a1 = a1;
  out(&h, sizeof(h));
  if (n) out(body, n);
  static const char zero[8];
  if (h.len > sizeof(h) + n) out(zero, h.len - sizeof(h) - n);
}

static void logline(const char *fmt, ...) {
  char line[512];
  va_list ap;
  va_start(ap, fmt);
  int n = vsnprintf(line, sizeof(line), fmt, ap);
  va_end(ap);
  if (n < 0) return;
  if (n >= (int)sizeof(line)) n = sizeof(line) - 1;
  klog_printf("padcap: %s\n", line);
  out_rec(R_TEXT, 0, 0, line, (size_t)n + 1);
}

static void stream_header(void) {
  struct {
    char magic[8];
    uint64_t tsc_freq, base, ring_size;
  } h = {{'P', 'A', 'D', 'C', 'A', 'P', '1', 0}, sceKernelGetTscFrequency(), (uint64_t)g_base,
         RING_MAX};
  if (g_client >= 0) {
    FILE *keep = g_file;
    g_file = NULL;
    out(&h, sizeof(h));
    g_file = keep;
  }
}

static int listen_on(int port) {
  int s = socket(AF_INET, SOCK_STREAM, 0);
  if (s < 0) return -1;
  int yes = 1;
  setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
  struct sockaddr_in a;
  memset(&a, 0, sizeof(a));
  a.sin_family = AF_INET;
  a.sin_port = htons(port);
  a.sin_addr.s_addr = htonl(INADDR_ANY);
  if (bind(s, (struct sockaddr *)&a, sizeof(a)) || listen(s, 2)) {
    close(s);
    return -1;
  }
  fcntl(s, F_SETFL, O_NONBLOCK);
  return s;
}

/* Returns true when a stop was asked. A new data client replaces the old one. */
static bool poll_sockets(void) {
  if (g_server >= 0) {
    int c = accept(g_server, NULL, NULL);
    if (c >= 0) {
      if (g_client >= 0) close(g_client);
      int fl = fcntl(c, F_GETFL);
      fcntl(c, F_SETFL, fl & ~O_NONBLOCK);
      int zero = 0;
      ioctl(c, FIONBIO, &zero);
      int sndbuf = 1 << 20;
      setsockopt(c, SOL_SOCKET, SO_SNDBUF, &sndbuf, sizeof(sndbuf));
      int one = 1;
      setsockopt(c, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
      g_client = c;
      stream_header();
      logline("client connected");
    }
  }
  if (g_stop >= 0) {
    int c = accept(g_stop, NULL, NULL);
    if (c >= 0) {
      close(c);
      return true;
    }
  }
  return false;
}

/* ---- the game ---- */
static bool base_ok(pid_t pid, intptr_t base) {
  float one = 0, max = 0;
  if (!base) return false;
  if (kernel_proc_copyout(pid, base + CHECK_ONE, &one, 4)) return false;
  if (kernel_proc_copyout(pid, base + CHECK_65535, &max, 4)) return false;
  return one == 1.0f && max == 65535.0f;
}

static pid_t find_game(intptr_t *base_out) {
  int mib[4] = {CTL_KERN, KERN_PROC, KERN_PROC_PROC, 0};
  size_t size = 0;
  if (sysctl(mib, 4, NULL, &size, NULL, 0)) return -1;
  size += 64 * 1024;
  void *buf = malloc(size);
  if (!buf) return -1;
  pid_t found = -1;
  if (!sysctl(mib, 4, buf, &size, NULL, 0)) {
    for (char *p = buf; p < (char *)buf + size;) {
      struct kinfo_proc *ki = (struct kinfo_proc *)p;
      if (ki->ki_structsize <= 0) break;
      p += ki->ki_structsize;
      app_info_t info;
      memset(&info, 0, sizeof(info));
      int r = sceKernelGetAppInfo(ki->ki_pid, &info);
      bool named = strstr(ki->ki_comm, "eboot") != NULL;
      bool titled = !r && !strncmp(info.title_id, TITLE_ID, strlen(TITLE_ID));
      if (!named && !titled) continue;
      intptr_t base = kernel_dynlib_mapbase_addr(ki->ki_pid, 0);
      if (!base_ok(ki->ki_pid, base)) {
        uint32_t handle = 0;
        base = 0;
        if (!kernel_dynlib_handle(ki->ki_pid, "eboot.bin", &handle))
          base = kernel_dynlib_mapbase_addr(ki->ki_pid, handle);
      }
      if (base_ok(ki->ki_pid, base)) {
        *base_out = base;
        found = ki->ki_pid;
        break;
      }
    }
  }
  free(buf);
  return found;
}

static bool alive(void) { return kernel_get_proc(g_pid) != 0; }

static uint64_t rd64(uint64_t addr) {
  uint64_t v = 0;
  kernel_proc_copyout(g_pid, (intptr_t)addr, &v, 8);
  return v;
}

static int wr64(uint64_t addr, uint64_t v) {
  return kernel_proc_copyin(g_pid, &v, (intptr_t)addr, 8);
}

static uint64_t blob_hash(const uint8_t *b, size_t n) {
  uint64_t h = 1469598103934665603ull;
  for (size_t i = 0; i < n; i++) h = (h ^ b[i]) * 1099511628211ull;
  return h;
}

static intptr_t find_mmap(void) {
  static const char *const libs[] = {"libkernel.sprx", "libkernel_web.sprx",
                                     "libkernel_sys.sprx"};
  for (int i = 0; i < 3; i++) {
    uint32_t h = 0;
    if (kernel_dynlib_handle(g_pid, libs[i], &h)) continue;
    intptr_t f = kernel_dynlib_dlsym(g_pid, h, "mmap");
    if (f) {
      logline("mmap at %#lx (%s)", (long)f, libs[i]);
      return f;
    }
  }
  return 0;
}

static intptr_t find_malloc(void) {
  static const char *const libs[] = {"libSceLibcInternal.sprx", "libc.sprx"};
  for (int i = 0; i < 2; i++) {
    uint32_t h = 0;
    if (kernel_dynlib_handle(g_pid, libs[i], &h)) continue;
    intptr_t f = kernel_dynlib_dlsym(g_pid, h, "malloc");
    if (f) {
      logline("malloc at %#lx (%s), the fallback", (long)f, libs[i]);
      return f;
    }
  }
  logline("no malloc found (only mmap will be tried)");
  return 0;
}

static bool hooked[H_COUNT];

static int32_t rel_to(uint64_t site, uint64_t target) { return (int32_t)(target - (site + 5)); }

static void unhook_sends(void) {
  for (size_t i = 0; i < N_SEND_SITES; i++) {
    if (!send_hooked[i]) continue;
    uint64_t site = g_base + SEND_SITES[i];
    int32_t rel = rel_to(site, g_base + SEND_FN);
    if (kernel_proc_copyin(g_pid, &rel, site + 1, 4))
      logline("ERROR restoring send call %#lx", (long)SEND_SITES[i]);
    else
      send_hooked[i] = false;
  }
}

/* Points the send calls at the trampoline. Each site must hold `call SEND_FN` (or already the
 * trampoline); nothing is written unless all do. */
static void hook_sends(void) {
  uint64_t tramp = g_base + CAVE + OFF_h_send_tramp;
  for (size_t i = 0; i < N_SEND_SITES; i++) {
    uint64_t site = g_base + SEND_SITES[i];
    uint8_t b[5];
    if (kernel_proc_copyout(g_pid, site, b, 5) || b[0] != 0xe8) {
      logline("ERROR send call %#lx: not a call; send log off", (long)SEND_SITES[i]);
      return;
    }
    int32_t rel;
    memcpy(&rel, b + 1, 4);
    if (rel != rel_to(site, g_base + SEND_FN) && rel != rel_to(site, tramp)) {
      logline("ERROR send call %#lx calls %#lx; send log off", (long)SEND_SITES[i],
              (long)(site + 5 + rel - g_base));
      return;
    }
  }
  int n = 0;
  for (size_t i = 0; i < N_SEND_SITES; i++) {
    uint64_t site = g_base + SEND_SITES[i];
    int32_t rel = rel_to(site, tramp), back = 0;
    if (kernel_proc_copyin(g_pid, &rel, site + 1, 4) ||
        kernel_proc_copyout(g_pid, site + 1, &back, 4) || back != rel) {
      logline("ERROR cannot point send call %#lx at the hook", (long)SEND_SITES[i]);
      continue;
    }
    send_hooked[i] = true;
    n++;
  }
  logline("PadHaptics send log: %d of %d calls hooked", n, (int)N_SEND_SITES);
}

static void unhook(const struct ctrl *c) {
  unhook_sends();
  for (int i = 0; i < H_COUNT; i++) {
    if (!hooked[i]) continue;
    if (wr64(g_base + GOT[i], c->orig[i]))
      logline("ERROR restoring %s", HOOK_NAME[i]);
    else
      hooked[i] = false;
  }
  wr64(g_base + CTRL + offsetof(struct ctrl, enabled), 0);
}

/* Installs (or re-enables) the hooks. Returns false, with a log line, if anything is off. */
static bool install(struct ctrl *c) {
  uint64_t cave = g_base + CAVE, ctrl_addr = g_base + CTRL;
  if (HOOK_LEN > CAVE_END - CAVE) {
    logline("ERROR hook code %u bytes > cave %u", (unsigned)HOOK_LEN, (unsigned)(CAVE_END - CAVE));
    return false;
  }
  /* The hook code with the control block's address patched in. */
  static uint8_t code[CAVE_END - CAVE];
  memcpy(code, HOOK_BLOB, HOOK_LEN);
  int patched = 0;
  for (size_t i = 0; i + 8 <= HOOK_LEN; i++) {
    uint64_t v;
    memcpy(&v, code + i, 8);
    if (v == CTRL_PLACEHOLDER) {
      memcpy(code + i, &ctrl_addr, 8);
      patched++;
    }
  }
  uint64_t hash = blob_hash(HOOK_BLOB, HOOK_LEN);
  logline("hook code %u bytes, %d control references", (unsigned)HOOK_LEN, patched);

  static uint8_t tail[CTRL_CHECK];
  if (kernel_proc_copyout(g_pid, ctrl_addr, tail, sizeof(tail))) {
    logline("ERROR cannot read the data tail at %#lx", (long)ctrl_addr);
    return false;
  }
  memcpy(c, tail, sizeof(*c));
  bool ours = c->magic == PADCAP_MAGIC;
  if (!ours) {
    for (size_t i = 0; i < sizeof(tail); i++)
      if (tail[i]) {
        logline("ERROR the data tail is not empty (byte %#zx = %02x): not touching it", i, tail[i]);
        return false;
      }
  }

  /* Original functions: from the GOT, or from our control block if a previous run hooked them. */
  uint64_t orig[H_COUNT];
  bool any_hooked = false;
  for (int i = 0; i < H_COUNT; i++) {
    uint64_t g = rd64(g_base + GOT[i]);
    if (g == cave + HOOK_OFF[i]) {
      any_hooked = true;
      if (!ours || !c->orig[i]) {
        logline("ERROR %s points at the hook but no original is known", HOOK_NAME[i]);
        return false;
      }
      orig[i] = c->orig[i];
    } else {
      orig[i] = g;
    }
    if (!orig[i] || (orig[i] >= (uint64_t)g_base && orig[i] < (uint64_t)g_base + 0xf60e048)) {
      logline("ERROR %s slot holds %#lx", HOOK_NAME[i], (long)orig[i]);
      return false;
    }
    logline("%s: original %#lx", HOOK_NAME[i], (long)orig[i]);
  }
  if (any_hooked && c->blob_hash != hash) {
    logline("ERROR a different padcap build is hooked in; restart the game first");
    return false;
  }

  intptr_t mm = ours && c->mmap_fn ? (intptr_t)c->mmap_fn : find_mmap();
  if (!mm) {
    logline("ERROR mmap not found in the game");
    return false;
  }

  if (!any_hooked) {
    /* The cave must be empty (zero) or hold our code from an earlier run. */
    static uint8_t now[CAVE_END - CAVE];
    if (kernel_proc_copyout(g_pid, cave, now, HOOK_LEN)) {
      logline("ERROR cannot read the code cave at %#lx", (long)cave);
      return false;
    }
    /* Our own code from an earlier run (another build) may be replaced: nothing points at it
     * once that run stopped (it restores the imports and the send calls). */
    if (memcmp(now, code, HOOK_LEN) && !(ours && c->blob_hash != hash)) {
      for (size_t i = 0; i < HOOK_LEN; i++)
        if (now[i]) {
          logline("ERROR the code cave is not empty (byte %#zx = %02x): not touching it", i, now[i]);
          return false;
        }
    }
    /* Write the code, then read it back. */
    if (kernel_proc_copyin(g_pid, code, cave, HOOK_LEN)) {
      logline("ERROR cannot write the hook code at %#lx", (long)cave);
      return false;
    }
    static uint8_t back[CAVE_END - CAVE];
    if (kernel_proc_copyout(g_pid, cave, back, HOOK_LEN) || memcmp(back, code, HOOK_LEN)) {
      logline("ERROR the hook code did not read back; not hooking");
      return false;
    }
  }

  if (!ours) {
    memset(c, 0, sizeof(*c));
    c->magic = PADCAP_MAGIC;
  }
  for (int i = 0; i < H_COUNT; i++) c->orig[i] = orig[i];
  c->orig[H_SEND] = g_base + SEND_FN;
  c->mmap_fn = (uint64_t)mm;
  if (!c->malloc_fn) c->malloc_fn = (uint64_t)find_malloc();
  c->mgr_ptr = g_base + MGR_PTR;
  c->blob_hash = hash;
  c->enabled = 1;
  /* Write everything but head/ring/state (which live hooks may be updating). */
  if (kernel_proc_copyin(g_pid, &c->orig, ctrl_addr + offsetof(struct ctrl, orig),
                         sizeof(*c) - offsetof(struct ctrl, orig)) ||
      wr64(ctrl_addr, c->magic) ||
      kernel_proc_copyin(g_pid, &c->enabled, ctrl_addr + offsetof(struct ctrl, enabled), 4)) {
    logline("ERROR cannot write the control block");
    return false;
  }

  for (int i = 0; i < H_COUNT; i++) {
    if (wr64(g_base + GOT[i], cave + HOOK_OFF[i]) || rd64(g_base + GOT[i]) != cave + HOOK_OFF[i]) {
      logline("ERROR cannot hook %s", HOOK_NAME[i]);
      unhook(c);
      return false;
    }
    hooked[i] = true;
  }
  logline("hooked %d functions (control block %#lx, code %#lx)", H_COUNT, (long)ctrl_addr,
          (long)cave);
  hook_sends();
  return true;
}

static void sync_record(void) {
  struct ctrl c;
  if (kernel_proc_copyout(g_pid, g_base + CTRL, &c, sizeof(c))) return;
  uint64_t body[12] = {c.head, c.state, c.lost, c.calls[0], c.calls[1], c.calls[2],
                       c.calls[3], c.calls[4], c.mmap_ret, c.ring, c.calls[H_SEND], 0};
  struct timespec ts;
  clock_gettime(CLOCK_REALTIME, &ts);
  out_rec(R_SYNC, sceKernelReadTsc(), (uint64_t)ts.tv_sec * 1000000000ull + ts.tv_nsec, body,
          sizeof(body));
}

int main(void) {
  signal(SIGPIPE, SIG_IGN);
  mkdir("/data/padcap", 0777);
  char path[128];
  time_t wall = time(NULL);
  struct tm tm;
  localtime_r(&wall, &tm);
  snprintf(path, sizeof(path), "/data/padcap/padcap-%04d%02d%02d-%02d%02d%02d.bin",
           tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec);
  g_server = listen_on(PORT_DATA);
  g_stop = listen_on(PORT_STOP);
  notify("padcap: waiting for GTA VI");
  klog_printf("padcap: started, data port %d, stop port %d\n", PORT_DATA, PORT_STOP);

  /* Wait for the game, and give the PC a moment to connect so it sees the setup lines. */
  while ((g_pid = find_game(&g_base)) < 0) {
    if (poll_sockets()) goto quit;
    sleep(1);
  }
  for (int i = 0; i < 50 && g_client < 0; i++) {
    poll_sockets();
    usleep(100000);
  }
  g_file = fopen(path, "wb");
  if (g_file) {
    struct {
      char magic[8];
      uint64_t tsc_freq, base, ring_size;
    } h = {{'P', 'A', 'D', 'C', 'A', 'P', '1', 0}, sceKernelGetTscFrequency(), (uint64_t)g_base,
           RING_MAX};
    fwrite(&h, sizeof(h), 1, g_file);
  }
  logline("padcap 1: game pid %d, eboot base %#lx, file %s", g_pid, (long)g_base, path);
  uint64_t mgr = rd64(g_base + MGR_PTR);
  if (mgr) {
    uint8_t ao2 = 0, hap = 0;
    kernel_proc_copyout(g_pid, mgr + 0x3d155, &ao2, 1);
    kernel_proc_copyout(g_pid, mgr + 0x3d125, &hap, 1);
    logline("mixer %#lx: audioout2=%d haptics_on=%d speaker_port=%#lx haptics_port=%#lx", (long)mgr,
            ao2, hap, (long)rd64(mgr + 0x3cf08), (long)rd64(mgr + 0x3cf30));
  } else {
    logline("mixer manager not created yet");
  }

  struct ctrl c;
  if (!install(&c)) {
    notify("padcap: ERROR, nothing hooked. See the log");
    goto quit;
  }
  notify("padcap: capturing the DualSense output");

  uint64_t tail = rd64(g_base + CTRL + offsetof(struct ctrl, head));
  size_t cap = 0;
  uint8_t *buf = malloc(1 << 20);
  uint64_t ring = 0, ring_size = 0, records = 0, overruns = 0;
  struct timespec last_sync = {0, 0};
  uint32_t last_state = 0;
  int stall = 0;
  while (alive()) {
    if (poll_sockets()) {
      logline("stop asked");
      break;
    }
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    if (now.tv_sec != last_sync.tv_sec) {
      sync_record();
      last_sync = now;
      if (g_file) fflush(g_file);
    }
    uint64_t hdr[3];
    if (kernel_proc_copyout(g_pid, g_base + CTRL + 8, hdr, sizeof(hdr))) {
      usleep(2000);
      continue;
    }
    uint64_t head = hdr[0];
    uint32_t state = (uint32_t)hdr[2];
    if (state != last_state) {
      logline("ring state %u (ring %#lx)", state, (long)hdr[1]);
      last_state = state;
      if (state == 3) notify("padcap: ERROR, the ring buffer could not be allocated");
    }
    ring = hdr[1];
    if (state == 2 && !ring_size) {
      ring_size = rd64(g_base + CTRL + offsetof(struct ctrl, ring_mask)) + 1;
      if (ring_size < 4096 || ring_size & (ring_size - 1)) {
        logline("ERROR bad ring size %#lx", (unsigned long)ring_size);
        break;
      }
      cap = ring_size / 4 < (1 << 20) ? ring_size / 4 : (1 << 20);
      logline("ring %#lx, %lu KB", (unsigned long)ring, (unsigned long)(ring_size >> 10));
    }
    if (state != 2 || !ring || !ring_size || head == tail) {
      usleep(2000);
      continue;
    }
    if (head - tail > ring_size - cap) {
      overruns++;
      logline("overrun: skipped %lu bytes", (unsigned long)(head - tail));
      tail = head;
      continue;
    }
    size_t n = head - tail > cap ? cap : (size_t)(head - tail);
    uint64_t off = tail & (ring_size - 1);
    size_t first = ring_size - off < n ? (size_t)(ring_size - off) : n;
    if (kernel_proc_copyout(g_pid, ring + off, buf, first) ||
        (n > first && kernel_proc_copyout(g_pid, ring, buf + first, n - first))) {
      usleep(2000);
      continue;
    }
    size_t used = 0;
    while (used + sizeof(struct rec) <= n) {
      struct rec *r = (struct rec *)(buf + used);
      if (r->stamp != tail + used + 1) break; /* not complete yet */
      if (r->len < sizeof(struct rec) || r->len & 7 || r->len > n - used) break;
      out(r, r->len);
      used += r->len;
      records++;
    }
    tail += used;
    if (!used) {
      if (++stall > 500) { /* a record left incomplete for a second: skip to head */
        logline("stalled record at %#lx: skipping to head", (unsigned long)tail);
        tail = head;
        stall = 0;
      }
      usleep(2000);
    } else {
      stall = 0;
      if (used == n) usleep(2000);
    }
  }
  logline("%s: %lu records, %lu overruns", alive() ? "stopping" : "game exited",
          (unsigned long)records, (unsigned long)overruns);
  if (alive()) {
    unhook(&c);
    logline("original functions restored");
  }
  sync_record();
  notify("padcap: stopped, capture saved in /data/padcap");

quit:
  if (g_file) fclose(g_file);
  if (g_client >= 0) close(g_client);
  if (g_server >= 0) close(g_server);
  if (g_stop >= 0) close(g_stop);
  return 0;
}
