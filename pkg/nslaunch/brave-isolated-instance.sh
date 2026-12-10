# shellcheck shell=bash
# Sourced by the isolated Brave launchers.
#
# Chromium allows one running instance per user-data directory and forwards a
# new launch to it, which keeps that instance's network namespace. A launch
# therefore has to fail while an instance of another namespace holds the
# directory. The lock taken here is kept by a holder process for as long as the
# launcher process lives (Firejail's supervisor, which exits with the browser),
# and records the namespace of the instance that holds it. A launch in the same
# namespace is forwarded to the running instance, as before.
acquire_isolated_instance_lock() {
  local profile=$1 namespace=$2 launcher_pid=$3
  local lock_file="$profile/.isolated-instance.lock"
  local target holder

  if ! target=$(stat -L -c %i "/run/netns/$namespace"); then
    echo "The network namespace $namespace does not exist" >&2
    return 1
  fi

  exec 9>>"$lock_file"
  if flock -n 9; then
    : > "$lock_file"
    printf '%s\n' "$target" >&9
    # The holder inherits the locked descriptor; Firejail and the browser
    # inherit it as well, so the lock lasts until every one of them is gone.
    # Polling keeps the release within a fraction of a second of the browser
    # exiting, which matters when the next launch is for another namespace.
    ( while kill -0 "$launcher_pid" 2>/dev/null; do sleep 0.2; done ) >/dev/null 2>&1 &
    return 0
  fi

  holder=$(<"$lock_file")
  if [[ $holder == "$target" ]]; then
    return 0
  fi
  echo "Another isolated Brave instance is running with the shared profile $profile outside the $namespace namespace; it would receive this launch and keep its own route. Quit that instance first." >&2
  return 1
}
