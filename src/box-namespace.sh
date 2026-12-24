#!/bin/sh
# Runs a command where exec can make its boxes though the container is not
# privileged:
#
#     box-namespace <command> [arguments...]
#
# The container's root is the computer's own root, and the container starts
# with `systempaths=unconfined`, so every box can have a /proc of its own. That
# option also bares files such as /proc/sys/kernel/core_pattern, by which the
# computer's root takes the computer over. So nothing but this script runs as
# that root. It gives $user, whom no account of the computer has, the few places
# exec writes to, and becomes the command: root in a user namespace of its own,
# and $user everywhere else, with no process of the computer's root left.
#
# The command finds the container's cgroup, writable, at /sys/fs/cgroup, but for
# the limits Docker set. It waits in the cgroup `outside`, so no step's memory
# limit counts it or what it starts but exec, which moves itself.
set -eu
user=2000000000

refused() {
  echo "The sandbox cannot start: $1." >&2
  exit 1
}

as_root="unshare --user --map-users=0:0:4294967295 --map-groups=0:0:4294967295
  --setuid 0 --setgid 0 --mount --cgroup"

$as_root true 2>/dev/null ||
  refused "this container may not make namespaces of its own, which needs \
--security-opt seccomp=unconfined, and on Ubuntu and Debian \
--security-opt apparmor=rootlesskit too"
$as_root unshare --pid --fork --mount-proc true 2>/dev/null ||
  refused "this container may not give a box a /proc of its own, which needs \
--security-opt systempaths=unconfined"
grep -qsw memory /sys/fs/cgroup/cgroup.controllers ||
  refused "this machine does not limit memory through cgroup v2"

exec $as_root sh -euc '
  user=$1
  shift
  mount -t cgroup2 cgroup2 /sys/fs/cgroup
  mkdir -p /sys/fs/cgroup/outside
  echo $$ > /sys/fs/cgroup/outside/cgroup.procs
  chown "$user:$user" /sys/fs/cgroup /sys/fs/cgroup/cgroup.procs \
    /sys/fs/cgroup/cgroup.subtree_control

  mkdir -p /cache /var/local/lib/isolate
  touch /usr/local/etc/isolate
  chown "$user:$user" /run /var/local/lib/isolate /usr/local/etc/isolate
  # exec links /env here, and may rename nothing else.
  chgrp "$user" /
  chmod 1775 /
  # A volume may hold much, so only what an earlier start did not hand over.
  find /cache -maxdepth 2 ! -user "$user" -prune -exec chown -R "$user:$user" {} +

  # The user may not read /root, where a tool looks for its settings.
  export HOME=/run
  exec unshare --user "--map-users=0:$user:65536" "--map-groups=0:$user:65536" \
    --setuid 0 --setgid 0 --mount "$@"' sh "$user" "$@"
