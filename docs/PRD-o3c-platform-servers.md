# PRD / ADR — o3c platform : Serveurs, MicroVM, MicroVPS & aiguilleur multi-provider

> Statut : **proposé** (2026-12-16). Fait suite à l'incident « coolify sur ouiheberg »
> (hôte 8 Go écrasé par un control-plane + un parc d'apps → OOM de vps-auto). Leçon :
> **séparer l'orchestration de capacité de l'exécution des apps**, et ne jamais entasser
> les cibles de déploiement sur l'orchestrateur.

## 1. Vision

Deux plans, deux produits, un seul aiguilleur :

```
┌─ console.fly (o3c-dash) ───────────── CONTROL PLANE ───────────────────────┐
│  Possède: providers, provisioning de serveurs, l'AIGUILLEUR (placement +   │
│  scale), le catalogue + standard wal-s3, les SLO/TTS/coûts, la KV routing   │
│  (source de vérité du désir). DÉCIDE où/quand/comment/quel format.          │
│  Menus: Serveurs · MicroVM · MicroVPS · Catalogue · Scheduler · Secrets     │
└────────────────────────────────────────────────────────────────────────────┘
      │ provisionne la capacité (microVPS docker) + publie l'intention
      ▼
┌─ render / Coolify (build.ori3com.cloud) ─── DATA PLANE ────────────────────┐
│  EXÉCUTE: build git→OCI, deploy & run des apps sur les microVPS, lifecycle. │
│  Déclare aussi des apps (git deploy) mais DÉFÈRE le placement à l'aiguilleur.│
│  Rapporte les "actuals" (état réel) au control plane.                       │
└────────────────────────────────────────────────────────────────────────────┘
      │ les apps tournent dans…
      ▼
   microVPS (capacité réelle: PVM Hetzner, cx, OVH, exoscale, fly…), état S3/wal-s3
```

**Règle d'or** : ouiheberg (8 Go) reste **léger** = backplane console + microVMs scale-to-zero.
Les cibles de déploiement (microVPS qui font tourner onedev/convex/…) vivent sur de la
**vraie capacité** provisionnée à la demande, jamais sur l'orchestrateur.

## 2. Rôles — qui fait quoi (le "bon endroit")

| Capacité | Control plane (console.fly) | Data plane (render/build.ori3com) |
|---|---|---|
| Providers & provisioning serveurs | **owner** (adapters TF/API) | consomme les serveurs produits |
| Aiguilleur (placement par SLO/TTS/coût) | **owner** | appelle pour savoir OÙ déployer |
| Build git→OCI | — | **owner** (Coolify/Nixpacks/Dockerfile) |
| Déploiement/run sur microVPS | ordonne (desired state) | **owner** (exécute) |
| Scale / zero-to-scale / rescale | **owner** (décision) | applique (start/stop/redeploy) |
| Catalogue d'apps + standard wal-s3 | **owner** | publie des apps conformes |
| Routing hot-path (CF Worker + KV) | **owner de la KV** | — (le Worker lit la KV) |
| Déclaration d'une app | possible | possible → réconcilié par le control plane |
| État réel (actuals) | agrège | **émet** |

Un seul **reconciler** : le scheduler de console.fly. Peu importe où l'app est déclarée
(console ou build), c'est lui qui choisit provider/format et maintient la KV de routing.

## 3. Menus console.fly (o3c-dash)

### 3.1 `Serveurs` (NOUVEAU)
Provisionner un serveur chez un provider, UI **ou headless** (même adapter).
- **Choix du provider** : ouiheberg · Hetzner (cx/PVM) · OVH · Exoscale · Scaleway · Fly.io · (extensible).
- **Avertissement d'engagement / granularité de facturation** affiché AVANT provision :
  | Provider | Granularité | Engagement mini |
  |---|---|---|
  | ouiheberg | mensuelle | **au mois** |
  | Hetzner | horaire | à l'heure |
  | Exoscale | seconde | à la seconde |
  | Scaleway | minute/heure | selon offre |
  | Fly.io | seconde | à la seconde |
  → le champ `billing_granularity` + `min_commitment` vit dans le registry provider.
- **Mode k8s-managed ou standalone** : case « rattacher à origin-k8s » → le serveur rejoint
  le cluster **via Cilium** (cf `origin-k8s-cl1`, Cilium déjà en place) comme node ;
  sinon = hôte docker standalone (cible Coolify) ou hôte microVM (firecracker/PVM).
- Adapter de provisioning par provider : Terraform (cf `o3c-pvm-hetzner`) ou API cloud ;
  sortie = un serveur enregistré (IP, SSH key, capacité, coût, granularité, k8s|docker|microvm).

### 3.2 `MicroVM` (RENOMMÉ depuis « Machines »)
Les microVMs firecracker du backplane console (scale-to-zero snapshot/kill, cf CONOPS §4.2).
Inchangé fonctionnellement, juste renommé.

### 3.3 `MicroVPS` (NOUVEAU)
Vue des VMs docker-capables = **cibles de déploiement**.
- Voir ce qui a été provisionné par **render/o3c** (Coolify via build.ori3com.cloud, UI ou headless).
- **Créer un microVPS directement** (console provisionne via un provider puis l'enregistre
  comme serveur Coolify).
- Chaque microVPS : provider, RAM/vCPU, coût, granularité, storage S3, statut, apps hébergées.

## 4. Secrets pré-provisionnés (vault OOB)

Pré-charger dans le secret-store console (param-less côté agents), depuis le vault OOB :
- **Git token** (compte `kurushi9000@gmail.com`) ← vault OOB sur **o3c-hostinger-archive**.
- **Fly token** ← vault OOB, ou à défaut **vault Jarvis** (coffre Obsidian syncthing sur le bastion,
  cf memory `o3c-secrets-vault-map`).
- Clés S3 Hetzner (déjà en place), creds providers (Hetzner/OVH/Exoscale/Scaleway) au provisioning.
Posture broker : les secrets vivent **côté console** (`/etc/o3c-secrets.env`), jamais chez les agents.

## 5. Standard d'app « wal-s3 » (conformité catalogue)

Toute app — issue du **catalogue** OU d'un **deploy git → image docker → OCI publiée** — doit
déclarer sa conformité pour être éligible au scale-to-zero + placement :
- **État externalisé S3/wal-s3** : données durables hors du rootfs (S3 direct, Litestream/WAL→S3,
  CNPG barman→S3…). Le local est **jetable** → respawn/restore sûr.
- **Endpoint ready/health** (pour wake-on-request + reaper).
- **SLO déclaré** : disponibilité cible, budget **wake_ms** (zero-to-scale).
- **TTS** (cold-start mesuré) + **budget coût/mois**.
- **Manifest d'app** (catalogue) : `{image_oci, ports, env, volumes→s3, health, slo{wake_ms,avail},
  tts_ms, cost_budget, stateful?}`. Non-conforme = pas de scale-to-zero (résident facturé plein).

## 6. Déclaration double + aiguillage

Une app/microvm/microvps peut être déclarée dans **console.fly** OU **build.ori3com.cloud** :
- **build (git deploy)** : repo → build OCI → **enregistre l'app auprès du control plane** →
  l'aiguilleur choisit le provider/format → provisionne/sélectionne le microVPS → render déploie là.
- **console** : déclaration directe (catalogue) → même aiguilleur → même exécution.
- **Un seul aiguilleur** (scheduler console) : score par provider
  `0.4·(wake/slo) + 0.4·(cost/budget) + 0.2·(1−sla)` (déjà implémenté) **étendu** avec la
  durée d'uptime (résident long → provider mensuel/moins cher ; bursty → scale-to-zero cx/sec).
- La **KV de routing** (`o3c-routing`, Worker CF hot-path) reste autoritative côté console.

## 7. Politique de scale / rescale (le "bon moment, bon format")

L'aiguilleur décide dynamiquement selon :
- **durée d'uptime** : app qui tourne 24/7 → placement résident bon marché (mensuel) ;
  app ponctuelle → scale-to-zero (facturation sec/heure).
- **TTS zero-to-scale** vs **SLO wake_ms** : si le cold-start dépasse le budget SLO →
  garder chaud (min replicas 1) ou pré-warm ; sinon dormir.
- **coût** : arbitrage granularité (sec/heure/mois) × uptime observé.
- **rescale** = déplacer l'app vers un meilleur provider/format quand le profil change
  (ex : une app bursty devenue 24/7 migre de cx-horaire vers ouiheberg-mensuel ; une app
  idle migre vers scale-to-zero). Format cible : microVM firecracker / microVPS docker /
  pod k8s (Cilium) / Worker wasm selon le scoring.

## 8. Mapping à l'existant (ne rien réinventer)

- Scheduler + registry providers + scoring : **déjà** dans `o3c-dash` (CONOPS §5, `/api/scheduler`).
- Scale-to-zero snapshot/restore (microVM) : **déjà** (`fc-snapshot`/`fc-restore`, CONOPS §4.2).
- PVM Hetzner (capacité microVPS) : **déjà** (`o3c-pvm-hetzner`, `5.222.22.12:7700`).
- origin-k8s + Cilium (option k8s-managed) : **déjà** (`origin-k8s-cl1`).
- Coolify = data plane PaaS : **déjà** (build.ori3com.cloud), à brancher comme exécuteur.
- Routing KV + Worker o3c-router : **déjà** (CONOPS §5).
Reste à construire : menus Serveurs/MicroVPS + adapters providers + le standard wal-s3 +
le contrat console⇄render (déclaration/aiguillage/actuals) + extension scoring par uptime.

## 9. Lotissement (Task Master `o3c-platform`)

1. Renommer menu Machines → MicroVM ; stub menu MicroVPS + API.
2. Registry provider étendu : `billing_granularity`, `min_commitment`, `provisioner`, `k8s_join`.
3. Menu Serveurs : provision UI+headless, warning engagement, option Cilium/k8s.
4. Adapters provisioning : ouiheberg (fc), PVM Hetzner (TF, PoC #1), puis Hetzner cx / Exoscale / Scaleway / OVH / Fly.
5. Secret-store : import git token + fly token depuis vault OOB (o3c-hostinger-archive / Jarvis).
6. Standard wal-s3 : schéma manifest d'app + validateur de conformité.
7. Contrat console⇄render : endpoint « register app » (depuis build), aiguillage, retour actuals.
8. Extension scoring : facteur uptime + politique rescale.
9. Migration du parc vps-auto → microVPS PVM (onedev/convex/code-server/o3c-render/ntfy), données préservées.
10. Décommission vps-auto d'ouiheberg ; coolify en scale-to-zero ou migré.

## 11. Pilier — Couche d'agrégation de capacités : **actions composites** (agent-thin)

Principe fondateur (découle de l'expérience : migrer une app « à la main » = des dizaines
d'étapes SSH/docker/API, cher en tokens et fragile). **On n'empile pas des outils bas-niveau ;
on expose des ACTIONS composites, déjà orchestrées, réutilisant les moteurs existants.**

- **Réutiliser l'hérité, ne pas réimplémenter.** Coolify (render) sait déjà *build (git→OCI),
  deploy, compose, logs, lifecycle*. console.fly **invoque** l'API Coolify pour ça ; il n'ajoute
  QUE ce que Coolify ignore : provisioning multi-provider, placement, overlay/volumes, migration,
  scale. Idem pour fcpd/microvm-api (spawn/snapshot), les providers (TF/API), S3.
- **L'API/MCP expose des DONNÉES *et* des ACTIONS.** Chaque UI appelle ces mêmes actions ;
  l'API de l'UI est une **façade qui agrège les API sous-jacentes** (Coolify + fcpd + providers + S3).
- **Agent-thin, token-cheap.** Un agent qui call le MCP de console.fly ou de build.ori3com.cloud
  réalise une opération complexe (migration, provisioning, scale) en **un seul appel** — toute
  l'orchestration vit dans le control plane, pas dans le raisonnement de l'agent.

### Surface d'actions composites à exposer (console.fly API + MCP)
| Action composite (1 appel) | Orchestre (sous le capot) |
|---|---|
| `provision_server(provider, spec, mode)` | adapter TF/API du provider → serveur prêt (SSH+docker) → enregistré |
| `register_coolify_server(server)` | injecte clé Coolify → `POST /api/v1/servers` → valide → crée réseau `coolify` |
| `migrate_app(app, from_server, to_provider)` | provision microVPS → register Coolify → **transfert volumes** (wal-s3/rsync) → redeploy compose-service → vérifie données → cutover routing |
| `deploy_from_catalogue(manifest, placement?)` | valide conformité **wal-s3/SLO** → aiguilleur choisit provider → provision/sélection microVPS → deploy Coolify → route |
| `scale_app(app) / rescale(app)` | lit uptime/TTS/coût → sleep/wake (snapshot) ou déplace de format/provider |
| `sleep_vm / wake_vm(name)` | `fc-snapshot`/`fc-restore` (jamais fc-kill destructif) |

Coté data plane, **build.ori3com.cloud (Coolify) garde son API/MCP** (build+deploy) ; console.fly
l'**agrège** et ajoute les actions manquantes. Résultat : « migrer onedev vers PVM Hetzner » =
`migrate_app(onedev, vps-auto, pvm-hetzner)` — banal et peu coûteux, rejouable, idempotent.

### Implémentation
- Les actions vivent dans `microvm-api.py` (control plane) + sont **wrappées** dans le
  MCP console (`mcp/console-mcp.mjs`) comme outils. Elles appellent : l'API Coolify (token),
  fcpd/ch-spawn (providers), le transfert de volumes, la KV routing.
- Chaque action = **idempotente + journalisée** (rejouable, auditable) et renvoie un résultat
  structuré (statut + ids + endpoints) exploitable par un agent.

## 10. Non-objectifs (pour cette itération)
- Multi-tenant/facturation externe (Lago gère déjà le billing truth).
- Auto-scaling horizontal fin par app (après le placement mono-instance + scale-to-zero).
