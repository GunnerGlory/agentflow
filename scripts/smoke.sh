#!/usr/bin/env bash
# Submit a run, follow its SSE stream, and assert it completes.
set -euo pipefail
BASE=${1:-http://localhost:8080}
HDR=(-H 'content-type: application/json')
[[ -n "${AGENT_API_KEY:-}" ]] && HDR+=(-H "X-API-Key: $AGENT_API_KEY")

curl -fsS "$BASE/readyz" >/dev/null && echo "ready"
run_one() {  # $1 = workflow (single|multi)
  local RID STATUS
  RID=$(curl -fsS -XPOST "$BASE/v1/runs" "${HDR[@]}" -H "Idempotency-Key: smoke-$1-$(date +%s)" \
    -d "{\"task\":\"What is (125*4)-17?\",\"workflow\":\"$1\"}" | python3 -c 'import sys,json;print(json.load(sys.stdin)["run_id"])')
  echo "[$1] run_id=$RID"
  timeout 120 curl -fsSN "${HDR[@]}" "$BASE/v1/runs/$RID/stream" >/dev/null || true
  STATUS=$(curl -fsS "${HDR[@]}" "$BASE/v1/runs/$RID" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["status"]);print(d["final_answer"],file=sys.stderr)')
  echo "[$1] status=$STATUS"
  [[ "$STATUS" == "completed" ]]
}
run_one single
run_one multi
echo "smoke OK"
