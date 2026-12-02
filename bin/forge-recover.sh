#!/usr/bin/env bash
# forge-recover.sh — restart forge VM + reinit Forgejo after a VM crash
# Usage: bash forge-recover.sh [--slot=1]
# Run from: ouiheberg host (82.41.137.33)
set -euo pipefail

SLOT="${SLOT:-1}"
FORGE_IP="172.16.${SLOT}.2"
FORGE_KEY="/opt/firecracker/vms/forge/id_fc"
S3_KEY="${S3_KEY:-BDOPRTGHJHV298VBUBXA}"
S3_SECRET="${S3_SECRET:-ZOdlZ4R23gNg6SNoymc00CXrTfdTKHp9Il9Uak4o}"
S3_BUCKET="${S3_BUCKET:-ori-forge}"
FORGEJO_PASS="${FORGEJO_PASS:-Basalt1234!}"

echo "[forge-recover] killing old forge VM..."
/opt/firecracker/bin/fc-kill forge 2>/dev/null || true

echo "[forge-recover] spawning fresh forge VM (builder-base)..."
/opt/firecracker/bin/fc-spawn \
  --name=forge --mem=2048 --cpu=1 --disk=5 \
  --base=/opt/firecracker/builder-base.ext4

echo "[forge-recover] waiting for SSH..."
sleep 5
ssh-keygen -R "$FORGE_IP" 2>/dev/null || true

echo "[forge-recover] starting Forgejo container with S3 storage..."
ssh -o StrictHostKeyChecking=no -i "$FORGE_KEY" root@"$FORGE_IP" "
  mkdir -p /data/gitea
  docker run -d --name forgejo --restart=unless-stopped -p 3000:3000 \
    -v /data/gitea:/data/gitea \
    -e GITEA__server__HTTP_PORT=3000 \
    -e GITEA__server__ROOT_URL=https://forge.fly.ori3com.cloud/ \
    -e GITEA__database__DB_TYPE=sqlite3 \
    -e GITEA__database__PATH=/data/gitea/gitea.db \
    -e GITEA__storage__STORAGE_TYPE=minio \
    -e GITEA__storage__MINIO_ENDPOINT=fsn1.your-objectstorage.com \
    -e GITEA__storage__MINIO_ACCESS_KEY_ID=${S3_KEY} \
    -e GITEA__storage__MINIO_SECRET_ACCESS_KEY=${S3_SECRET} \
    -e GITEA__storage__MINIO_BUCKET=${S3_BUCKET} \
    -e GITEA__storage__MINIO_USE_SSL=true \
    -e GITEA__packages__ENABLED=true \
    codeberg.org/forgejo/forgejo:9.0.3
"

echo "[forge-recover] waiting for Forgejo to start..."
for i in $(seq 1 30); do
  if curl -s --max-time 2 "http://${FORGE_IP}:3000/" | grep -q "Forgejo"; then
    echo "  Forgejo is up"
    break
  fi
  sleep 2
done

echo "[forge-recover] locking install + setting secret key..."
ssh -o StrictHostKeyChecking=no -i "$FORGE_KEY" root@"$FORGE_IP" "
  sed -i 's/INSTALL_LOCK = false/INSTALL_LOCK = true/' /data/gitea/conf/app.ini
  SK=\$(openssl rand -hex 32)
  sed -i \"s/^SECRET_KEY = $/SECRET_KEY = \$SK/\" /data/gitea/conf/app.ini
  docker restart forgejo
  sleep 5
  docker exec -u git forgejo /usr/local/bin/gitea admin user create \
    --username dr-basalt --password '${FORGEJO_PASS}' \
    --email admin@ori3com.cloud --admin \
    --config /data/gitea/conf/app.ini
"

echo "[forge-recover] creating o3c-console API token..."
TOKEN=$(curl -s -X POST "http://${FORGE_IP}:3000/api/v1/users/dr-basalt/tokens" \
  -H "Content-Type: application/json" \
  -H "Authorization: basic $(echo -n "dr-basalt:${FORGEJO_PASS}" | base64)" \
  -d '{"name":"o3c-console","scopes":["read:repository","read:package"]}' \
  | python3 -c "import sys,json; print(json.load(sys.stdin).get('sha1',''))" 2>/dev/null)

echo "  Forgejo ready. Console token: ${TOKEN:-<create manually>}"
echo "[forge-recover] done — forge VM at ${FORGE_IP}:3000"
