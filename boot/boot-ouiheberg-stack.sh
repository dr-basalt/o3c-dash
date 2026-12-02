#!/usr/bin/env bash
# boot-ouiheberg-stack.sh — Reproductible bootstrap de la stack complète o3c sur un VPS ouiheberg vierge
# Prérequis: VPS AlmaLinux 10, /dev/kvm, accès SSH root
# Usage: ssh root@<IP> 'bash -s' < boot-ouiheberg-stack.sh
set -euo pipefail

FC_VER="v1.18.0"
ZEROFS_VER="v2.3.7"
LITESTREAM_VER="v0.5.19"
RAILPACK_VER="0.44.0"
SKOPEO_PKG="skopeo"
FORGEJO_VER="9.0.3"
FORGEJO_DOCKER="codeberg.org/forgejo/forgejo:${FORGEJO_VER}"
CADDY_CF_BIN="${CADDY_CF_BIN:-}"   # path to caddy-cf binary with CF DNS module (pre-built)

S3_ENDPOINT="${S3_ENDPOINT:-fsn1.your-objectstorage.com}"
S3_BUCKET_FORGE="${S3_BUCKET_FORGE:-ori-forge}"
S3_KEY="${S3_KEY:?set S3_KEY}"
S3_SECRET="${S3_SECRET:?set S3_SECRET}"
CF_API_TOKEN="${CF_API_TOKEN:?set CF_API_TOKEN}"

echo "======================================================"
echo " o3c Stack Bootstrap — ouiheberg VPS"
echo " $(date -u)"
echo "======================================================"

# ── 0. Packages de base ──────────────────────────────────
echo "[0] System packages..."
dnf install -y epel-release valkey nbd jq curl git python3-pip \
  nftables iproute tar gzip xz e2fsprogs util-linux socat 2>&1 | tail -5

# ── 1. Firecracker ──────────────────────────────────────
echo "[1] Firecracker ${FC_VER}..."
mkdir -p /opt/firecracker/release-${FC_VER}-x86_64
cd /tmp

# Find latest dated prefix
PREFIX=$(curl -s "https://spec.ccfc.min.s3.amazonaws.com/?list-type=2&prefix=firecracker-ci/&delimiter=/" \
  | grep -oP 'firecracker-ci/[0-9]+-[^/]+/' | sort | tail -1)
echo "  CI prefix: $PREFIX"

VMLINUX_URL="http://spec.ccfc.min.s3.amazonaws.com/${PREFIX}x86_64/vmlinux-6.18.62"
ROOTFS_URL="http://spec.ccfc.min.s3.amazonaws.com/${PREFIX}x86_64/ubuntu-24.04.squashfs"

curl -sL "https://github.com/firecracker-microvm/firecracker/releases/download/${FC_VER}/firecracker-${FC_VER}-x86_64.tgz" \
  | tar xz -C /opt/firecracker/release-${FC_VER}-x86_64

ln -sf /opt/firecracker/release-${FC_VER}-x86_64/release-${FC_VER}-x86_64/firecracker-${FC_VER}-x86_64 /usr/local/bin/firecracker
ln -sf /opt/firecracker/release-${FC_VER}-x86_64/release-${FC_VER}-x86_64/jailer-${FC_VER}-x86_64 /usr/local/bin/jailer

echo "  Downloading kernel + rootfs..."
curl -sL "$VMLINUX_URL" -o /opt/firecracker/vmlinux 2>&1
curl -sL "$ROOTFS_URL" -o /tmp/ubuntu.squashfs 2>&1
unsquashfs -d /tmp/rootfs-ub /tmp/ubuntu.squashfs
truncate -s 1G /opt/firecracker/rootfs.ext4
mkfs.ext4 -q /opt/firecracker/rootfs.ext4
mkdir -p /tmp/mnt-ub; mount /opt/firecracker/rootfs.ext4 /tmp/mnt-ub
cp -a /tmp/rootfs-ub/. /tmp/mnt-ub/
umount /tmp/mnt-ub
rm -rf /tmp/rootfs-ub /tmp/ubuntu.squashfs
echo "  Firecracker ready"

