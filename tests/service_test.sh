#!/usr/bin/env bash
# Installs the dashboard as a real systemd service and checks what the unit tests
# can't: deploying, the watchdog and the service's restrictions.
#
# For throwaway machines only (CI): it creates a `pi` user, /home/pi and services.
set -euo pipefail

if [ "${CI:-}" != true ] || [ "$(id -u)" != 0 ]; then
    echo "Run as root on a throwaway CI machine."; exit 2
fi

SOURCE="$(cd "$(dirname "$0")/.." && pwd)"
REPO=/home/pi/work-pi
APP=/home/pi/work-dashboard
UNIT=/etc/systemd/system/work-dashboard.service
cd /            # `pi` can't read the folder this starts in
export HOME=/root

step() { echo; echo "── $* ──"; }
fail() {
    echo "FAILED: $*"
    journalctl -u work-dashboard -u work-dashboard-deploy -n 80 --no-pager
    exit 1
}
prop() { systemctl show -p "$1" --value work-dashboard; }
# wait_for SECONDS DESCRIPTION COMMAND…
wait_for() {
    local limit=$1 what=$2; shift 2
    for _ in $(seq "$limit"); do if "$@"; then return 0; fi; sleep 1; done
    fail "timed out waiting: $what"
}
as_pi() { sudo -H -u pi "$@"; }
publish() {   # commit whatever changed in the "GitHub" copy
    as_pi git -C /home/pi/github -c user.name=t -c user.email=t@example.com commit -qam "$1"
}
api() { curl -sS --max-time 20 "http://127.0.0.1:8080$1" "${@:2}"; }
drawing() { [ "$(stat -c %s $APP/screen 2>/dev/null)" = 153600 ]; }
restarted_from() { [ "$(prop MainPID)" != "$1" ] && [ "$(prop ActiveState)" = active ]; }

step "Set up a pretend Pi"
useradd -m pi
echo "pi ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/pi
git config --system --add safe.directory '*'
git clone -q "$SOURCE" /home/pi/github
git -C /home/pi/github checkout -q -B main
chown -R pi:pi /home/pi
as_pi git clone -q /home/pi/github $REPO
mkdir $APP
# Stands in for the real one, which could cut this machine's network
if ! systemctl cat NetworkManager >/dev/null 2>&1; then
    printf '[Service]\nExecStart=/bin/sleep infinity\nExecReload=/bin/touch /run/nm-reloaded\n' \
        > /etc/systemd/system/NetworkManager.service
fi
mkdir -p /etc/NetworkManager/conf.d
touch /etc/NetworkManager/conf.d/99-unmanaged-wifi.conf
cat > $APP/config.json <<JSON
{"display": {"framebuffer": "$APP/screen", "width": 320, "height": 240},
 "touch": {"device": "$APP/touch"},
 "addresses": {"home": "a", "work": "b"}, "api_keys": {"tomtom": "x"}}
JSON
mkfifo $APP/touch
# The service definition from before deploy kept it up to date, edited by hand
cat > $UNIT <<UNITFILE
[Service]
User=root
WorkingDirectory=$APP
Environment=DISPLAY_ROTATION=180
ExecStart=/usr/bin/python3 $APP/work_display.py
Restart=always
RestartSec=10
UNITFILE
systemctl daemon-reload

step "First deploy, run by hand as pi"
as_pi bash $REPO/deploy
cmp $REPO/work-dashboard.service $UNIT || fail "unit not updated"
grep -q DISPLAY_ROTATION=180 $UNIT.d/local.conf || fail "hand-made setting lost"
prop Environment | grep DISPLAY_ROTATION=180 >/dev/null || fail "hand-made setting not in effect"
[ "$(prop WatchdogUSec)" = 5min ] || fail "watchdog not active: $(prop WatchdogUSec)"
wait_for 60 "a frame on screen" drawing

step "The service can write its own files and nothing else"
in_service() { nsenter -t "$(prop MainPID)" -m "$@"; }
in_service touch $APP/ok || fail "can't write its own folder"
for place in /etc/x /usr/x /home/pi/x $REPO/x /root/x /var/lib/x; do
    if in_service touch "$place" 2>/dev/null; then fail "could write $place"; fi
done
grep -q 'NoNewPrivs:.*1' "/proc/$(prop MainPID)/status" || fail "NoNewPrivileges missing"

step "Settings, time zone and image upload still work"
pid=$(prop MainPID)
api /api/config -H 'Content-Type: application/json' \
    -d '{"location": {"timezone": "America/Denver"}}' | tee /dev/stderr | grep '"tz_synced": true' >/dev/null || fail "time zone"
