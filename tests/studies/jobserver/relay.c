/* A study prototype: lends tokens of a host's jobserver to a build in a guest.
 *
 *   guest:  relay serve vsock:PORT|unix:PATH
 *   host:   relay run SOCKET pool MAX   COMMAND     under a jobserver lease
 *           relay run SOCKET static N   COMMAND     under a static lease
 *           relay time SOCKET                       the guest's clock less the host's, ns
 *
 * `run pool` is a client of the fifo in MAKEFLAGS. The guest side gives COMMAND
 * a fifo of its own and keeps PREFETCH tokens ready in it: when a build takes
 * one it asks the host for another, up to MAX jobs with the implicit one, and
 * it sends back what stays unused. The host side counts what it has lent, so
 * losing the guest or the connection returns every token at once; the guest
 * side kills the build when the host goes away. `run static` runs COMMAND with
 * JOBS=N over the same connection and moves no tokens.
 *
 * On the wire, after the request line: guest to host W (one more wanted),
 * R (one returned), X and a status byte; host to guest C (cancel), T (one
 * token). Not a production protocol: no version, no authentication beyond the
 * socket's mode, and a relay that is itself killed cannot return its tokens.
 */
#ifdef __linux__
#define _GNU_SOURCE
#endif
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#ifdef __APPLE__
#include <sys/vsock.h>
#else
#include <linux/vm_sockets.h>
#endif

enum { PREFETCH = 1, SURPLUS_MS = 20 };

static volatile sig_atomic_t stopped;
static void on_stop(int sig) { (void)sig; stopped = 1; }

static long long now(clockid_t clock) {
  struct timespec t;
  clock_gettime(clock, &t);
  return t.tv_sec * 1000000000LL + t.tv_nsec;
}

static void die(const char *what) {
  perror(what);
  exit(1);
}

static int put(int fd, const void *data, size_t size) {
  const char *p = data;
  while (size) {
    ssize_t n = write(fd, p, size);
    if (n < 0 && (errno == EINTR || errno == EAGAIN)) continue;
    if (n <= 0) return -1;
    p += n, size -= (size_t)n;
  }
  return 0;
}

static int unix_socket(const char *path, struct sockaddr_un *at) {
  int fd = socket(AF_UNIX, SOCK_STREAM, 0);
  memset(at, 0, sizeof *at);
  at->sun_family = AF_UNIX;
  if (fd < 0) die("unix socket");
  if (strlen(path) >= sizeof at->sun_path) {
    errno = ENAMETOOLONG;
    die(path);
  }
  strcpy(at->sun_path, path);
  return fd;
}

static int dial(const char *path) {
  struct sockaddr_un at;
  int fd = unix_socket(path, &at);
  if (connect(fd, (struct sockaddr *)&at, sizeof at) != 0) die(path);
  return fd;
}

static size_t read_line(int fd, char *line, size_t size) {
  size_t used = 0;
  while (used + 1 < size && read(fd, line + used, 1) == 1) {
    if (line[used] == '\n') {
      line[used] = 0;
      return used;
    }
    used++;
  }
  return 0;
}

/* Guest */

static void cancel_build(pid_t child) {
  /* Let Ninja stop its own job groups. Also handle losing the host before
   * the child has even reached exec. */
  kill(-child, SIGINT);
  for (int i = 0; i < 100; i++) {
    if (waitpid(child, NULL, WNOHANG) == child) return;
    usleep(10000);
  }
  kill(-child, SIGKILL);
  if (waitpid(child, NULL, 0) < 0) die("waitpid");
}

