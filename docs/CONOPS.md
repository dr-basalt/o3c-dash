# o3c-dash — CONOPS (Concept of Operations)

> **o3c control plane** — un méta-PaaS / broker multi-cloud souverain.
> Console de pilotage + data plane edge + exécution microVM Firecracker sur ouiheberg,
> avec scale-to-zero, migration depuis Fly/Koyeb, facturation Lago, et pilotage par agent (MCP).
>
> Dernière mise à jour : 2026-12-03

---

## 1. Intention

Remplacer un PaaS propriétaire (Fly.io) par une plateforme **souveraine, multi-provider, à coût maîtrisé**, où :

- une **app a un FQDN** et peut se « promener » entre providers (microVM ouiheberg, Fly, Koyeb, pod K8s, WASM) selon coût / latence de réveil / SLO ;
- le **chemin chaud** (routage de requête) est séparé de la **décision** (scoring, politique de plan) ;
- le **scale-to-zero** est natif (une app dort, se réveille à la requête, comme Fly) ;
- la chaîne **pub → feature → coût → marge → infra** est pilotable (Lago pour le billing, scheduler pour l'infra) ;
- tout est **pilotable par un agent** (Claude Code, OpenClaw) via un MCP / une API REST documentée.

Vision d'origine : `misc/brainstoming_middleware_broker_paas.txt` (hors repo) —
`FQDN → Cloudflare DNS → Worker (lit KV) → route vers le bon provider`, control plane calcule le score et écrit la KV en asynchrone.

---

## 2. Vue d'ensemble

```
                         ┌─────────────────────────── CONTROL PLANE ───────────────────────────┐
  Opérateur / Agent ───▶ │  console.fly.ori3com.cloud  (FastAPI + SPA Alpine)                   │
  (navigateur, Claude,   │   • Scheduler (apps, providers, scoring, FinOps, CF routing)         │
   OpenClaw via MCP)     │   • MicroVMs (état éveillé/dormant, toggle scale-to-zero, RAM)       │
                         │   • Migration (Fly/Koyeb/custom → ouiheberg)                         │
                         │   • MCP / API (Swagger + manifeste /api/mcp/manifest)                │
                         └───────────────┬──────────────────────────────┬───────────────────────┘
             écrit KV (async)            │                              │ REST → microvm-api (fcpd)
                 ▼                        │                              ▼
   ┌───────── DATA PLANE EDGE ────────┐  │             ┌──────────── OUIHEBERG (82.41.137.33) ────────────┐
   │ Cloudflare Worker  o3c-router    │  │             │  Caddy (TLS wildcard, DNS-01)                     │
   │  • lit KV o3c-routing            │  │             │     ├─ *.fly.ori3com.cloud + custom domains       │
   │  • route vers provider           │  │             │     ▼                                             │
   │  • fall-through origine          │  │             │  fc-gateway :9200  (wake-on-request + reaper)     │
   └──────────────────────────────────┘  │             │     ▼ spawn si dormant, attend port, proxy        │
        (actif par FQDN proxied)          │             │  Firecracker microVMs (slots TAP 172.16.<n>.2)    │
                                          │             │     • console  • forge  • lago (résident)         │
                                          │             │     • mehdibaehr-attraction (scale-to-zero)       │
                                          │             │  microvm-api (fcpd :7700) = fc-spawn/kill +       │
                                          │             │     projects + Caddy rewrite + image pull         │
                                          │             └───────────────────────────────────────────────────┘
```

Deux chemins de routage **coexistent** :

| Chemin | Quand | Statut |
|--------|-------|--------|
| **Caddy direct** (ouiheberg) | FQDN DNS-only → IP ouiheberg → Caddy → gateway/VM | **actif** (défaut aujourd'hui) |
| **Worker edge** (CF o3c-router) | FQDN *proxied* → Worker lit KV → route | **déployé, armé** (actif quand un FQDN passe en proxied) |

---

## 3. Composants

| Composant | Rôle | Où | Repo |
|-----------|------|-----|------|
| **Console** (`api/server.py` + `static/index.html`) | Control plane : UI + API REST | microVM `o3c-console` (172.16.2.2:8080), `console.fly.ori3com.cloud` | `dr-basalt/o3c-dash` |
| **microvm-api / fcpd** (`bin/microvm-api.py`) | REST host : fc-spawn/kill, projects, Caddy rewrite, image pull (skopeo) | host ouiheberg :7700 (systemd `o3c-microvm`) | idem |
| **fc-gateway** (`bin/fc-gateway.py`) | Scale-to-zero : wake-on-request + reaper d'inactivité | host :9200 (systemd `o3c-fc-gateway`) | idem |
| **fc-spawn/kill/list** (`bin/`) | Primitives Firecracker (slot/TAP/rootfs/boot) | host `/opt/firecracker/bin/` | idem |
| **o3c-router** (`worker/index.js`) | Data plane edge : KV → route provider | Cloudflare Worker + KV `o3c-routing` | idem (`worker/`) |
| **MCP server** (`mcp/console-mcp.mjs`) | Wrapper MCP (stdio) de l'API console pour agents | Node local (cloudcli), `.mcp.json` | idem (`mcp/`) |
| **Caddy** (caddy-cf) | Ingress TLS (wildcard DNS-01 Cloudflare) | host, `/etc/caddy/Caddyfile` (généré par fcpd) | — |
| **Lago** | Billing / metering / entitlements | microVM `lago` résident, `lago.fly.ori3com.cloud` | `dr-basalt/o3c-lago` |
| **Forgejo** | Registry OCI + git | microVM `forge` (172.16.1.2:3000) | — |

---

## 4. Flux opérationnels

### 4.1 Routage d'une requête (chemin chaud, aujourd'hui)
```
client → DNS (ori3com.cloud) → IP ouiheberg 82.41.137.33 → Caddy :443
  → si host résident      : reverse_proxy IP_VM:port           (console, forge, lago)
  → si host scale-to-zero : reverse_proxy 127.0.0.1:9200 (fc-gateway)
       → gateway résout le projet par le 1er label du Host
       → si VM dormant : fc-spawn (~3.5s) + attend le port TCP
       → proxy vers IP_VM:port   (header X-O3C-Woke)
```

### 4.2 Scale-to-zero (comme Fly) — deux mécanismes
Un projet porte `scale_to_zero: true` + `idle_timeout_s` (+ `snapshot: true` si stateful).

| Mécanisme | Pour | Sleep | Wake | Préserve données ? |
|-----------|------|-------|------|--------------------|
| **kill + respawn** (défaut) | apps **stateless** (données en S3/bakées) | `fc-kill` | `fc-spawn` depuis l'image (~4s) | non (rootfs neuf) |
| **snapshot / resume** (`snapshot:true`) | apps **stateful** (forge, bases…) | `fc-snapshot` (pause + Full snapshot + kill → RAM libérée, disque gardé) | `fc-restore` (**~200ms**, état mémoire + disque préservés) | **oui** |

- **Réveil** : toute requête passe par fc-gateway → si snapshot présent → `fc-restore` ; sinon cold `fc-spawn`.
- **Reaper** : thread fc-gateway (30s) → projets inactifs > timeout → `fc-snapshot` (stateful) ou `fc-kill` (stateless).
- Toggle via console (onglet Scheduler › MicroVMs) ou `POST /api/projects/:name/scale2zero`.
- Snapshot Firecracker v1.18 : fichier mémoire = taille RAM du VM (forge 2 Go) sur disque ; restore ~175ms mesuré. Validé sur forge (registry) : ~1.76 Go RAM récupérés, réveil HTTP 200 en ~690ms, données intactes.
- ⚠️ **Ne JAMAIS activer sur Lago** (le clock de facturation doit tourner en continu ; un VM en pause ne fait pas tourner son cron).

### 4.3 Control plane → data plane edge (routage CF)
- Le scheduler (console) calcule un **score par provider** : `0.4·(wake/slo) + 0.4·(cost/budget) + 0.2·(1−sla)` → argmin.
- `POST /api/cf/kv/sync` écrit `hostname:<fqdn> → {target, provider, wake_ms, …}` dans la KV `o3c-routing`.
- Le Worker `o3c-router` lit la KV en hot-path ; **indépendant de la console** (si la console tombe, la KV persiste, le Worker route toujours).
- S'active sur un FQDN quand son enregistrement DNS passe **proxied** (nuage orange). Univ. SSL couvre un niveau (`*.ori3com.cloud`) ; 2 niveaux (`*.fly.ori3com.cloud`) → ACM 10$/mo OU Custom Domains OU nommage 1-niveau.

### 4.4 Migration d'une app (Fly/Koyeb → ouiheberg)
```
flyio_list_apps → pull_fly_image (skopeo login + oci-to-rootfs) → register_project (env injecté)
  → deploy_project (fc-spawn + Caddy) → [cutover DNS A→82.41.137.33] → [fly scale 0]
```
Pilotable param-less (secrets côté console) depuis la console ou un agent MCP. Exemple vécu : `mehdibaehr-attraction` migré + cutover DNS, laissé scale-to-zero.

### 4.6 Overcommit RAM (densité)
La somme des RAM **allouées** peut dépasser la RAM physique du nœud, car Firecracker ne commit que les pages réellement touchées (demand-paging) — ex. lago alloué 3072 MiB mais ~1000 MiB réels. Activé sur ouiheberg :
- **KSM** (dédup des pages identiques entre VMs de même base) — `o3c-ksm.service`.
- **swap 4 Go** (filet quand l'usage réel dépasse le physique) + `vm.overcommit_memory=1`, `vm.swappiness=10`.
- **Visibilité console** : carte « RAM allouée / réelle » (RSS des process firecracker) + ratio overcommit ; `/api/host` expose `vm_rss_used_mib`, `mem_total_mib`, `swap_total_mib`, `ksm`.
- **Niveau suivant** (à construire) : **balloon device** Firecracker par VM → réclamer dynamiquement la RAM libre des guests (overcommit maîtrisé sans dépendre du swap).

### 4.5 Facturation / FinOps (cible)
- **Lago** = vérité billing (MRR/ARR/usage/entitlements), déployé résident.
- **Table `feature_usage`** (Neon, à coder) = COGS par feature → marge par plan.
- Boucle : pub → feature → coût → marge → le broker choisit le provider qui tient le SLO sans casser la marge du plan.

---

## 5. Topologie & conventions

- **Host** : ouiheberg `82.41.137.33` (AlmaLinux, /dev/kvm). Bastion `91.99.146.35`. SSH direct root@82.41.137.33.
- **microVMs** : slots 1..50, IP `172.16.<slot>.2` (guest) / `.1` (host, gateway TAP). Clé SSH partagée `/opt/firecracker/id_fc`.
- **Domaines** : `*.fly.ori3com.cloud` + `fly.ori3com.cloud` → 82.41.137.33 (DNS-only). Custom domains (ex. `mehdibaehr-attraction.ori3com.cloud`) en enregistrements dédiés.
- **TLS** : Caddy wildcard via DNS-01 Cloudflare (token DNS-edit).
- **Registry** : Forgejo `forge.fly.ori3com.cloud` (dr-basalt).
- **project.json** (`/opt/firecracker/projects/<name>/project.json`) : `name, port, machine.{mem_mb,vcpu}, env, vm_ip, status, scale_to_zero, idle_timeout_s, base_rootfs?`.

---

## 6. Sécurité

- **Posture broker** : les secrets (Fly, Cloudflare, S3) vivent **côté console** (`/etc/o3c-secrets.env`, sourcé dans PID 1 via `/sbin/init`). Les agents (OpenClaw) appellent **param-less** → ne détiennent aucun secret master.
- **Tokens Cloudflare** (vault Jarvis `cles/cloudflare-o3c.md`) : Workers-token `cfut_…` (Workers/KV/Routes), DNS-token `d9cK…` (DNS + lecture routes), Global API Key (god-mode, WAF/settings — usage exceptionnel).
- **S3 Hetzner** : creds project-level (tous buckets) — à scoper à terme.
- `.mcp.json` (racine workspace, hors repo) contient des tokens en clair → hors git.

---

## 7. Runbook (procédures)

Voir `docs/DEVELOPMENT.md` pour le détail des commandes. Résumé :

| Opération | Procédure |
|-----------|-----------|
| MAJ console (server.py/index.html) | loop-mount `rootfs/o3c-console/latest.ext4` → copier → `fc-kill`+`fc-spawn` (python = PID 1) |
| MAJ microvm-api / fc-gateway | `scp` → `systemctl restart o3c-microvm` / `o3c-fc-gateway` |
| MAJ Worker CF | `worker/deploy.sh` (CF API, pas de wrangler) |
| Déployer une app (git+Dockerfile) | `fc-build --repo=… --project=…` → `fc-spawn` |
| Migrer une app Fly | flow §4.4 (console ou MCP) |
| Activer scale-to-zero | console Scheduler › MicroVMs (toggle) ou `/api/projects/:name/scale2zero` |
| Reprise après crash host | `fc-net-restore` + respawn VMs dans l'ordre des slots (IP sensibles) |

---

## 8. État actuel vs roadmap

**Live (2026-12-03)** : console, microvm-api v0.3 (fcpd), fc-gateway (scale-to-zero), Worker o3c-router + KV (armé), Lago, Forgejo, MCP console (16 outils), migration mehdibaehr + cutover, page MCP/Swagger, onglet MicroVMs.

**Durcissements prioritaires** (dette connue) :
1. **Routage couplé à l'IP/slot** → le gateway lit déjà l'IP dynamiquement ; généraliser (supprimer les IP figées de `STATIC_ROUTES`/`EXTRA_CUSTOM_DOMAINS`, tout router via gateway par nom).
2. **Persistance** : `api/data/scheduler.json` et `project.json` vivent dans le rootfs du VM → un respawn depuis la base les perd. Monter un volume/backup S3 (ZeroFS/Litestream).
3. **oci-to-rootfs** doit **fail-loud** (ne pas `|| true` les erreurs d'extraction ; a causé un rootfs vide silencieux sur layers zstd sans zstd installé).
4. **Secrets** : scoper le token Fly (deploy-token par app) et les creds S3 (par bucket).

**Évolutions** :
- Scheduler → écriture KV automatique + bascule provider à chaud (le vrai broker du brainstorm).
- Pilotage TCO/MRR/ARR/churn (Lago + GrowPanel + table feature_usage).
- Pont HTTP/SSE du MCP pour OpenClaw (aujourd'hui stdio + REST).
- Durabiliser le wake shim (métriques dormant/éveillé historisées, cold-start p95).