[ "$(timedatectl show -p Timezone --value)" = America/Denver ] || fail "time zone not set"
sleep 5   # it re-executes itself to apply settings
[ "$(prop MainPID)" = "$pid" ] || fail "saving settings should not need a service restart"
wait_for 30 "setup page after saving" api /api/auth/status -o /dev/null
api /api/upload-image -F "image=@$REPO/icons/fog.png;filename=t.png" \
    | tee /dev/stderr | grep saved >/dev/null || fail "upload"

step "WiFi clean-up and power off are still allowed"
mkdir -p /run/systemd/system/work-dashboard.service.d
systemctl start NetworkManager
cat > $APP/probe.py <<'PY'
import subprocess, sys
sys.path.insert(0, "/home/pi/work-dashboard")
import setup_server
setup_server._remove_unmanaged_override()
for command in (["shutdown", "-h", "+60"], ["shutdown", "-c"]):
    print("probe", command, subprocess.run(command).returncode, flush=True)
PY
printf '[Service]\nExecStart=\nExecStart=/usr/bin/python3 %s/probe.py\nRestart=no\nWatchdogSec=0\n' $APP \
    > /run/systemd/system/work-dashboard.service.d/probe.conf
systemctl daemon-reload
systemctl restart work-dashboard
probe_done() { [ "$(prop ActiveState)" != active ]; }
wait_for 60 "probe to finish" probe_done
[ ! -e /etc/NetworkManager/conf.d/99-unmanaged-wifi.conf ] || fail "WiFi override not removed"
[ "$(journalctl -u work-dashboard --no-pager | grep -c 'probe .* 0$')" = 2 ] || fail "power off refused"
shutdown -c 2>/dev/null || true
rm /run/systemd/system/work-dashboard.service.d/probe.conf $APP/probe.py

step "A frozen screen restarts the service"
printf '[Service]\nWatchdogSec=20\n' > /run/systemd/system/work-dashboard.service.d/quick.conf
rm $APP/screen
systemctl daemon-reload
systemctl restart work-dashboard
wait_for 60 "a frame on screen" drawing
sleep 30
[ "$(prop NRestarts)" = 0 ] || fail "restarted although nothing was wrong"
mkfifo $APP/stuck; mv -T $APP/stuck $APP/screen   # writing to it now blocks for ever
was_restarted() { [ "$(prop NRestarts)" != 0 ]; }
wait_for 150 "the watchdog" was_restarted
journalctl -u work-dashboard --no-pager | grep "in _write_frame" >/dev/null || fail "log doesn't say where it froze"
rm $APP/screen
rm /run/systemd/system/work-dashboard.service.d/quick.conf
systemctl daemon-reload
systemctl restart work-dashboard
wait_for 60 "a frame on screen" drawing

step "Deploy from the touchscreen"
hold() {   # hold X Y, in raw touch readings
    python3 - "$1" "$2" <<'PY'
import struct, sys, time
x, y = map(int, sys.argv[1:])
with open("/home/pi/work-dashboard/touch", "wb", buffering=0) as f:
    def send(*events):
        for e in events:
            f.write(struct.pack("qqHHi", 0, 0, *e))
    send((1, 0x14A, 1), (3, 0, x), (3, 1, y))
    time.sleep(1)
    send((1, 0x14A, 0))
    time.sleep(0.5)
PY
}
echo "# new" >> /home/pi/github/README.md; publish "an update"
pid=$(prop MainPID)
hold 2050 1500              # middle of the screen: stats
sleep 3                     # the reader reopens the pipe
hold 3000 3700              # bottom right: deploy
wait_for 90 "the new version" cmp -s /home/pi/github/README.md $APP/README.md
wait_for 90 "a restart" restarted_from "$pid"
deploy_done() { journalctl -u work-dashboard-deploy --no-pager | grep "Done. Logs" >/dev/null; }
wait_for 60 "deploy to finish" deploy_done
[ -z "$(find $REPO ! -user pi -print -quit)" ] || fail "deploy left root-owned files in the repo"

step "An update that can't start is undone"
sed -i 's|^ExecStart=.*|ExecStart=/nonexistent|' /home/pi/github/work-dashboard.service; publish "broken"
if as_pi bash $REPO/deploy; then fail "deploy should report the problem"; fi
grep -q nonexistent $UNIT && fail "broken unit still installed"
[ "$(prop ActiveState)" = active ] || fail "dashboard is down"

echo; echo "All service checks passed."
