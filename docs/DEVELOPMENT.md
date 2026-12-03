# o3c-dash — Guide de développement

Comment continuer le développement de la plateforme. Lire `docs/CONOPS.md` d'abord pour la vision.

---

## Carte du dépôt

```
o3c-dash/
├── api/server.py            # Console FastAPI (control plane) — proxy vers fcpd + scheduler + CF KV + MCP manifest
├── static/index.html        # SPA Alpine.js (une seule page, x-show par 'page')
├── bin/
│   ├── microvm-api.py        # fcpd :7700 — REST host (fc-spawn/kill, projects, Caddy rewrite, image pull skopeo)
│   ├── fc-gateway.py         # :9200 — wake-on-request proxy + reaper (scale-to-zero)
│   ├── fc-spawn / fc-kill / fc-list   # primitives Firecracker (bash)
│   ├── fc-snapshot / fc-restore       # snapshot/resume (scale-to-zero stateful, ~200ms)
│   ├── oci-to-rootfs / fc-build       # OCI image → ext4 rootfs ; git → image (sur le host)
│   └── forge-recover.sh      # redémarrage Forgejo
├── worker/
│   ├── index.js              # Cloudflare Worker o3c-router (data plane edge)
│   ├── wrangler.toml         # config (KV binding, routes)
│   └── deploy.sh             # déploiement via CF API (sans wrangler) — node pour parser le JSON
├── mcp/
│   ├── console-mcp.mjs       # serveur MCP stdio (Node, zéro-dép) wrappant l'API console
│   └── README.md
├── Dockerfile                # image de la console (python:alpine)
├── fly.toml                  # (héritage Fly)
└── docs/                     # CONOPS + ce guide
```

> ⚠️ Les binaires `fc-*`, `oci-to-rootfs`, `fc-build` vivent **sur le host** (`/opt/firecracker/bin/`).
> Les versions du repo sont la source de vérité à `scp` vers le host.

---

## Environnement de travail

- **cloudcli** (poste de pilotage) : a `node` (v22), **pas** `python3` ni `jq`. → parser du JSON en shell = `node -e`.
- **Host ouiheberg** `82.41.137.33` : AlmaLinux, python3, skopeo, zstd, Firecracker. SSH direct `root@82.41.137.33` (clé `~/.ssh/id_ed25519`).
- **microVM console** : `python server.py` tourne en **PID 1** (pas de systemd dedans). Redémarrer = respawn du VM.

---

## Procédures de déploiement

### Console (api/server.py, static/index.html)
`index.html` est servi **depuis le disque à chaque requête** → le remplacer suffit (pas de restart).
`server.py` lu au démarrage → nécessite un respawn. Procédure complète (met à jour la base rootfs) :
```bash
scp -i ~/.ssh/id_ed25519 api/server.py static/index.html root@82.41.137.33:/tmp/
ssh -i ~/.ssh/id_ed25519 root@82.41.137.33 bash -s <<'EOF'
BASE=/opt/firecracker/rootfs/o3c-console/latest.ext4; MP=/tmp/console-mnt; mkdir -p $MP
mount -o loop "$BASE" $MP
cp /tmp/server.py $MP/app/server.py; cp /tmp/index.html $MP/app/static/index.html
sync; umount $MP
/opt/firecracker/bin/fc-kill o3c-console; sleep 2
/opt/firecracker/bin/fc-spawn --name=o3c-console --base="$BASE" --mem=256 --cpu=1
EOF
```
Secrets console : `/etc/o3c-secrets.env` dans la base rootfs, sourcé par `/sbin/init` (`. /etc/o3c-secrets.env` avant `exec python server.py`). Pour les changer, loop-mount + éditer ce fichier + respawn.

### microvm-api (fcpd) & fc-gateway
```bash
scp -i ~/.ssh/id_ed25519 bin/microvm-api.py bin/fc-gateway.py root@82.41.137.33:/opt/firecracker/bin/
ssh -i ~/.ssh/id_ed25519 root@82.41.137.33 'systemctl restart o3c-microvm o3c-fc-gateway'
# vérifier : curl -s http://127.0.0.1:7700/health  → {"version":"fcpd-0.3"}
```
Le service `o3c-microvm` a `Environment=CLOUDFLARE_API_TOKEN=…` (pour le TLS Caddy généré). `ExecStart=/usr/bin/python3 /opt/firecracker/bin/microvm-api.py`.

