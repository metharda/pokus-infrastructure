#!/bin/sh
# Managed by pinka (images/base/launched.sh). Local changes will be overwritten.
#
# Assertions about an instance of any image that has just booted for the first
# time, as a target does (the images role runs it, for every blueprint).
set -eu
fail() {
  echo "launched: $*" >&2
  exit 1
}

# systemd applies its presets on a first boot: what is only disabled in the
# image can be enabled again in every target.
for unit in logrotate.timer apt-daily.timer apt-daily-upgrade.timer; do
  state=$(systemctl is-enabled "$unit" 2>/dev/null || true)
  case $state in
    disabled | masked) ;;
    *) fail "$unit is ${state:-unknown} after the first boot" ;;
  esac
  ! systemctl is-active --quiet "$unit" || fail "$unit is running after the first boot"
done
# The agent got the attributes the instance was launched with.
grep -q '^OTEL_RESOURCE_ATTRIBUTES=.' /run/otel-agent/resource.env || fail "the agent has no resource attributes"
# The agent writes what it knows about the instance when it starts, not later.
systemctl restart otelcol-contrib.service
sleep 3
systemctl is-active --quiet otelcol-contrib.service || fail "the OpenTelemetry agent is not running"
logrotate --force /etc/logrotate.conf || fail "logrotate cannot rotate every log"
echo "launched: ok"
