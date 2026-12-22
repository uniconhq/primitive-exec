/*
 * box-launch, the first program of every box: isolate runs it as the box's
 * user, and it runs the program it is given, with its arguments and
 * environment as they are, in its place:
 *
 *     box-launch <program> [arguments...]
 *     box-launch --self-test
 *
 * It adds a seccomp filter of ours to isolate's, refusing with ENOSYS the
 * calls that reach kernel objects no box has its own of: the keyring calls,
 * since the keyrings are per user, not per box, and a key one box adds is
 * listed in /proc/keys for the next box of its user; and inotify and
 * fanotify, since a watch on a file boxes share sees another grading open
 * it. isolate's configuration can only turn its rules off, never add one.
 *
 * On x86_64 the filter covers the 32-bit x86 calls too, as isolate's does;
 * a call of any other architecture kills the process.
 *
 * The capability bounding set stays as isolate leaves it: dropping from it
 * needs CAP_SETPCAP, which the box's user has not, and under no_new_privs
 * no capability can be gained anyway.
 *
 * On failure it exits 127, as isolate does when a program cannot start. A
 * run's box sends its standard error nowhere, so exec runs
 * `box-launch --self-test` once when a step starts, which fails the step
 * before any program runs.
 */
#include <errno.h>
#include <seccomp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/inotify.h>
#include <sys/prctl.h>
#include <unistd.h>

extern char **environ;

static void
die(const char *what, int error)
{
  if (error)
    fprintf(stderr, "box-launch: %s: %s\n", what, strerror(error));
  else
    fprintf(stderr, "box-launch: %s failed\n", what);
  exit(127);
}

int
main(int argc, char **argv)
{
  static const int refused[] = {
    SCMP_SYS(add_key),
    SCMP_SYS(request_key),
    SCMP_SYS(keyctl),
    SCMP_SYS(inotify_init),
    SCMP_SYS(inotify_init1),
    SCMP_SYS(fanotify_init),
  };
  int err;
  int self_test = argc == 2 && strcmp(argv[1], "--self-test") == 0;

  if (argc < 2)
    {
      fprintf(stderr, "usage: box-launch <program> [arguments...]\n");
      return 127;
    }
  if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) < 0)
    die("prctl(PR_SET_NO_NEW_PRIVS)", errno);

  scmp_filter_ctx ctx = seccomp_init(SCMP_ACT_ALLOW);
  if (!ctx)
    die("seccomp_init", 0);
  err = seccomp_attr_set(ctx, SCMP_FLTATR_ACT_BADARCH, SCMP_ACT_KILL_PROCESS);
  if (err < 0)
    die("seccomp_attr_set", -err);
  if (seccomp_arch_native() == SCMP_ARCH_X86_64)
    {
      err = seccomp_arch_add(ctx, SCMP_ARCH_X86);
      if (err < 0)
        die("seccomp_arch_add(x86)", -err);
    }
  /*
   * A call one architecture lacks, as aarch64 lacks inotify_init, is left
   * out for that architecture, where no program can make it.
   */
  for (unsigned int i = 0; i < sizeof(refused) / sizeof(refused[0]); i++)
    {
      err = seccomp_rule_add(ctx, SCMP_ACT_ERRNO(ENOSYS), refused[i], 0);
      if (err < 0)
        die("seccomp_rule_add", -err);
    }
  err = seccomp_load(ctx);
  if (err < 0)
    die("seccomp_load", -err);
  seccomp_release(ctx);

  if (self_test)
    {
      if (inotify_init1(0) >= 0)
        {
          fprintf(stderr, "box-launch: the filter let inotify_init1 through\n");
          return 127;
        }
      if (errno != ENOSYS)
        die("inotify_init1 under the filter, not refused with ENOSYS", errno);
      return 0;
    }
  execve(argv[1], argv + 1, environ);
  fprintf(stderr, "execve(\"%s\"): %s\n", argv[1], strerror(errno));
  return 127;
}