# ── 2. SSH key for VMs ───────────────────────────────────
echo "[2] FC SSH key..."
[ -f /opt/firecracker/id_fc ] || ssh-keygen -t ed25519 -N '' -C fc-vm -f /opt/firecracker/id_fc

# ── 3. Network (nftables + TAP helper) ──────────────────
echo "[3] Network..."
EXT_IF=$(ip route get 1.1.1.1 | awk '{print $5; exit}')
mkdir -p /opt/firecracker/bin
cat > /opt/firecracker/bin/fc-net-restore << NETEOF
#!/bin/sh
# Recreate NAT + DNAT tables after reboot
nft add table ip fcnat 2>/dev/null || true
nft add chain ip fcnat post '{ type nat hook postrouting priority 100; }' 2>/dev/null || true
nft add rule ip fcnat post oifname "$EXT_IF" masquerade 2>/dev/null || true
nft add table ip fcdnat 2>/dev/null || true
nft add chain ip fcdnat pre '{ type nat hook prerouting priority -100; }' 2>/dev/null || true
# Add per-VM DNAT rules here as VMs are deployed
NETEOF
chmod +x /opt/firecracker/bin/fc-net-restore

cat > /etc/systemd/system/o3c-microvm-net.service << 'SYSD'
[Unit]
Description=o3c microVM network restore
After=network.target

[Service]
Type=oneshot
ExecStart=/opt/firecracker/bin/fc-net-restore
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
SYSD
systemctl enable --now o3c-microvm-net

# ── 4. fc-spawn / fc-kill / fc-list ─────────────────────
echo "[4] fc-spawn/kill/list scripts..."
# (These are maintained in the git repo — see /opt/firecracker/bin/)
# Clone or copy from dr-basalt/o3c-dash if available
git -C /opt/firecracker || true
echo "  NOTE: copy /opt/firecracker/bin/* from an existing install or dr-basalt/o3c-dash repo"

# ── 5. microVM REST API ──────────────────────────────────
echo "[5] microVM API (port 7700)..."
cat > /etc/systemd/system/o3c-microvm.service << 'SYSD'
[Unit]
Description=o3c microVM REST API
After=network.target

[Service]
WorkingDirectory=/opt/firecracker
ExecStart=/usr/bin/python3 /opt/firecracker/bin/microvm-api.py
Restart=always

[Install]
WantedBy=multi-user.target
SYSD
# microvm-api.py must be installed separately

# ── 6. skopeo ───────────────────────────────────────────
echo "[6] skopeo..."
dnf install -y skopeo 2>&1 | tail -3

# ── 7. ZeroFS ───────────────────────────────────────────
echo "[7] ZeroFS ${ZEROFS_VER}..."
mkdir -p /opt/zerofs/configs /opt/zerofs/cache
cd /tmp
curl -sL "https://github.com/Barre/ZeroFS/releases/download/${ZEROFS_VER}/zerofs-pgo-multiplatform.tar.gz" -o zerofs.tar.gz
tar xzf zerofs.tar.gz zerofs-linux-amd64-pgo
mv zerofs-linux-amd64-pgo /opt/zerofs/zerofs
chmod +x /opt/zerofs/zerofs
ln -sf /opt/zerofs/zerofs /usr/local/bin/zerofs
systemctl enable --now valkey

# ── 8. Litestream ────────────────────────────────────────
echo "[8] Litestream ${LITESTREAM_VER}..."
cd /tmp
curl -sL "https://github.com/benbjohnson/litestream/releases/download/${LITESTREAM_VER}/litestream-${LITESTREAM_VER#v}-linux-x86_64.tar.gz" | tar xz litestream
mv litestream /opt/firecracker/bin/litestream
chmod +x /opt/firecracker/bin/litestream
ln -sf /opt/firecracker/bin/litestream /usr/local/bin/litestream

