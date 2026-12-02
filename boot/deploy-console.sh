#!/usr/bin/env bash
# deploy-console.sh — build & deploy o3c-dash as a microVM on ouiheberg
# Usage: bash deploy-console.sh [--rebuild]
set -euo pipefail

OUIHEBERG="root@82.41.137.33"
BASTION="root@91.99.146.35"
FORGE="forge.fly.ori3com.cloud"
FORGE_USER="dr-basalt"
FORGE_PASS="${FORGE_PASS:-Basalt1234!}"
IMAGE="${FORGE}/${FORGE_USER}/o3c-console:latest"
VM_NAME="o3c-console"
VM_MEM=256
VM_CPU=1
VM_DISK=2

ssh_host() { ssh -J "$BASTION" "$OUIHEBERG" "$@"; }

echo "=== o3c Console — build & deploy ==="

# 1. Build Docker image locally
echo "[1/5] Build Docker image…"
docker build -t "$IMAGE" "$(dirname "$0")/.."

# 2. Push to Forgejo registry
echo "[2/5] Push to Forgejo registry…"
docker login "$FORGE" -u "$FORGE_USER" -p "$FORGE_PASS"
docker push "$IMAGE"
echo "  pushed: $IMAGE"

# 3. Convert OCI → ext4 rootfs on ouiheberg
echo "[3/5] Convert OCI → rootfs on ouiheberg…"
ssh_host "
  skopeo login $FORGE -u $FORGE_USER -p $FORGE_PASS
  mkdir -p /opt/firecracker/rootfs/o3c-console
  /opt/firecracker/bin/oci-to-rootfs $IMAGE /opt/firecracker/rootfs/o3c-console/latest.ext4 --size=2 2>&1
"

# 4. Kill existing console VM if any
echo "[4/5] Kill existing VM (if any)…"
ssh_host "fc-kill $VM_NAME 2>/dev/null || true"
sleep 1

# 5. Spawn new console VM
echo "[5/5] Spawn microVM…"
# HOST_API_URL uses the TAP gateway — determined by the slot assigned
ssh_host "
  RESULT=\$(fc-spawn \\
    --name=$VM_NAME \\
    --mem=$VM_MEM \\
    --cpu=$VM_CPU \\
    --disk=$VM_DISK \\
    --base=/opt/firecracker/rootfs/o3c-console/latest.ext4 \\
    2>&1)
  echo \"\$RESULT\"
  GUEST_IP=\$(echo \"\$RESULT\" | python3 -c 'import json,sys; d=json.loads([l for l in sys.stdin.read().splitlines() if l.startswith(\"{\")][0]); print(d[\"guest_ip\"])' 2>/dev/null || echo '?')
  echo \"Guest IP: \$GUEST_IP\"
"

echo "=== Deploy complete ==="
echo "Dashboard: https://console.fly.ori3com.cloud"
echo "Add DNS: console.fly.ori3com.cloud → 82.41.137.33 (Cloudflare proxied)"
echo "Add Caddy rule (see boot/caddy-console.conf)"