static void serve_build(int peer, int pooled, int limit, const char *command) {
  char dir[] = "relay.XXXXXX", fifo[1024], env[1100], jobs[16];
  int held = 0, wanted = 0, writer = -1, tokens = -1, status, idle, finished = 0;
  long long surplus = 0;
  if (pooled) {
    char cwd[900];
    if (!getcwd(cwd, sizeof cwd) || !mkdtemp(dir)) die("relay directory");
    snprintf(fifo, sizeof fifo, "%s/%s/jobserver", cwd, dir);
    if (mkfifo(fifo, 0600) || (writer = open(fifo, O_RDWR | O_NONBLOCK)) < 0 ||
        (tokens = open(fifo, O_RDONLY | O_NONBLOCK)) < 0) die("fifo");
    snprintf(env, sizeof env, "--jobserver-auth=fifo:%s", fifo);
  }
  snprintf(jobs, sizeof jobs, "%d", limit);
  pid_t child = fork();
  if (child < 0) die("fork");
  if (child == 0) {
    close(peer);
    signal(SIGINT, SIG_DFL);
    signal(SIGPIPE, SIG_DFL);
    if (setpgid(0, 0)) die("setpgid");
    if (pooled) {
      close(tokens);
      close(writer);
      if (setenv("MAKEFLAGS", env, 1) || unsetenv("JOBS")) die("MAKEFLAGS");
    } else if (setenv("JOBS", jobs, 1) || unsetenv("MAKEFLAGS")) die("JOBS");
    if (unsetenv("CMAKE_BUILD_PARALLEL_LEVEL")) die("parallel level");
    execl("/bin/sh", "sh", "-c", command, (char *)NULL);
    die("exec");
  }
  if (setpgid(child, child) && errno != EACCES && errno != ESRCH) die("setpgid");
  for (;;) {
    struct pollfd in = {.fd = peer, .events = POLLIN};
    char c;
    pid_t done = waitpid(child, &status, WNOHANG);
    if (done == child) {
      finished = 1;
      break;
    }
    int ready = poll(&in, 1, 1);
    if (ready < 0 || done < 0) goto lost;
    if (ready) {
      if (read(peer, &c, 1) != 1 || c != 'T' || !wanted) goto lost;
      if (put(writer, "+", 1)) goto lost;
      held++;
      wanted = 0;
    }
    if (!pooled) continue;
    /* On macOS FIONREAD needs a separate read-only descriptor. One
     * request stays outstanding until answered, even across a local
     * return, so a cancellation can never cross an in-flight grant. */
    if (ioctl(tokens, FIONREAD, &idle)) goto lost;
    if (!wanted && idle < PREFETCH && held < limit - 1) {
      if (put(peer, "W", 1)) goto lost;
      wanted = 1;
    }
    if (idle <= PREFETCH) surplus = 0;
    else if (!surplus) surplus = now(CLOCK_MONOTONIC);
    else if (now(CLOCK_MONOTONIC) - surplus > SURPLUS_MS * 1000000LL) {
      if (read(tokens, &c, 1) == 1) {
        if (!held || put(peer, "R", 1)) goto lost;
        held--;
      } else if (errno != EAGAIN) goto lost;
      surplus = 0;
    }
    continue;
  lost:
    cancel_build(child);
    break;
  }
  if (pooled) {
    close(tokens);
    close(writer);
    if (unlink(fifo) || rmdir(dir)) die("fifo cleanup");
  }
  if (finished) {
    char end[2] = {'X', (char)(WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status))};
    put(peer, end, 2);
  }
}

static void serve(const char *where) {
  int listener;
  if (!strncmp(where, "vsock:", 6)) {
    struct sockaddr_vm at;
    memset(&at, 0, sizeof at);
#ifdef __APPLE__
    at.svm_len = sizeof at;
#endif
    at.svm_family = AF_VSOCK, at.svm_cid = VMADDR_CID_ANY, at.svm_port = (unsigned)atoi(where + 6);
    listener = socket(AF_VSOCK, SOCK_STREAM, 0);
    if (listener < 0 || bind(listener, (struct sockaddr *)&at, sizeof at) != 0) die("vsock");
  } else {
    struct sockaddr_un at;
    listener = unix_socket(where + 5, &at);
    if (bind(listener, (struct sockaddr *)&at, sizeof at) != 0) die("bind");
  }
  if (listen(listener, 8) || fcntl(listener, F_SETFD, FD_CLOEXEC)) die("listen");
  /* Only one build runs on a given guest at a time. */
  for (;;) {
    int peer = accept(listener, NULL, NULL);
    char line[4096], mode[16];
    int limit = 0, at = 0;
    if (peer < 0) die("accept");
    while (read_line(peer, line, sizeof line)) {
      if (!strcmp(line, "TIME")) {
        long long t = now(CLOCK_REALTIME);
        if (put(peer, &t, sizeof t)) break;
      } else if (sscanf(line, "RUN %15s %d %n", mode, &limit, &at) == 2 && limit > 0 &&
                 (!strcmp(mode, "pool") || !strcmp(mode, "static"))) {
        serve_build(peer, !strcmp(mode, "pool"), limit, line + at);
        break;
      } else break;
    }
    close(peer);
  }
}

/* Host */

static int show_offset(int peer) {
  long long best = 0, trip = 1LL << 62;
  for (int i = 0; i < 20; i++) {
    long long before = now(CLOCK_REALTIME), guest, after;
    put(peer, "TIME\n", 5);
    if (recv(peer, &guest, sizeof guest, MSG_WAITALL) != sizeof guest) die("time");
    after = now(CLOCK_REALTIME);
    if (after - before < trip) trip = after - before, best = guest - (before + after) / 2;
  }
  printf("{\"offset_ns\": %lld, \"round_trip_ns\": %lld}\n", best, trip);
  return 0;
}

static int by_value(const void *a, const void *b) {
  long long x = *(const long long *)a, y = *(const long long *)b;
  return (x > y) - (x < y);
}