# ── 9. Railpack ──────────────────────────────────────────
echo "[9] Railpack ${RAILPACK_VER}..."
cd /tmp
curl -sL "https://github.com/railwayapp/railpack/releases/download/v${RAILPACK_VER}/railpack-linux-amd64" -o /usr/local/bin/railpack
chmod +x /usr/local/bin/railpack

# ── 10. Build webhook ────────────────────────────────────
echo "[10] Build webhook..."
# build-webhook.py + fc-build must be installed from dr-basalt/o3c-dash repo
cat > /etc/systemd/system/o3c-build-webhook.service << 'SYSD'
[Unit]
Description=o3c build webhook
After=network.target

[Service]
Environment=BUILD_WEBHOOK_SECRET=changeme
ExecStart=/usr/bin/python3 /opt/firecracker/bin/build-webhook.py
Restart=always

[Install]
WantedBy=multi-user.target
SYSD
systemctl enable o3c-build-webhook

# ── 11. Forgejo (forge microVM) ──────────────────────────
echo "[11] Forgejo setup: builder-base VM + Docker Forgejo container"

# Spawn forge VM from builder-base (has Docker pre-installed)
/opt/firecracker/bin/fc-spawn --name=forge --mem=2048 --cpu=1 --disk=5 \
  --base=/opt/firecracker/builder-base.ext4

FORGE_IP="172.16.1.2"
FORGE_KEY="/opt/firecracker/vms/forge/id_fc"
sleep 5

# Start Forgejo with S3 storage (Hetzner ori-forge bucket)
ssh -o StrictHostKeyChecking=no -i "$FORGE_KEY" root@$FORGE_IP "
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
  -e GITEA__storage__MINIO_BUCKET=${S3_BUCKET_FORGE} \
  -e GITEA__storage__MINIO_USE_SSL=true \
  -e GITEA__packages__ENABLED=true \
  codeberg.org/forgejo/forgejo:9.0.3
"
sleep 8
# Lock install + set secret key + create admin
ssh -o StrictHostKeyChecking=no -i "$FORGE_KEY" root@$FORGE_IP "
  sed -i 's/INSTALL_LOCK = false/INSTALL_LOCK = true/' /data/gitea/conf/app.ini
  SK=\$(openssl rand -hex 32)
  sed -i \"s/SECRET_KEY = \$/SECRET_KEY = \$SK/\" /data/gitea/conf/app.ini
  docker restart forgejo
  sleep 5
  docker exec -u git forgejo /usr/local/bin/gitea admin user create \
    --username dr-basalt --password '${FORGEJO_PASS:-Basalt1234!}' \
    --email admin@ori3com.cloud --admin --config /data/gitea/conf/app.ini
"
echo "  Forgejo ready at http://$FORGE_IP:3000"

# ── 12. Caddy ────────────────────────────────────────────
echo "[12] Caddy..."
# caddy-cf binary with CF DNS module must be pre-built or downloaded
# Default systemd Caddy service uses /usr/local/bin/caddy-cf
[ -f /usr/local/bin/caddy-cf ] || echo "  WARNING: caddy-cf binary not found — install separately"

echo "======================================================"
echo " Bootstrap complete!"
echo " Next steps:"
echo "  1. Set required env vars: S3_KEY, S3_SECRET, CF_API_TOKEN"
echo "  2. Install bin/ scripts from dr-basalt/o3c-dash repo"
echo "  3. Deploy console VM:"
echo "     fc-build --repo=https://github.com/dr-basalt/o3c-dash --sha=\$(git ls-remote origin HEAD | cut -c1-8) --project=o3c-console"
echo "     fc-spawn --name=o3c-console --mem=256 --cpu=1 --disk=2 --base=/opt/firecracker/rootfs/o3c-console/<SHA>.ext4"
echo "  4. Add console Caddy entry and reload: systemctl reload caddy"
echo "======================================================"
