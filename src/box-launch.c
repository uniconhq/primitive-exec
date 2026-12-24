/*
 * box-launch, the first program of every box: isolate runs it as the box's
 * user, and it runs the program it is given, with its arguments and
 * environment as they are, in its place:
 *
 *     box-launch [--quiet] <program> [arguments...]
 *     box-launch --self-test
 *
 * It adds a seccomp filter of ours to isolate's, refusing the calls that
 * reach kernel objects no box has its own of. isolate's configuration can
 * only turn its rules off, never add one.
 *
 * - The keyring calls: the keyrings are per user, not per box, and a key one
 *   box adds is listed in /proc/keys for the next box of its user.
 * - inotify and fanotify: a watch on a file boxes share sees another grading
 *   open it.
 * - The calls that drop a file's pages from memory, move them there, or say
 *   whether they are there: every box shares those pages, so none may change
 *   them or read their state. What a box brings into memory by reading, exec
 *   drops with it (`give_back` in box.py). mincore and madvise are left on:
 *   the kernel itself holds them to files the caller could write.
 * - bpf: it hands code to the kernel, which every box shares, and where the
 *   machine allows it to any user, a hole in the kernel's check of that code
 *   is a way out of the box. No program here needs it.
 * - fcntl's F_SETPIPE_SZ: the pipe of a link is shared, and a program that
 *   shrank it could make the other wait in a write that would have fitted.
 * - vsock sockets, and fcntl's locks, leases and notices, as isolate does. Its
 *   rules compare 64 bits of an argument of which the kernel reads the low 32,
 *   so a program that sets a higher bit passes them, and they leave out the
 *   fcntl64 of 32-bit x86.
 *
 * On x86_64 the filter covers the 32-bit x86 calls too, as isolate's does;
 * a call of any other architecture kills the process.
 *
 * It also sets the limit on core files to 1 byte, which turns them off
 * everywhere. Where the machine hands core files to a program, as WSL and
 * many Linux systems do, the kernel passes over a limit of 0 and only 1 stops
 * it. A program that crashed would else be written out whole first, on the
 * clock of its run and to a place outside its box. isolate gives its limit in
 * kilobytes, so exec asks it for one and this lowers it. The filter refuses a
 * change of it, as a program could else set 0 and have itself written out.
 *
 * The capability bounding set stays as isolate leaves it: dropping from it
 * needs CAP_SETPCAP, which the box's user has not, and under no_new_privs
 * no capability can be gained anyway.
 *
 * On failure it exits 127, as isolate does when a program cannot start, and
 * says why on standard error, or nothing with --quiet: what a run writes there
 * is kept as its program's own words. So exec runs `box-launch --self-test`
 * once when a step starts, which fails the step before any program runs.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <seccomp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/inotify.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <unistd.h>

extern char **environ;

static int quiet;

static void
die(const char *what, int error)
{
  if (quiet)
    exit(127);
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
    SCMP_SYS(fadvise64),
    SCMP_SYS(fadvise64_64),
    SCMP_SYS(cachestat),
    SCMP_SYS(preadv2),
    SCMP_SYS(io_setup),
    SCMP_SYS(openat2),
    SCMP_SYS(mbind),
    SCMP_SYS(move_pages),
    SCMP_SYS(migrate_pages),
    SCMP_SYS(bpf),
  };
  static const int fcntls[] = { SCMP_SYS(fcntl), SCMP_SYS(fcntl64) };
  static const int refused_commands[] = {
    F_SETLK,
    F_SETLKW,
    13, 14, /* F_SETLK64 and F_SETLKW64 of 32-bit x86, unused elsewhere */
    F_OFD_SETLK,
    F_OFD_SETLKW,
    F_SETLEASE,
    F_NOTIFY,
    F_SETPIPE_SZ,
  };
  int err;
  int self_test = argc == 2 && strcmp(argv[1], "--self-test") == 0;

  if (argc > 2 && strcmp(argv[1], "--quiet") == 0)
    {
      quiet = 1;
      argv++;
      argc--;
    }
  if (argc < 2)
    {
      fprintf(stderr, "usage: box-launch [--quiet] <program> [arguments...]\n");
      return 127;
    }
  if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) < 0)
    die("prctl(PR_SET_NO_NEW_PRIVS)", errno);

  static const struct rlimit no_core = { 1, 1 };
  if (!self_test && setrlimit(RLIMIT_CORE, &no_core) < 0)
    die("setrlimit(RLIMIT_CORE)", errno);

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
  err = seccomp_rule_add(ctx, SCMP_ACT_ERRNO(EAFNOSUPPORT), SCMP_SYS(socket), 1,
                         SCMP_A0(SCMP_CMP_MASKED_EQ, 0xffffffff, AF_VSOCK));
  if (err < 0)
    die("seccomp_rule_add(socket)", -err);
  for (unsigned int i = 0; i < sizeof(fcntls) / sizeof(fcntls[0]); i++)
    for (unsigned int j = 0; j < sizeof(refused_commands) / sizeof(refused_commands[0]); j++)
      {
        err = seccomp_rule_add(ctx, SCMP_ACT_ERRNO(EPERM), fcntls[i], 1,
                               SCMP_A1(SCMP_CMP_MASKED_EQ, 0xffffffff, refused_commands[j]));
        if (err < 0)
          die("seccomp_rule_add(fcntl)", -err);
      }
  err = seccomp_rule_add(ctx, SCMP_ACT_ERRNO(EPERM), SCMP_SYS(setrlimit), 1,
                         SCMP_A0(SCMP_CMP_MASKED_EQ, 0xffffffff, RLIMIT_CORE));
  if (err < 0)
    die("seccomp_rule_add(setrlimit)", -err);
  /* Without a new limit, prlimit64 only reads the one there is. */
  err = seccomp_rule_add(ctx, SCMP_ACT_ERRNO(EPERM), SCMP_SYS(prlimit64), 2,
                         SCMP_A1(SCMP_CMP_MASKED_EQ, 0xffffffff, RLIMIT_CORE),
                         SCMP_A2(SCMP_CMP_NE, 0));
  if (err < 0)
    die("seccomp_rule_add(prlimit64)", -err);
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
  die(argv[1], errno);
}
