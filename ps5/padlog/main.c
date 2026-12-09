/* padlog: logs the DualSense effects GTA VI (PPSA38500 01.002.001) asks the pad for.
 *
 * Read-only: it never writes into the game. It waits for the game, finds its eboot's base, checks
 * two known constants there, then every millisecond reads the game's four pad objects (static
 * data in the eboot, updated by the pad loop at 0x840f780) and logs:
 *   - each change of the trigger effect block at pad+0x498: the ScePadTriggerEffectParam the
 *     game hands scePadSetTriggerEffect (triggerMask, then L2 and R2 commands of 0x38 bytes:
 *     u32 mode, u32 pad, 48 bytes of params);
 *   - samples of the two motor levels at pad+0x490/+0x494 (floats 0..1; the game zeroes them
 *     after each scePadSetVibration, so only some frames are caught);
 *   - each change of the light bar colour at pad+0x510.
 * Lines go to /data/padlog/padlog-<time>.txt and to any client of TCP port 9099.
 * It stops when the game exits.
 */
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <sys/types.h>
#include <sys/user.h>
#include <time.h>
#include <unistd.h>

#include <ps5/kernel.h>
#include <ps5/klog.h>

#define TITLE_ID "PPSA38500"
#define PORT 9100 /* v1 used 9099; a stuck v1 may still hold it */
#define PADS 4
/* The pad objects (eboot addresses, 01.002.001), and the part of each we read. */
static const uint64_t PAD_ADDR[PADS] = {0xe063630, 0xe063bf0, 0xe0641b0, 0xe064770};
#define READ_FROM 0x490
#define READ_LEN 0x130 /* 0x490 .. 0x5c0 */
/* Offsets inside the pad object. */
#define OFF_MOTORS 0x490  /* two floats */
#define OFF_TRIG 0x498    /* ScePadTriggerEffectParam: mask, pad[7], 2 x 0x38 commands */
#define TRIG_LEN 0x78
#define OFF_LIGHT 0x510   /* RGB(A) u32 */
#define OFF_HANDLE 0x5b0  /* pad handle (int) */
/* Read-only constants that prove the base: 1.0f and 65535.0f (the vibration scaling). */
#define CHECK_ONE 0x9c7a2dc
#define CHECK_65535 0x9c7e508

typedef struct app_info {
  uint32_t app_id;
  uint64_t unknown1;
  uint32_t app_type;
  char title_id[10];
  char unknown2[0x3c];
} app_info_t;

int sceKernelGetAppInfo(pid_t pid, app_info_t *info);
int sceNotificationSend(int userId, bool isLogged, const char *payload);

static FILE *g_file;
static int g_server = -1;
static int g_clients[4] = {-1, -1, -1, -1};
static struct timespec g_start;

static void notify(const char *msg) {
  char buf[1024];
  snprintf(buf, sizeof(buf),
           "{\"rawData\":{\"viewTemplateType\":\"InteractiveToastTemplateB\","
           "\"channelType\":\"Downloads\",\"useCaseId\":\"IDC\",\"toastOverwriteType\":\"No\","
           "\"isImmediate\":true,\"priority\":100,\"viewData\":{\"message\":{\"body\":\"%s\"}},"
           "\"platformViews\":{\"previewDisabled\":{\"viewData\":{\"message\":{\"body\":\"%s\"}}}}},"
           "\"createdDateTime\":\"2026-01-01T00:00:00.000Z\",\"localNotificationId\":\"588193128\"}",
           msg, msg);
  sceNotificationSend(0xFE, false, buf);
}

static void accept_clients(void) {
  if (g_server < 0) return;
  for (;;) {
    int c = accept(g_server, NULL, NULL);
    if (c < 0) return;
    int placed = 0;
    for (int i = 0; i < 4 && !placed; i++) {
      if (g_clients[i] < 0) { g_clients[i] = c; placed = 1; }
    }
    if (!placed) close(c);
  }
}

/* One log line: monotonic ms since start, wall clock, then the text. */
static void logline(const char *fmt, ...) {
  char text[1024], line[1200];
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(text, sizeof(text), fmt, ap);
  va_end(ap);
  struct timespec now;
  clock_gettime(CLOCK_MONOTONIC, &now);
  long ms = (now.tv_sec - g_start.tv_sec) * 1000 + (now.tv_nsec - g_start.tv_nsec) / 1000000;
  time_t wall = time(NULL);
  struct tm tm;
  localtime_r(&wall, &tm);
  int n = snprintf(line, sizeof(line), "%02d:%02d:%02d +%ld %s\n", tm.tm_hour, tm.tm_min,
                   tm.tm_sec, ms, text);
  if (g_file) { fputs(line, g_file); fflush(g_file); }
  klog_puts(line);
  for (int i = 0; i < 4; i++) {
    if (g_clients[i] >= 0 && send(g_clients[i], line, n, 0) != n) {
      close(g_clients[i]);
      g_clients[i] = -1;
    }
  }
}

