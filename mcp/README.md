# o3c-console-mcp

Zero-dependency **MCP server** wrapping the o3c control-plane REST API
(`console.fly.ori3com.cloud`). Lets an agent drive the platform — scheduler,
microVM projects, Fly migration, Cloudflare KV routing — in natural language.

Pure Node (v18+, uses global `fetch`), no `npm install`. Speaks the MCP stdio
JSON-RPC protocol directly (newline-delimited JSON over stdin/stdout).

## Tools (14)

| Tool | Console endpoint |
|------|------------------|
| `scheduler_get` | GET /api/scheduler |
| `scheduler_score` | POST /api/scheduler/score |
| `scheduler_add_app` | POST /api/scheduler/apps |
| `list_vms` | GET /api/vms |
| `host_status` | GET /api/host |
| `list_projects` | GET /api/projects |
| `register_project` | POST /api/projects |
| `deploy_project` | POST /api/projects/:name/deploy |
| `sleep_project` | POST /api/projects/:name/sleep |
| `delete_project` | DELETE /api/projects/:name |
| `flyio_list_apps` | POST /api/flyio/list |
| `pull_fly_image` | POST /api/flyio/pull |
| `list_images` | GET /api/images |
| `sync_cf_kv` | POST /api/cf/kv/sync |

## Config (env)

| Var | Default |
|-----|---------|
| `O3C_CONSOLE_URL` | `https://console.fly.ori3com.cloud` |
| `CF_TOKEN` | — (Workers/KV token, for `sync_cf_kv`) |
| `CF_ACCOUNT` | `8667562adcfc18e1a0bdc6cf3c41b63f` |
| `CF_KV_NS` | `e02cbd993aa14257bd52597ee7d6c554` |
| `FLY_TOKEN` | — (for `pull_fly_image` / `flyio_list_apps`) |

## Use from Claude Code

Registered in the workspace `.mcp.json` as server `o3c-console`. Restart Claude Code
(or reconnect MCP) to load it. ⚠️ `.mcp.json` holds live tokens — keep it out of git.

## Manual smoke test

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{}}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | node console-mcp.mjs
```

## Migration flow (e.g. mehdibaehr Fly → ouiheberg)

`flyio_list_apps` → `pull_fly_image` → `register_project` (with env) → `deploy_project`
→ (add Caddy block + flip DNS, or `scheduler_add_app` + `sync_cf_kv` to route via o3c-router).

> ⚠️ `pull_fly_image` requires the host `microvm-api v0.3` with a docker-less (skopeo)
> `/v1/images/pull`; the host currently runs `fcpd-0.2`, so that step is not yet live.
