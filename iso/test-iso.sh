#!/bin/bash
# Boot the Escrow OS ISO in QEMU, run demo/demo-all.sh inside the live desktop,
# and collect its results on this machine. No root needed (kvm group).
#
#   bash iso/test-iso.sh [ISO] [--debs] [--keep]
#     ISO      default: the newest ~/iso-build/escrow-os-*-amd64.iso
#     --debs   install build/*_<version>_all.deb inside the VM first (test fixes without a new ISO)
#     --installed  run the demo-all.sh shipped in the ISO (/usr/share/doc/escrow/examples, 0.6.1+)
#              instead of downloading the repo's copy
#     --keep   keep the VM and the file server running at the end, until ~/iso-build/vm/STOP
#              exists (run commands in the VM with iso/vmrun.sh, or control it with iso/vmctl.py)
# Results: ~/iso-build/demo-results/<time>/ (summary.txt + logs); screenshots: ~/iso-build/shots/demo-*.ppm
# Run it as a tracked background job: a nohup'd QEMU dies when the shell that started it exits.
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
ISO= DEBS= KEEP= INST=
for a in "$@"; do
    case "$a" in
        --debs) DEBS=1 ;;
        --keep) KEEP=1 ;;
        --installed) INST=1 ;;
        *) ISO="$a" ;;
    esac
done
ISO="${ISO:-$(ls -t "$HOME"/iso-build/escrow-os-*-amd64.iso | head -1)}"
PORT="${PORT:-8765}"
BOOT_WAIT="${BOOT_WAIT:-150}"
RUN_TIMEOUT="${RUN_TIMEOUT:-3600}"
RES="$HOME/iso-build/demo-results"
SHOTS="$HOME/iso-build/shots"
VM="$HOME/iso-build/vm"
mkdir -p "$RES" "$SHOTS" "$VM"
rm -f "$RES/LATEST" "$SHOTS"/demo-*.ppm "$VM/STOP"
vm() { python3 "$REPO/iso/vmctl.py" "$@"; }
say() { printf '\033[1;36m[test-iso %s]\033[0m %s\n' "$(date +%H:%M:%S)" "$*"; }

say "ISO: $ISO"
# an earlier run (kept with --keep) owns the VM and the monitor socket: stop it and
# wait until it has fully exited, or its cleanup would `quit` the new VM
if [ -s "$VM/test-iso.pid" ] && kill -0 "$(cat "$VM/test-iso.pid")" 2>/dev/null; then
    say "stopping the previous test run"; touch "$VM/STOP"
    for _ in $(seq 20); do kill -0 "$(cat "$VM/test-iso.pid")" 2>/dev/null || break; sleep 1; done
    kill "$(cat "$VM/test-iso.pid")" 2>/dev/null      # its EXIT trap stops its server and VM
    for _ in $(seq 20); do kill -0 "$(cat "$VM/test-iso.pid")" 2>/dev/null || break; sleep 1; done
fi
pkill -f 'iso/demo-server.py' 2>/dev/null; sleep 1
if pgrep -f 'qemu-system.*escrow-os-test' >/dev/null; then
    vm cmd quit >/dev/null 2>&1
    for _ in $(seq 30); do pgrep -f 'qemu-system.*escrow-os-test' >/dev/null || break; sleep 1; done
fi
rm -f "$VM/STOP"
echo $$ > "$VM/test-iso.pid"
python3 "$REPO/iso/demo-server.py" --port "$PORT" --out "$RES" > "$VM/demo-server.log" 2>&1 &
SRV=$!
bash "$REPO/iso/boot-test.sh" "$ISO" > "$VM/qemu.log" 2>&1 &
QEMU=$!
cleanup() {
    kill $SRV 2>/dev/null
    vm cmd quit >/dev/null 2>&1; sleep 1; kill $QEMU 2>/dev/null
}
trap cleanup EXIT
sleep 3
kill -0 $QEMU 2>/dev/null || { say "QEMU did not start:"; cat "$VM/qemu.log"; exit 1; }
kill -0 $SRV 2>/dev/null || { say "demo-server did not start:"; cat "$VM/demo-server.log"; exit 1; }

say "booting; waiting ${BOOT_WAIT}s for the live desktop"
sleep "$BOOT_WAIT"
vm shot "$SHOTS/demo-00-desktop.ppm"

U="http://10.0.2.2:$PORT"
OPTS="--from $U/demo --upload $U/results --gui-leave"
[ -n "$DEBS" ] && OPTS="$OPTS --debs $U/build"
BOOT="$VM/bootstrap.txt"
if [ -n "$INST" ]; then
    printf '%s\n' "bash /usr/share/doc/escrow/examples/demo-all.sh --upload $U/results --gui-leave" > "$BOOT"
    WANT='POST /results'
else
    printf '%s\n' "python3 -c \"import urllib.request as u;open('/tmp/da.sh','wb').write(u.urlopen('$U/demo/demo-all.sh').read())\" && bash /tmp/da.sh $OPTS" > "$BOOT"
    WANT='GET /demo/demo-all.sh'
fi

started=
for try in 1 2 3 4; do
    say "opening a terminal and starting demo-all.sh (try $try)"
    vm key ctrl-alt-t; sleep 4
    vm typefile "$BOOT"
    if [ -n "$INST" ]; then   # nothing is fetched: take "the terminal has the command" on trust once
        sleep 10; started=1; break
    fi
    for _ in $(seq 30); do grep -q "$WANT" "$VM/demo-server.log" && { started=1; break; }; sleep 1; done
    [ -n "$started" ] && break
    vm shot "$SHOTS/demo-01-try$try.ppm"
    say "no request yet; the desktop may still be starting"
    sleep 45
done
[ -n "$started" ] || { say "the VM never fetched the script; see $SHOTS/demo-01-try*.ppm"; exit 1; }

say "demo-all.sh is running in the VM (up to $((RUN_TIMEOUT/60)) min); screenshots every 2 min"
t0=$(date +%s); n=2
while [ ! -s "$RES/LATEST" ]; do
    [ $(( $(date +%s) - t0 )) -gt "$RUN_TIMEOUT" ] && { say "timed out"; vm shot "$SHOTS/demo-timeout.ppm"; exit 1; }
    kill -0 $QEMU 2>/dev/null || { say "QEMU exited"; exit 1; }
    [ -e "$VM/STOP" ] && { say "STOP requested"; exit 1; }
    sleep 10
    if [ $(( ( $(date +%s) - t0 ) % 120 )) -lt 10 ]; then vm key shift; sleep 1; vm shot "$SHOTS/demo-$(printf %02d $n)-run.ppm"; n=$((n+1)); fi
done
OUT=$(cat "$RES/LATEST")
say "results uploaded after $(( $(date +%s) - t0 ))s: $OUT"
sleep 20                           # --gui-leave: Escrow Center opens on a pending session

vm key shift; sleep 1; vm shot "$SHOTS/demo-90-final.ppm"
echo
cat "$OUT/summary.txt"
grep -q 'TOTAL  *[0-9]*  *0 ' "$OUT/summary.txt"; rc=$?
if [ -n "$KEEP" ]; then
    say "VM kept running: iso/vmrun.sh 'CMD' runs a command in it; touch $VM/STOP to shut it down"
    while [ ! -e "$VM/STOP" ] && kill -0 $QEMU 2>/dev/null; do sleep 2; done
fi
exit $rc
