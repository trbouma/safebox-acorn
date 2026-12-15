#!/usr/bin/env bash
# Keep live credentials and service configuration out of the disposable lab.
set -euo pipefail
if [[ ${1:-} != --isolated ]]; then
    exec env -i PATH="$PATH" /bin/bash "$0" --isolated
fi
cd "$(dirname "$0")/.."
umask 077
root="$PWD"
lab=$(mktemp -d /tmp/acorn-clear.XXXXXXXX)
cd "$lab"
trap 'for pid in ${relaypid:-} ${mintpid:-}; do kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; done; case "$lab" in /tmp/acorn-clear.????????) rm -rf "$lab";; esac' EXIT
export HOME="$lab" TMPDIR="$lab" PYTHONDONTWRITEBYTECODE=1 PYTHON_DOTENV_DISABLED=1
python="$root/.venv/bin/python"
clear="$root/../clear"
spur="$root/../spurline"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=127.0.0.1 -addext subjectAltName=IP:127.0.0.1 -keyout tls.key -out tls.pem 2>/dev/null
export SSL_CERT_FILE="$lab/tls.pem"
cat > mint.py <<'PY'
import json
from pathlib import Path
from test_clear import create_app, settings, issue_proof, TestClient
cfg = settings(Path.cwd())
mint = create_app(cfg)
with TestClient(mint) as client:
    note = issue_proof(client, mint.state.keyset, amount=1)
Path("seed.json").write_text(json.dumps(note))
Path("unit").write_text(mint.state.keyset.unit)
app = create_app(cfg, surface="public")
PY
serve() {
    exec "$1" -B -m uvicorn "$2" --host 127.0.0.1 --port 0 --ssl-keyfile tls.key --ssl-certfile tls.pem "${@:3}"
}
PYTHONPATH="$clear/src:$clear/tests:$lab" serve "$clear/.venv/bin/python" mint:app >mint.log 2>&1 &
mintpid=$!
SPURLINE_DATABASE="$lab/relay.db" serve "$spur/.venv/bin/python" spurline.main:create_app --factory >relay.log 2>&1 &
relaypid=$!
port() {
    for i in $(seq 1 80); do
        if grep -q 'Uvicorn running' "$1"; then sed -n 's/.*running on https:\/\/127\.0\.0\.1:\([0-9]*\).*/\1/p' "$1"; return; fi
        sleep .15
    done
    echo "Failed to start $1" >&2
    exit 1
}
mint="https://127.0.0.1:$(port mint.log)"
relay="wss://127.0.0.1:$(port relay.log)"
export PYTHONPATH="$root:$lab"
cat > fund.py <<'PY'
import asyncio, json, logging
from pathlib import Path
from types import SimpleNamespace
from acorn.acorn import Acorn
from acorn.models import Proof
from tests.clear_recovery import reopen, wallet
logging.disable(logging.CRITICAL)
async def fund():
    config, _ = reopen(SimpleNamespace(key=Path("pair.key"), state=Path("state")))
    config["funder"] = Acorn.generate_recovery_material()
    funder = wallet(config, "funder")
    await funder.add_clear_proof_event(mint=config["mint"], unit=config["unit"],
                                      proofs=[Proof(**json.loads(Path("seed.json").read_text()))])
    result = await funder.send_clear_transfer(amount=1, mint=config["mint"], unit=config["unit"],
                    recipient=config["sender"]["npub"], relay=config["relay"])
    Path("event").write_text(result["event_id"])
asyncio.run(fund())
PY
run_test() {
    "$python" -B -m tests.clear_recovery --key pair.key --state state "$@"
}
run_test prepare --mint "$mint" --relay "$relay" --unit "$(cat unit)" >/dev/null
"$python" -B fund.py
run_test interrupt --allow-one-credit --event "$(cat event)"
run_test status
run_test resume --allow-one-credit
run_test resume --allow-one-credit
run_test status
swaps=$(grep -c 'POST /v1/swap HTTP/1.1" 200' mint.log)
restores=$(grep -c 'POST /v1/restore HTTP/1.1" 200' mint.log)
echo "Successful swaps: $swaps (fund, accept, sweep, accept). Restores: $restores."
test "$swaps" = 4
test "$restores" = 1
