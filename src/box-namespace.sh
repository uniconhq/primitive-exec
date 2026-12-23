#!/bin/sh
# Runs a command where exec can make its boxes though the container is not
# privileged:
#
#     box-namespace <command> [arguments...]
#
# The command is root in a user namespace of its own, so over that namespace
# alone, and finds the container's cgroup, writable, at /sys/fs/cgroup. It
# waits in the cgroup `outside`, so no step's memory limit counts it or what it
# starts but exec, which moves itself.
set -eu

refused() {
  echo "The sandbox cannot start: $1." >&2
  exit 1
}

namespace="unshare --user --map-users=0:0:65536 --map-groups=0:0:65536
  --setuid 0 --setgid 0 --mount --cgroup"

$namespace true 2>/dev/null ||
  refused "this container may not make namespaces of its own, which needs \
--security-opt seccomp=unconfined, and on Ubuntu and Debian \
--security-opt apparmor=rootlesskit too"
grep -qsw memory /sys/fs/cgroup/cgroup.controllers ||
  refused "this machine does not limit memory through cgroup v2"

exec $namespace sh -euc '
  mount -t cgroup2 cgroup2 /sys/fs/cgroup
  mkdir -p /sys/fs/cgroup/outside
  echo $$ > /sys/fs/cgroup/outside/cgroup.procs
  exec "$@"' sh "$@"
