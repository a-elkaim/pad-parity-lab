/*
 * peek: read-only. Finds GTA VI (PPSA38500), reads a few globals from its memory and serves them
 * as text on TCP port 9113 (one connection, then exits). Writes nothing into the game.
 * Values: the PS5-only haptics multiplier applied to flagged voices' PadHaptics send
 * (0xaae97f8, copied each frame from 0xc373760 = settings[+0x20c] x 0.1), and the settings block.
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

#define PORT 9113
#define TITLE_ID "PPSA38500"
#define CHECK_ONE 0x9c7a2dc   /* 1.0f */
#define CHECK_65535 0x9c7e508 /* 65535.0f */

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

static int base_ok(pid_t pid, intptr_t base) {
  float one = 0, max = 0;
  if (!base) return 0;
  if (kernel_proc_copyout(pid, base + CHECK_ONE, &one, 4)) return 0;
  if (kernel_proc_copyout(pid, base + CHECK_65535, &max, 4)) return 0;
  return one == 1.0f && max == 65535.0f;
}

static pid_t find_game(intptr_t *base_out) {
  int mib[4] = {CTL_KERN, KERN_PROC, KERN_PROC_PROC, 0};
  size_t size = 0;
  if (sysctl(mib, 4, NULL, &size, NULL, 0)) return -1;
  size += 64 * 1024;
  char *buf = malloc(size);
  if (!buf) return -1;
  pid_t found = -1;
  if (!sysctl(mib, 4, buf, &size, NULL, 0)) {
    for (char *p = buf; p < buf + size;) {
      struct kinfo_proc *ki = (struct kinfo_proc *)p;
      if (ki->ki_structsize <= 0) break;
      p += ki->ki_structsize;
      app_info_t info;
      memset(&info, 0, sizeof(info));
      int r = sceKernelGetAppInfo(ki->ki_pid, &info);
      int named = strstr(ki->ki_comm, "eboot") != NULL;
      int titled = !r && !strncmp(info.title_id, TITLE_ID, strlen(TITLE_ID));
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

static char out[8192];
static size_t len;
static void put(const char *fmt, ...) {
  va_list ap;
  va_start(ap, fmt);
  int n = vsnprintf(out + len, sizeof(out) - len, fmt, ap);
  va_end(ap);
  if (n > 0) len += (size_t)n < sizeof(out) - len ? (size_t)n : sizeof(out) - len - 1;
}

int main(void) {
  intptr_t base = 0;
  pid_t pid = find_game(&base);
  if (pid < 0) {
    put("game not found (start GTA VI first)\n");
  } else {
    float f[2] = {0, 0};
    kernel_proc_copyout(pid, base + 0xaae97f8, &f[0], 4);
    kernel_proc_copyout(pid, base + 0xc373760, &f[1], 4);
    put("pid %d base 0x%lx\n", pid, (long)base);
    put("haptics_mult 0xaae97f8 = %.6f\n", (double)f[0]);
    put("settings_src 0xc373760 = %.6f\n", (double)f[1]);
    float g[3] = {0, 0, 0};
    uint8_t idx = 0xff;
    kernel_proc_copyout(pid, base + 0xe7b0f08, g, 12);
    kernel_proc_copyout(pid, base + 0xe7b0f14, &idx, 1);
    put("haptics_gain_db 0xe7b0f08 = [%.3f %.3f %.3f] index 0xe7b0f14 = %u\n", (double)g[0],
        (double)g[1], (double)g[2], idx);
    uint8_t raw[64];
    if (!kernel_proc_copyout(pid, base + 0xe7b0ee0, raw, sizeof(raw))) {
      put("raw 0xe7b0ee0:");
      for (int i = 0; i < 64; i++) put("%s%02x", i % 16 ? " " : "\n  ", raw[i]);
      put("\n");
    }
  }
  notify("peek: %s", out);
  int srv = socket(AF_INET, SOCK_STREAM, 0);
  int one = 1;
  setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
  struct sockaddr_in a = {0};
  a.sin_family = AF_INET;
  a.sin_port = htons(PORT);
  if (bind(srv, (struct sockaddr *)&a, sizeof(a)) || listen(srv, 1)) return 1;
  int c = accept(srv, NULL, NULL);
  close(srv);
  if (c >= 0) {
    write(c, out, len);
    if (pid >= 0) {
      /* Raw blocks: "BIN <name> <addr> <len>
" then the bytes (zeros where unreadable). */
      static uint8_t blk[0x8000];
      uint64_t var = 0;
      kernel_proc_copyout(pid, base + 0xe7a3068, &var, 8);
      uint64_t cats = 0;
      kernel_proc_copyout(pid, base + 0xdd548d0, &cats, 8);
      struct {
        const char *name;
        uint64_t addr;
        uint32_t len;
      } blocks[] = {
          {"categories", cats, 168 * 0x70},
          {"catptr", (uint64_t)base + 0xdd548d0, 0x40},
          {"vars", var ? var - 0x2000 : 0, 0x4000},
          {"varptrs", (uint64_t)base + 0xe7a3000, 0x100},
      };
      for (unsigned i = 0; i < sizeof(blocks) / sizeof(blocks[0]); i++) {
        if (!blocks[i].addr) continue;
        memset(blk, 0, blocks[i].len);
        for (uint32_t o = 0; o < blocks[i].len; o += 0x1000) {
          uint32_t n = blocks[i].len - o < 0x1000 ? blocks[i].len - o : 0x1000;
          kernel_proc_copyout(pid, (intptr_t)(blocks[i].addr + o), blk + o, n);
        }
        char h[96];
        int hn = snprintf(h, sizeof(h), "BIN %s 0x%lx %u\n", blocks[i].name,
                          (unsigned long)blocks[i].addr, blocks[i].len);
        write(c, h, (size_t)hn);
        write(c, blk, blocks[i].len);
      }
    }
    close(c);
  }
  return 0;
}
