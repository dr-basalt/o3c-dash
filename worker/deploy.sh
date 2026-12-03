#!/usr/bin/env bash
# deploy.sh — push o3c-router worker via CF API (no wrangler needed)
# Usage: CF_TOKEN=xxx [CF_ACCOUNT=yyy] bash deploy.sh [--create-kv]
# JSON parsing uses node (cloudcli has no python3/jq).
set -euo pipefail
cd "$(dirname "$0")"

CF_TOKEN="${CF_TOKEN:-}"
CF_ACCOUNT="${CF_ACCOUNT:-8667562adcfc18e1a0bdc6cf3c41b63f}"
CF_ZONE_ID="${CF_ZONE_ID:-5a22c18b316e5695060d4b9aeacdae7e}"
WORKER_NAME="o3c-router"
KV_NS_NAME="o3c-routing"

[ -n "$CF_TOKEN" ] || { echo "CF_TOKEN required"; exit 1; }

API="https://api.cloudflare.com/client/v4"
H=(-H "Authorization: Bearer $CF_TOKEN")

# node helper: read stdin JSON, print result of expression `fn(j)`
jq_node() { node -e "let s='';process.stdin.on('data',d=>s+=d).on('end',()=>{const j=JSON.parse(s);const fn=$1;process.stdout.write(String(fn(j)))})"; }

# ── 1. Resolve KV namespace id ────────────────────────────────────────────────
NS_ID=""
if [[ "${1:-}" == "--create-kv" ]]; then
  echo "Ensuring KV namespace '$KV_NS_NAME'..."
  curl -s -X POST "$API/accounts/$CF_ACCOUNT/storage/kv/namespaces" \
    "${H[@]}" -H "Content-Type: application/json" -d "{\"title\":\"$KV_NS_NAME\"}" >/dev/null || true
fi
# Always resolve id by listing (idempotent whether just-created or pre-existing)
NS_ID=$(curl -s "$API/accounts/$CF_ACCOUNT/storage/kv/namespaces?per_page=100" "${H[@]}" \
  | jq_node "(j)=>{const n=(j.result||[]).find(x=>x.title==='$KV_NS_NAME');return n?n.id:''}")
[ -n "$NS_ID" ] || { echo "ERROR: could not resolve KV namespace id"; exit 1; }
echo "KV namespace: $NS_ID"
# Persist into wrangler.toml for reference
sed -i "s/^id = .*/id = \"$NS_ID\"/" wrangler.toml 2>/dev/null || true

# ── 2. Upload Worker (ES module; multipart filename MUST match main_module) ────
echo "Uploading worker script..."
METADATA="{\"main_module\":\"worker.js\",\"compatibility_date\":\"2024-01-01\",\"bindings\":[{\"type\":\"kv_namespace\",\"name\":\"ROUTING_KV\",\"namespace_id\":\"$NS_ID\"}]}"
curl -s -X PUT "$API/accounts/$CF_ACCOUNT/workers/scripts/$WORKER_NAME" \
  "${H[@]}" \
  -F "metadata=${METADATA};type=application/json" \
  -F "worker.js=@index.js;filename=worker.js;type=application/javascript+module" \
  | jq_node "(j)=>j.success?'Worker uploaded OK':('Error: '+JSON.stringify(j.errors))"
echo

# ── 3. Add zone routes (idempotent — ignore 'already exists') ──────────────────
echo "Adding worker routes..."
for PATTERN in "*.fly.ori3com.cloud/*" "fly.ori3com.cloud/*"; do
  curl -s -X POST "$API/zones/$CF_ZONE_ID/workers/routes" \
    "${H[@]}" -H "Content-Type: application/json" \
    -d "{\"pattern\":\"$PATTERN\",\"script\":\"$WORKER_NAME\"}" \
    | jq_node "(j)=>j.success?('Route OK: '+j.result.pattern):('Route: '+JSON.stringify(j.errors))"
  echo
done

echo "Done — $WORKER_NAME deployed."
