# Migration d'un pod/déploiement Kubernetes → microVM o3c

> Proposition de conception. À exécuter depuis la console o3c (ou un agent via MCP).
> Même pipeline que la migration Fly (`pull image → rootfs → spawn → route`), avec une
> étape amont « extraire la spec K8s » et une étape aval « migrer l'état (PVC) si stateful ».

---

## 1. Principe

Un pod K8s = une (ou plusieurs) **image(s) OCI** + **env** + **ports** + **ressources** + éventuellement un **état** (PVC). Une microVM o3c sait déjà exécuter une image OCI (pull skopeo → `oci-to-rootfs` → `fc-spawn`). Migrer = extraire la spec, rejouer le pipeline, migrer l'état si besoin, router.

```
kubectl get deploy/pod -o json ──▶ extraire {image, env, port, resources, PVC?}
        │
        ▼
pull_image (skopeo, registry + creds)  ──▶  oci-to-rootfs  ──▶  rootfs ext4
        │
        ▼
register_project {name, port, env, mem=limits.memory, vcpu=limits.cpu}
        │                              └─ (stateful) migrer PVC → disque VM (rsync) ou monter S3
        ▼
deploy_project  ──▶  fc-spawn  ──▶  Caddy route (<name>.fly.ori3com.cloud) [+ custom domain]
        │
        ▼
cutover : Ingress/DNS → ouiheberg ; scaler le Deployment K8s à 0
```

---

## 2. Ce qui existe déjà (réutilisable tel quel)

| Brique | Endpoint console | Rôle |
|--------|------------------|------|
| Pull image (docker-less) | `POST /api/flyio/pull` → fcpd `/v1/images/pull` | **à généraliser** : skopeo login `<registry>` + oci-to-rootfs. Marche pour N'IMPORTE quel registre (fly/ghcr/forgejo/docker.io), pas que Fly. |
| Register projet | `POST /api/projects {name,port,env}` | crée l'entrée de routage, injecte env (S3 broker-side) |
| Deploy | `POST /api/projects/:name/deploy` | fc-spawn depuis le rootfs pullé + Caddy |
| Scale-to-zero | `POST /api/projects/:name/scale2zero` | wake-on-request (snapshot si stateful) |

> La seule **brique à construire** côté plateforme est l'**extraction de la spec K8s** (pod → {image,env,port,resources,pvc}) + le **pull générique multi-registre**.

---

## 3. À construire

### 3.1 Pull générique multi-registre
`fcpd /v1/images/pull` fait déjà `skopeo login <registry> + oci-to-rootfs`. Exposer côté console un endpoint neutre :
```
POST /api/images/pull { image, name, registry_token? }
```
(renommage/aliasing de `flyio/pull` ; le `registry` est déduit du 1er segment de `image`).

### 3.2 Extraction de la spec K8s
Deux modes au choix :

**A. L'opérateur colle le JSON** (zéro accès cluster requis — idéal pour « une autre conversation / un autre outil ») :
```
POST /api/k8s/plan { manifest: <sortie de `kubectl get deploy X -o json`> }
→ renvoie { name, image, env:{...}, port, mem_mb, vcpu, pvcs:[...], warnings:[...] }
```
Le backend parse : `spec.template.spec.containers[0]` → `image`, `env[]` (résout `valueFrom.secretKeyRef`/`configMapKeyRef` → à fournir en clair ou via le broker), `ports[0].containerPort`, `resources.limits.{cpu,memory}` → mem_mb/vcpu. `volumes` avec `persistentVolumeClaim` → `pvcs[]` (⚠️ migration d'état).

**B. La console a un kubeconfig** (accès cluster direct) :
```
POST /api/k8s/plan { context, namespace, kind:"deployment", name }
```
→ le backend exécute `kubectl --context … get … -o json` et parse pareil. Nécessite `kubectl` + kubeconfig côté console (secret broker-side).

> **Recommandé pour démarrer : mode A** (coller le JSON). Pas de couplage au cluster, fonctionne depuis n'importe quel contexte/outil, et c'est ce qui permet de le faire « dans une autre conversation » sans donner d'accès cluster.

### 3.3 Migration de l'état (stateful uniquement)
- **PVC → disque VM** : `rsync` du contenu du PVC (monté temporairement) vers le rootfs du VM, OU
- **PVC → S3** + l'app lit S3 (pattern o3c), OU
- **Base de données** : dump/restore (pg_dump → le VM), puis bascule.
- Stateless (pas de PVC) : rien à faire — le plus simple, à migrer en premier.

### 3.4 Orchestration end-to-end (console)
Nouvel onglet « Migrer un pod K8s » (Scheduler ou Migration) :
1. coller le manifest → `POST /api/k8s/plan` → prévisualiser {image, env, port, mem, pvcs, warnings}.
2. éditer env/ressources si besoin, choisir scale-to-zero.
3. « Migrer » → `images/pull` → `register_project` → `deploy_project` → afficher l'URL.
4. (optionnel) cutover Ingress/DNS + `kubectl scale deploy X --replicas=0`.

Exposer aussi en **outils MCP** (`k8s_plan`, `image_pull`, …) pour pilotage par agent.

---

## 4. Pièges K8s-spécifiques

| Piège | Note |
|-------|------|
| **Secrets** (`secretKeyRef`) | non exposés par `kubectl get` (base64 dans le Secret). Fournir les valeurs, OU les injecter broker-side (`/etc/o3c-secrets.env`). |
| **Multi-conteneurs / sidecars** | un pod à N conteneurs → soit N process dans une image all-in-one (supervisord, cf o3c-lago), soit N microVMs. Démarrer avec les pods mono-conteneur. |
| **initContainers** | rejouer la logique d'init au boot du VM (entrypoint), ou pré-cuire dans l'image. |
| **Probes** (readiness/liveness) | mapper le readiness HTTP → le check de port du fc-gateway. |
| **Service mesh / DNS interne** | les appels `svc.namespace.svc.cluster.local` ne résolvent plus hors cluster → re-router vers les FQDN o3c. |
| **Ressources** | `limits.memory` → `mem_mb` ; pas de limit → défaut 512. CPU `limits.cpu` → `vcpu` (arrondi sup). |
| **Image registry privé** | skopeo login avec le token (ghcr/forgejo/ecr…). Le pull générique le gère. |
| **Stateful (PVC)** | ne pas migrer naïvement — voir §3.3. Souvent candidat au **snapshot scale-to-zero** une fois migré. |

---

## 5. MVP conseillé (pour la session dédiée)

1. Généraliser `/api/flyio/pull` → `/api/images/pull` (multi-registre).
2. `POST /api/k8s/plan` **mode A** (parse le JSON collé) → renvoie le plan.
3. Onglet console « Migrer un pod K8s » (coller JSON → preview → Migrer).
4. Valider sur un **pod stateless mono-conteneur** (ex. un front, une API sans PVC).
5. Puis traiter le stateful (PVC → rsync/S3) au cas par cas.

> Tout le reste (register/deploy/route/scale-to-zero/snapshot) est **déjà en place** et testé.
> Réfs : `docs/CONOPS.md`, `docs/DEVELOPMENT.md`, migration Fly (`mehdibaehr`) comme modèle.