static bool base_ok(pid_t pid, intptr_t base);

/* Finds the game: any process whose title id is TITLE_ID, or whose name holds "eboot", and whose
 * eboot passes the constant checks (so a different title id, e.g. a backport, still works).
 * With dump set, logs every process with an app info (pid, name, title id). */
static pid_t find_game(bool dump, intptr_t *base_out) {
  int mib[4] = {CTL_KERN, KERN_PROC, KERN_PROC_PROC, 0};
  size_t size = 0;
  if (sysctl(mib, 4, NULL, &size, NULL, 0)) { if (dump) logline("sysctl size failed %d", errno); return -1; }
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
      char title[11] = {0};
      memcpy(title, info.title_id, 10);
      bool named = strstr(ki->ki_comm, "eboot") != NULL;
      bool titled = !r && !strncmp(title, TITLE_ID, strlen(TITLE_ID));
      if (dump && (!r || named))
        logline("proc pid=%d name=%s appinfo=%d title=%s", ki->ki_pid, ki->ki_comm, r, title);
      if (!named && !titled) continue;
      intptr_t base = kernel_dynlib_mapbase_addr(ki->ki_pid, 0);
      if (!base_ok(ki->ki_pid, base)) {
        uint32_t handle = 0;
        base = 0;
        if (!kernel_dynlib_handle(ki->ki_pid, "eboot.bin", &handle))
          base = kernel_dynlib_mapbase_addr(ki->ki_pid, handle);
      }
      if (base && base_ok(ki->ki_pid, base)) {
        logline("game: pid=%d name=%s title=%s base %#lx (checks passed)", ki->ki_pid, ki->ki_comm,
                title, (long)base);
        *base_out = base;
        found = ki->ki_pid;
        break;
      }
      if (dump) logline("  pid=%d is a candidate but no base passes the checks", ki->ki_pid);
    }
  } else if (dump) logline("sysctl failed %d", errno);
  free(buf);
  return found;
}

static bool alive(pid_t pid) { return kernel_get_proc(pid) != 0; }

static bool base_ok(pid_t pid, intptr_t base) {
  float one = 0, max = 0;
  if (kernel_proc_copyout(pid, base + CHECK_ONE, &one, 4)) return false;
  if (kernel_proc_copyout(pid, base + CHECK_65535, &max, 4)) return false;
  return one == 1.0f && max == 65535.0f;
}

static void hex(char *out, const uint8_t *b, int n) {
  for (int i = 0; i < n; i++) sprintf(out + 3 * i, "%02x ", b[i]);
  if (n) out[3 * n - 1] = 0; else out[0] = 0;
}

/* The params a mode uses (the rest of the 48 bytes are logged too, as "rest" when non-zero). */
static int mode_len(uint32_t mode) {
  switch (mode) {
    case 1: return 2;  /* FEEDBACK: position, strength */
    case 2: return 3;  /* WEAPON: start, end, strength */
    case 3: return 3;  /* VIBRATION: position, amplitude, frequency */
    case 4: return 10; /* MULTIPLE_POSITION_FEEDBACK: strength[10] */
    case 5: return 4;  /* SLOPE_FEEDBACK: start, end, startStrength, endStrength */
    case 6: return 11; /* MULTIPLE_POSITION_VIBRATION: frequency, amplitude[10] */
    default: return 0; /* 0 OFF */
  }
}

static void log_trigger(int pad, const uint8_t *t) {
  char params[2][200], rest[2][200];
  uint32_t mode[2];
  for (int i = 0; i < 2; i++) {
    const uint8_t *c = t + 8 + 0x38 * i;
    memcpy(&mode[i], c, 4);
    int n = mode_len(mode[i]);
    hex(params[i], c + 8, n);
    int last = 48;
    while (last > n && !c[8 + last - 1]) last--;
    if (last > n) hex(rest[i], c + 8 + n, last - n); else rest[i][0] = 0;
  }
  logline("pad=%d trigger mask=%02x L2 mode=%u params=[%s]%s%s%s R2 mode=%u params=[%s]%s%s%s", pad,
          t[0], mode[0], params[0], rest[0][0] ? " rest=[" : "", rest[0], rest[0][0] ? "]" : "",
          mode[1], params[1], rest[1][0] ? " rest=[" : "", rest[1], rest[1][0] ? "]" : "");
}

