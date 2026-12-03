# o3c-dash

**o3c control plane** — méta-PaaS / broker multi-cloud souverain : console de pilotage,
data plane edge (Cloudflare Worker), exécution microVM Firecracker sur ouiheberg,
scale-to-zero, migration depuis Fly/Koyeb, facturation Lago, pilotage par agent (MCP).

Live : **https://console.fly.ori3com.cloud**

## Documentation

- **[docs/CONOPS.md](docs/CONOPS.md)** — Concept of Operations : vision, composants, flux, topologie, sécurité, roadmap.
- **[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)** — guide de dev : procédures de déploiement, recettes d'extension, gotchas.
- **[docs/MIGRATE-K8S.md](docs/MIGRATE-K8S.md)** — proposition : migrer un pod/déploiement K8s → microVM.
- **[mcp/README.md](mcp/README.md)** — serveur MCP (pilotage par agent / OpenClaw).

## Composants

| Dossier | Quoi |
|---------|------|
| `api/` | Console FastAPI (control plane) |
| `static/` | SPA Alpine.js |
| `bin/` | fcpd (microvm-api), fc-gateway (scale-to-zero), fc-spawn/kill, oci-to-rootfs, fc-build |
| `worker/` | Cloudflare Worker `o3c-router` (data plane edge) + KV |
| `mcp/` | Serveur MCP (stdio) wrappant l'API console |

## Capacités (2026-12-03)

- Console multi-cloud : scheduler (scoring providers), FinOps, migration, MicroVMs (scale-to-zero), MCP/Swagger.
- microVM Firecracker sur ouiheberg avec **scale-to-zero wake-on-request** (~4s, comme Fly).
- Routage edge Cloudflare Worker (KV) armé + ingress Caddy (TLS wildcard DNS-01).
- Migration Fly→ouiheberg validée (pull skopeo → rootfs → spawn → Caddy → cutover DNS).
- Pilotable par agent (Claude Code / OpenClaw) via MCP + API REST, secrets côté broker.

Voir le CONOPS pour les détails et la roadmap de durcissement.