static int run(int peer, int pooled, int limit, const char *command) {
  static long long waits[1 << 16];
  long long asked = 0;
  int held = 0, most = 0, moved = 0, tokens = -1, code = -1;
  char line[4096];
  struct sigaction stop = {.sa_handler = on_stop};
  struct rusage used;
  const char *flags = getenv("MAKEFLAGS"), *fifo = flags ? strstr(flags, "--jobserver-auth=fifo:") : NULL;
  if (pooled) {
    char path[1024];
    if (!fifo || sscanf(fifo, "--jobserver-auth=fifo:%1023s", path) != 1) {
      fprintf(stderr, "relay: no jobserver fifo in MAKEFLAGS\n");
      return 2;
    }
    if ((tokens = open(path, O_RDWR | O_NONBLOCK)) < 0) die(path);
  }
  if (sigaction(SIGTERM, &stop, NULL) || sigaction(SIGINT, &stop, NULL)) die("sigaction");
  int size = snprintf(line, sizeof line, "RUN %s %d %s\n", pooled ? "pool" : "static", limit, command);
  if (size < 0 || size >= (int)sizeof line || strchr(command, '\n')) {
    fprintf(stderr, "expected a single short command line\n");
    return 2;
  }
  if (put(peer, line, (size_t)size)) die("request");
  while (!stopped) {
    struct pollfd in = {.fd = peer, .events = POLLIN};
    char c;
    /* Poll frequently only while competing with native builds. */
    if (asked) usleep(50);
    int ready = poll(&in, 1, asked ? 0 : 100);
    if (ready < 0) break;
    if (ready) {
      if (read(peer, &c, 1) != 1) break;
      if (c == 'X') {
        if (read(peer, &c, 1) == 1) code = (unsigned char)c;
        break;
      }
      if (c == 'W' && pooled && !asked && held < limit - 1) asked = now(CLOCK_MONOTONIC);
      else if (c == 'R' && held) {
        if (put(tokens, "+", 1)) die("return token");
        held--;
      } else break;
    }
    if (asked) {
      if (moved == (int)(sizeof waits / sizeof *waits)) {
        fprintf(stderr, "too many token requests\n");
        break;
      }
      if (read(tokens, &c, 1) != 1) {
        if (errno == EAGAIN || errno == EINTR) continue;
        perror("borrow token");
        break;
      }
      waits[moved++] = now(CLOCK_MONOTONIC) - asked;
      asked = 0;
      if (++held > most) most = held;
      if (put(peer, "T", 1)) break;
    }
  }
  long long ended = now(CLOCK_REALTIME);
  if (stopped && !put(peer, "C", 1)) {
    /* The guest closes after reaping the build. */
    struct pollfd in = {.fd = peer, .events = POLLIN};
    char c;
    while (poll(&in, 1, 3000) > 0 && read(peer, &c, 1) == 1) {}
  }
  close(peer);
  for (int i = held; i > 0; i--)
    if (put(tokens, "+", 1)) die("restore pool");
  getrusage(RUSAGE_SELF, &used);
  fprintf(stderr, "relay: {\"wait_ns\": [");
  for (int i = 0; i < moved; i++) fprintf(stderr, "%s%lld", i ? ", " : "", waits[i]);
  qsort(waits, (size_t)moved, sizeof *waits, by_value);
  fprintf(stderr, "], \"limit\": %d, \"moved\": %d, \"most_held\": %d, \"returned_at_end\": %d, "
          "\"wait_ms_median\": %.3f, \"wait_ms_p95\": %.3f, \"cpu_s\": %.6f, \"ended_ns\": %lld, \"finished\": %s}\n",
          limit, moved, most, held, moved ? waits[moved / 2] / 1e6 : 0.0, moved ? waits[moved * 95 / 100] / 1e6 : 0.0,
          used.ru_utime.tv_sec + used.ru_stime.tv_sec + (used.ru_utime.tv_usec + used.ru_stime.tv_usec) / 1e6,
          ended, code >= 0 ? "true" : "false");
  return code >= 0 ? code : 1;
}

int main(int argc, char **argv) {
  signal(SIGPIPE, SIG_IGN);
  if (argc == 3 && !strcmp(argv[1], "serve")) serve(argv[2]);
  if (argc == 3 && !strcmp(argv[1], "time")) return show_offset(dial(argv[2]));
  if (argc == 6 && !strcmp(argv[1], "run") && atoi(argv[4]) > 0 &&
      (!strcmp(argv[3], "pool") || !strcmp(argv[3], "static")))
    return run(dial(argv[2]), !strcmp(argv[3], "pool"), atoi(argv[4]), argv[5]);
  fprintf(stderr, "usage: relay serve ADDRESS | time SOCKET | run SOCKET pool|static N COMMAND\n");
  return 2;
}
