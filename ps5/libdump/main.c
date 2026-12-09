/*
 * libdump: read-only. Finds a process with libScePad.sprx loaded (GTA VI first), reads the
 * module's mapped image out of that process and serves it on TCP port 9112 (one connection,
 * then exits). Nothing is written into any process.
 *
 * Stream: "LIBDUMP1" | u32 name_len | name | u64 mapbase | u64 sym_count | {u64 addr, char[48]}
 *         | then pages: {u64 offset, u32 len, u32 readable} + len bytes (readable only), end len 0.
 */
#include <arpa/inet.h>
#include <netinet/in.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/sysctl.h>
#include <sys/types.h>
#include <sys/user.h>
#include <unistd.h>

#include <ps5/kernel.h>

#define PORT 9112
#define PAGE 0x4000
#define SPAN (24u << 20) /* scan up to 24 MB past the map base */
#define GAP_STOP 64      /* stop after this many unreadable pages in a row */
#define TITLE_ID "PPSA38500"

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

static void notify(const char *fmt, ...) {
  notify_request_t req;
  memset(&req, 0, sizeof(req));
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(req.message, sizeof(req.message), fmt, ap);
  va_end(ap);
  sceKernelSendNotificationRequest(0, &req, sizeof(req), 0);
}

static const char *const LIBS[] = {"libScePad.sprx"};
static const char *const SYMS[] = {"scePadSetTriggerEffect", "scePadSetVibration", "scePadOpen",
                                   "scePadSetLightBar", "scePadSetVibrationMode",
                                   "scePadSetTriggerEffectEx", "scePadReadState", "scePadRead"};

static int send_all(int s, const void *p, size_t n) {
  const char *c = p;
  while (n) {
    ssize_t w = write(s, c, n);
    if (w <= 0) return -1;
    c += w;
    n -= (size_t)w;
  }
  return 0;
}

/* The game if it has the library, else the first process that has it. */
static pid_t find_proc(const char *lib, uint32_t *handle) {
  int mib[4] = {CTL_KERN, KERN_PROC, KERN_PROC_PROC, 0};
  size_t size = 0;
  if (sysctl(mib, 4, NULL, &size, NULL, 0)) return -1;
  size += 64 * 1024;
  char *buf = malloc(size);
  if (!buf) return -1;
  pid_t game = -1, other = -1;
  uint32_t hg = 0, ho = 0;
  if (!sysctl(mib, 4, buf, &size, NULL, 0)) {
    for (char *p = buf; p < buf + size;) {
      struct kinfo_proc *ki = (struct kinfo_proc *)p;
      if (ki->ki_structsize <= 0) break;
      p += ki->ki_structsize;
      if (ki->ki_pid == getpid()) continue;
      uint32_t h = 0;
      if (kernel_dynlib_handle(ki->ki_pid, lib, &h)) continue;
      app_info_t info;
      memset(&info, 0, sizeof(info));
      if (!sceKernelGetAppInfo(ki->ki_pid, &info) &&
          !strncmp(info.title_id, TITLE_ID, strlen(TITLE_ID))) {
        game = ki->ki_pid;
        hg = h;
        break;
      }
      if (other < 0) {
        other = ki->ki_pid;
        ho = h;
      }
    }
  }
  free(buf);
  if (game >= 0) {
    *handle = hg;
    return game;
  }
  *handle = ho;
  return other;
}

int main(void) {
  int srv = socket(AF_INET, SOCK_STREAM, 0);
  int one = 1;
  setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
  struct sockaddr_in a = {0};
  a.sin_family = AF_INET;
  a.sin_port = htons(PORT);
  if (bind(srv, (struct sockaddr *)&a, sizeof(a)) || listen(srv, 1)) {
    notify("libdump: cannot listen on %d", PORT);
    return 1;
  }
  notify("libdump: waiting on port %d", PORT);
  int c = accept(srv, NULL, NULL);
  close(srv);
  if (c < 0) return 1;
  static uint8_t page[PAGE];
  for (size_t li = 0; li < sizeof(LIBS) / sizeof(LIBS[0]); li++) {
    uint32_t h = 0;
    pid_t pid = find_proc(LIBS[li], &h);
    if (pid < 0) {
      notify("libdump: %s not loaded anywhere", LIBS[li]);
      continue;
    }
    intptr_t base = kernel_dynlib_mapbase_addr(pid, h);
    uint32_t nl = (uint32_t)strlen(LIBS[li]);
    uint64_t b = (uint64_t)base, ns = sizeof(SYMS) / sizeof(SYMS[0]), pid64 = (uint64_t)pid;
    send_all(c, "LIBDUMP1", 8);
    send_all(c, &nl, 4);
    send_all(c, LIBS[li], nl);
    send_all(c, &pid64, 8);
    send_all(c, &b, 8);
    send_all(c, &ns, 8);
    for (uint64_t i = 0; i < ns; i++) {
      char name[48] = {0};
      strncpy(name, SYMS[i], sizeof(name) - 1);
      uint64_t addr = (uint64_t)kernel_dynlib_dlsym(pid, h, SYMS[i]);
      send_all(c, &addr, 8);
      send_all(c, name, sizeof(name));
    }
    uint64_t total = 0;
    int gap = 0;
    for (uint64_t off = 0; off < SPAN; off += PAGE) {
      int ok = !kernel_proc_copyout(pid, base + (intptr_t)off, page, PAGE);
      struct {
        uint64_t off;
        uint32_t len, readable;
      } ph = {off, PAGE, (uint32_t)ok};
      if (send_all(c, &ph, sizeof(ph))) goto done;
      if (ok) {
        if (send_all(c, page, PAGE)) goto done;
        total += PAGE;
        gap = 0;
      } else if (++gap >= GAP_STOP && total) {
        break;
      }
    }
    struct {
      uint64_t off;
      uint32_t len, readable;
    } end = {0, 0, 0};
    send_all(c, &end, sizeof(end));
    notify("libdump: %s from pid %d, %llu KB", LIBS[li], pid, (unsigned long long)(total >> 10));
  }
done:
  close(c);
  return 0;
}
