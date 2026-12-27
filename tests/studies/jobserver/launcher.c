/* Compiler launcher: runs its argv and appends "<start ns> <end ns> <object>"
 * to $STUDY_LOG, by the wall clock every process of a trial shares. One short
 * O_APPEND write per job, so builds do not contend on the log. */
#include <fcntl.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

extern char **environ;

static long long now(void) {
  struct timespec t;
  clock_gettime(CLOCK_REALTIME, &t);
  return t.tv_sec * 1000000000LL + t.tv_nsec;
}

int main(int argc, char **argv) {
  const char *log = getenv("STUDY_LOG"), *object = "-";
  char line[512];
  int status, fd, n, i;
  pid_t pid;
  long long start = now();
  if (argc < 2 || posix_spawnp(&pid, argv[1], NULL, NULL, argv + 1, environ) != 0) return 127;
  if (waitpid(pid, &status, 0) != pid) return 126;
  for (i = 1; i + 1 < argc; i++)
    if (!strcmp(argv[i], "-o")) object = argv[i + 1];
  if (log && (fd = open(log, O_WRONLY | O_APPEND | O_CREAT, 0644)) >= 0) {
    n = snprintf(line, sizeof line, "%lld %lld %s\n", start, now(), object);
    if (write(fd, line, (size_t)n) != n) return 125;
    close(fd);
  }
  return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}