int main(void) {
  signal(SIGPIPE, SIG_IGN);
  clock_gettime(CLOCK_MONOTONIC, &g_start);

  mkdir("/data/padlog", 0777);
  char path[128];
  time_t wall = time(NULL);
  struct tm tm;
  localtime_r(&wall, &tm);
  snprintf(path, sizeof(path), "/data/padlog/padlog-%04d%02d%02d-%02d%02d%02d.txt",
           tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec);
  g_file = fopen(path, "w");

  g_server = socket(AF_INET, SOCK_STREAM, 0);
  if (g_server >= 0) {
    int yes = 1;
    setsockopt(g_server, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    struct sockaddr_in a;
    memset(&a, 0, sizeof(a));
    a.sin_family = AF_INET;
    a.sin_port = htons(PORT);
    a.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(g_server, (struct sockaddr *)&a, sizeof(a)) || listen(g_server, 4)) {
      close(g_server);
      g_server = -1;
    } else {
      fcntl(g_server, F_SETFL, O_NONBLOCK);
    }
  }

  logline("padlog 2 started: file %s, tcp port %d%s", path, PORT,
          g_server < 0 ? " (tcp unavailable)" : "");
  notify("padlog: waiting for GTA VI");

  pid_t pid = -1;
  intptr_t base = 0;
  for (int waited = 0; (pid = find_game(waited % 30 == 0, &base)) < 0; waited++) {
    accept_clients();
    if (waited % 30 == 0) logline("waiting for %s (or any eboot that passes the checks)", TITLE_ID);
    sleep(1);
  }
  notify("padlog: logging the pad effects");

  uint8_t prev[PADS][READ_LEN], cur[READ_LEN];
  bool have[PADS] = {false};
  float last_motor[PADS][2] = {{0}};
  long reads = 0, failures = 0;
  struct timespec last_motor_log[PADS];
  memset(last_motor_log, 0, sizeof(last_motor_log));

  while (alive(pid)) {
    accept_clients();
    for (int p = 0; p < PADS; p++) {
      reads++;
      if (kernel_proc_copyout(pid, base + PAD_ADDR[p] + READ_FROM, cur, READ_LEN)) {
        if (++failures % 1000 == 1) logline("read failed (%ld so far)", failures);
        continue;
      }
      const uint8_t *t = cur + (OFF_TRIG - READ_FROM);
      int handle;
      memcpy(&handle, cur + (OFF_HANDLE - READ_FROM), 4);
      if (!have[p]) {
        logline("pad=%d first read: handle %d", p, handle);
        log_trigger(p, t);
        have[p] = true;
      } else {
        const uint8_t *pt = prev[p] + (OFF_TRIG - READ_FROM);
        /* The mask byte is rewritten to 3 at every send; compare the commands. */
        if (memcmp(t + 8, pt + 8, TRIG_LEN - 8)) log_trigger(p, t);
        if (memcmp(cur + (OFF_LIGHT - READ_FROM), prev[p] + (OFF_LIGHT - READ_FROM), 4)) {
          const uint8_t *l = cur + (OFF_LIGHT - READ_FROM);
          logline("pad=%d lightbar %02x %02x %02x %02x", p, l[0], l[1], l[2], l[3]);
        }
        int old_handle;
        memcpy(&old_handle, prev[p] + (OFF_HANDLE - READ_FROM), 4);
        if (old_handle != handle) logline("pad=%d handle %d -> %d", p, old_handle, handle);
      }
      float m[2];
      memcpy(m, cur + (OFF_MOTORS - READ_FROM), 8);
      if ((m[0] != 0 || m[1] != 0) && (m[0] != last_motor[p][0] || m[1] != last_motor[p][1])) {
        struct timespec now;
        clock_gettime(CLOCK_MONOTONIC, &now);
        long since = (now.tv_sec - last_motor_log[p].tv_sec) * 1000 +
                     (now.tv_nsec - last_motor_log[p].tv_nsec) / 1000000;
        if (since >= 20) { /* at most 50 lines a second */
          logline("pad=%d motors %.3f %.3f", p, m[0], m[1]);
          last_motor[p][0] = m[0];
          last_motor[p][1] = m[1];
          last_motor_log[p] = now;
        }
      }
      memcpy(prev[p], cur, READ_LEN);
    }
    usleep(1000);
  }
  logline("game exited (%ld reads, %ld failed)", reads, failures);

/* done */
  notify("padlog: stopped, log saved in /data/padlog");
  if (g_file) fclose(g_file);
  for (int i = 0; i < 4; i++) if (g_clients[i] >= 0) close(g_clients[i]);
  if (g_server >= 0) close(g_server);
  return 0;
}
