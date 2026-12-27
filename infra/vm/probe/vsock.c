/* A guest service for `vmctl probe`: answers on a vsock port, with no IP
 * networking involved. For each connection it reads one line and replies
 *
 *     <line> pid=<pid> served=<n> addresses=<n>
 *
 * `pid` and `served` show that a restored guest carries on as it was, rather
 * than having booted again; `addresses` counts the guest's IP addresses that
 * are not loopback or link-local. Built inside the guest on both systems.
 * Usage: vsock PORT
 */
#include <sys/types.h>
#include <sys/socket.h>
#ifdef __APPLE__
#include <sys/vsock.h>
#else
#include <linux/vm_sockets.h>
#endif
#include <arpa/inet.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int addresses(void) {
  struct ifaddrs *all, *a;
  int n = 0;
  if (getifaddrs(&all) != 0) return -1;
  for (a = all; a; a = a->ifa_next) {
    if (!a->ifa_addr || (a->ifa_flags & IFF_LOOPBACK) || !(a->ifa_flags & IFF_UP)) continue;
    if (a->ifa_addr->sa_family == AF_INET) n++;
    if (a->ifa_addr->sa_family == AF_INET6 &&
        !IN6_IS_ADDR_LINKLOCAL(&((struct sockaddr_in6 *)a->ifa_addr)->sin6_addr)) n++;
  }
  freeifaddrs(all);
  return n;
}

int main(int argc, char **argv) {
  struct sockaddr_vm at;
  int listener, served = 0;
  if (argc != 2) return 2;
  signal(SIGPIPE, SIG_IGN);
  memset(&at, 0, sizeof at);
#ifdef __APPLE__
  at.svm_len = sizeof at;
#endif
  at.svm_family = AF_VSOCK;
  at.svm_cid = VMADDR_CID_ANY;
  at.svm_port = (unsigned)atoi(argv[1]);
  listener = socket(AF_VSOCK, SOCK_STREAM, 0);
  if (listener < 0 || bind(listener, (struct sockaddr *)&at, sizeof at) != 0 || listen(listener, 8) != 0) {
    perror("vsock");
    return 1;
  }
  for (;;) {
    char line[256], reply[400];
    size_t used = 0;
    ssize_t got;
    int peer = accept(listener, NULL, NULL);
    if (peer < 0) {
      /* A restore may break the listener's connections, never the service. */
      perror("accept");
      sleep(1);
      continue;
    }
    while (used < sizeof line - 1 && (got = read(peer, line + used, 1)) == 1 && line[used] != '\n') used++;
    line[used] = 0;
    snprintf(reply, sizeof reply, "%s pid=%d served=%d addresses=%d\n", line, (int)getpid(), ++served, addresses());
    if (write(peer, reply, strlen(reply)) < 0) perror("write");
    close(peer);
  }
}