### Worker Cloudflare (worker/)
```bash
cd worker && CF_TOKEN="cfut_…" bash deploy.sh          # upload worker + routes
cd worker && CF_TOKEN="cfut_…" bash deploy.sh --create-kv   # + crée la KV
```
Token = Workers Scripts:Edit + Workers KV:Edit + Zone Workers Routes:Edit. (cloudcli n'a pas python3 → deploy.sh parse via node.)

### Une app custom (git + Dockerfile → microVM)
```bash
ssh root@82.41.137.33 '/opt/firecracker/bin/fc-build --repo=https://github.com/dr-basalt/<repo> --project=<name> --branch=main --token=<ghp>'
# → /opt/firecracker/rootfs/<name>/<sha>.ext4 ; puis fc-spawn --name=<name> --base=…
```
fc-build spawn un VM builder éphémère (docker embarqué), build, push Forgejo, oci-to-rootfs.

---

## Recettes d'extension

### Ajouter un outil MCP
1. `api/server.py` → ajouter une entrée dans `MCP_TOOLS` (name/method/path/params) — **source unique** du manifeste.
2. Si c'est un nouvel endpoint, l'implémenter dans `server.py` (+ proxy vers fcpd si besoin).
3. `mcp/console-mcp.mjs` → ajouter l'outil dans `tools[]` (name/description/inputSchema/run).
4. Redéployer console + (le MCP local se recharge au prochain lancement de Claude Code).

### Rendre une app scale-to-zero
Toggle console (Scheduler › MicroVMs) **ou** `POST /api/projects/:name/scale2zero {enabled,idle_timeout_s}`.
Effet : `project.json.scale_to_zero=true` + `_caddy_rewrite()` route le host via le gateway `127.0.0.1:9200`.

- **Stateless** (données en S3/bakées) : laisser le défaut (kill+respawn). Nécessite une image à `ROOTFS_DIR/<name>/latest.ext4` pour le cold spawn.
- **Stateful** (registry, DB…) : ajouter `"snapshot": true` dans `project.json` → sleep via `fc-snapshot` (préserve données + RAM state), wake via `fc-restore` (~200ms). Enregistrer le VM existant comme projet (ex. forge : `{name:"forge",port:3000,machine:{mem_mb:2048},scale_to_zero:true,snapshot:true,idle_timeout_s:600}`), puis `_caddy_rewrite` le route via le gateway.
- ⚠️ Jamais sur un service à cron continu (Lago clock).

### Ajouter un provider au scheduler
`POST /api/scheduler/providers` (id, name, type, region, cost_eur_s, wake_ms, availability). Le scoring l'inclut automatiquement.

### Router un FQDN par le Worker edge (vrai broker)
1. Enregistrer l'app dans le scheduler (`scheduler_add_app`) avec `target_url`.
2. `POST /api/cf/kv/sync` → écrit `hostname:<fqdn>` dans la KV.
3. Passer l'enregistrement DNS du FQDN en **proxied** (⚠️ cert : 1-niveau gratuit, 2-niveaux → ACM/Custom Domain).

---

## Gotchas (vécu — à ne pas refaire)

| Piège | Détail / fix |
|-------|--------------|
| **oci-to-rootfs silencieux** | layers Fly en `tar+zstd` ; sans `zstd` installé, `tar --zstd` échoue en silence (`\|\| true`) → rootfs vide → kernel panic "kill init". Fix : `dnf install zstd`. À durcir : fail-loud. |
| **whiteout index.html** | `RUN rm -rf /usr/share/nginx/html` crée `.wh.index.html` ; le cleanup whiteout d'oci-to-rootfs (ordre-insensible) supprime l'index.html copié ensuite. → NE PAS rm -rf, copier par-dessus. |
| **/dev/shm absent** | l'init FC ne monte pas `/dev/shm` → Postgres meurt. Monter un tmpfs au démarrage du process pg. |
| **sshd requis** | fc-spawn attend SSH pour valider le boot ; oci-to-rootfs installe openssh (apk/apt) seulement si dispo. Si image sans apk/apt ni sshd → timeout. |
| **_caddy_rewrite écrase les routes manuelles** | il régénère tout le Caddyfile. Les routes statiques vivent dans `STATIC_ROUTES` + `EXTRA_CUSTOM_DOMAINS` + `EXTRA_SITES` de microvm-api.py — ajouter là, pas à la main dans le Caddyfile. |
| **Couplage IP/slot** | `STATIC_ROUTES`/`EXTRA_CUSTOM_DOMAINS` figent des IP (172.16.<slot>.2). Un respawn qui change de slot casse le routage. Respawner dans l'ordre des slots, ou router via gateway (IP dynamique). |
| **PID 1 = respawn** | la console tourne `python server.py` en PID 1 → pas de restart in-place, respawn du VM. |
| **cloudcli sans python3/jq** | parser le JSON en `node -e`. |
| **fichiers zéro-octet vms/<name>** | sentinelles de spawns ratés qui bloquent fc-spawn (garde teste un *dossier*) → `find vms -size 0 -delete`. |
| **ne jamais `ip link del tapN` au hasard** | tue le réseau du VM de ce slot (incident : tap4=lago). |

---

## Roadmap technique (dette + évolutions)

1. **Router tout via le gateway par nom** (supprimer les IP figées) — robustesse respawn.
2. **Persistance** project.json / scheduler.json hors rootfs éphémère (volume ou backup S3 Litestream/ZeroFS).
3. **oci-to-rootfs fail-loud** + support médiatypes larges.
4. **Scheduler → KV auto** : bascule provider à chaud avec hystérésis (le broker du brainstorm).
5. **FinOps** : table `feature_usage` (Neon) + agrégation → Lago → marge/plan ; GrowPanel pour MRR/ARR/churn.
6. **Secrets scopés** : deploy-token Fly par app, creds S3 par bucket.
7. **MCP HTTP/SSE** pour OpenClaw (aujourd'hui stdio + REST param-less).
8. **Métriques scale-to-zero** : cold-start p95, temps dormant, RAM économisée historisée.

---

## Références

- Infra Firecracker / host : mémoire `ouiheberg-firecracker`, `o3c-dash-scheduler`.
- Lago : `dr-basalt/o3c-lago` + mémoire `o3c-lago`.
- Secrets Cloudflare : vault Jarvis `cles/cloudflare-o3c.md`.
- Vision : `misc/brainstoming_middleware_broker_paas.txt`.
