#!/bin/bash
# Run one shell command in the test VM's open terminal and print its output here.
# Needs a VM started by `bash iso/test-iso.sh --keep` (its file server receives the output).
#   bash iso/vmrun.sh 'sudo aa-status | head' [TIMEOUT_SECONDS]
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
CMD="$1"; T="${2:-120}"
PORT="${PORT:-8765}"
OUTF="$HOME/iso-build/demo-results/vmrun.out"
rm -f "$OUTF"
F="$HOME/iso-build/vm/vmrun.txt"
# the output goes back to the host's demo-server as an HTTP POST
printf '%s\n' "{ $CMD ; } 2>&1 | python3 -c \"import sys,urllib.request as u;u.urlopen(u.Request('http://10.0.2.2:$PORT/out',data=sys.stdin.buffer.read() or b'(no output)'))\"" > "$F"
# a fresh terminal each time: whatever window has focus (Escrow Center...) must not get the keys
python3 "$REPO/iso/vmctl.py" key shift; sleep 1     # wake a blanked screen
[ -z "${VMRUN_SAME_TERM:-}" ] && { python3 "$REPO/iso/vmctl.py" key ctrl-alt-t; sleep 3; }
python3 "$REPO/iso/vmctl.py" typefile "$F"
for _ in $(seq "$T"); do [ -e "$OUTF" ] && { cat "$OUTF"; exit 0; }; sleep 1; done
echo "vmrun: no output after ${T}s" >&2; exit 1
