#!/usr/bin/env node
/**
 * o3c-console-mcp — zero-dependency MCP server wrapping the o3c control-plane REST API
 * (console.fly.ori3com.cloud). Speaks the MCP stdio JSON-RPC protocol directly over
 * stdin/stdout (newline-delimited JSON), so it runs on plain `node` with no npm install.
 *
 * Config (env):
 *   O3C_CONSOLE_URL  base URL of the console  (default https://console.fly.ori3com.cloud)
 *   CF_TOKEN         Cloudflare Workers/KV token (fallback for sync_cf_kv)
 *   CF_ACCOUNT       Cloudflare account id        (default 8667562adcfc18e1a0bdc6cf3c41b63f)
 *   CF_KV_NS         routing KV namespace id      (default e02cbd993aa14257bd52597ee7d6c554)
 *   FLY_TOKEN        Fly.io token (fallback for pull_fly_image / flyio_list_apps)
 *
 * Run:  node console-mcp.mjs       (stdio)
 */
import { createInterface } from "node:readline";

const BASE   = process.env.O3C_CONSOLE_URL || "https://console.fly.ori3com.cloud";
const CF_TOKEN   = process.env.CF_TOKEN   || "";
const CF_ACCOUNT = process.env.CF_ACCOUNT || "8667562adcfc18e1a0bdc6cf3c41b63f";
const CF_KV_NS   = process.env.CF_KV_NS   || "e02cbd993aa14257bd52597ee7d6c554";
const FLY_TOKEN  = process.env.FLY_TOKEN  || "";
const SVC_TOKEN  = process.env.O3C_SERVICE_TOKEN || "";  // machine auth for the Clerk-guarded console

// ── REST helper ───────────────────────────────────────────────────────────────
async function api(method, path, body) {
  const headers = {};
  if (body) headers["Content-Type"] = "application/json";
  if (SVC_TOKEN) headers["X-O3C-Service-Token"] = SVC_TOKEN;
  const res = await fetch(`${BASE}${path}`, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  let data; try { data = JSON.parse(text); } catch { data = text; }
  if (!res.ok) throw new Error(`HTTP ${res.status} ${path}: ${typeof data === "string" ? data : JSON.stringify(data)}`);
  return data;
}

// ── Tool registry ───────────────────────────────────────────────────────────────
const S = (props, required = []) => ({ type: "object", properties: props, required });
const tools = [
  {
    name: "scheduler_get",
    description: "Read the full scheduler state: registered apps + provider registry (costs, wake times, SLAs).",
    inputSchema: S({}),
    run: () => api("GET", "/api/scheduler"),
  },
  {
    name: "scheduler_score",
    description: "Compute the multi-cloud scoring per app (0.4*wake + 0.4*cost + 0.2*(1-sla)) and return the recommended provider for each.",
    inputSchema: S({}),
    run: () => api("POST", "/api/scheduler/score", {}),
  },
  {
    name: "scheduler_add_app",
    description: "Register/update an app in the routing registry.",
    inputSchema: S({
      fqdn: { type: "string", description: "e.g. mehdibaehr-attraction.ori3com.cloud" },
      providers: { type: "array", items: { type: "string" }, description: "allowed provider ids, e.g. [\"ouiheberg\",\"flyio\"]" },
      current_provider: { type: "string" },
      target_url: { type: "string", description: "public origin URL the worker proxies to" },
      slo_wake_ms: { type: "number", default: 2000 },
      budget_month_eur: { type: "number", default: 5 },
    }, ["fqdn", "providers"]),
    run: (a) => api("POST", "/api/scheduler/apps", a),
  },
  {
    name: "list_vms",
    description: "List Firecracker microVMs currently known to the ouiheberg host.",
    inputSchema: S({}),
    run: () => api("GET", "/api/vms"),
  },
  {
    name: "host_status",
    description: "Get ouiheberg host status (resources, running VMs).",
    inputSchema: S({}),
    run: () => api("GET", "/api/host"),
  },
  {
    name: "list_projects",
    description: "List registered microVM projects (name, hostname, vm_ip, port, status).",
    inputSchema: S({}),
    run: () => api("GET", "/api/projects"),
  },
  {
    name: "register_project",
    description: "Register a project (creates the routing entry). Does not spawn the VM yet.",
    inputSchema: S({
      name: { type: "string", description: "lowercase alphanum-dash" },
      port: { type: "number", default: 8080 },
      env: { type: "object", description: "env vars injected into the VM post-boot", additionalProperties: { type: "string" } },
      github_url: { type: "string" },
      machine_toml: { type: "string" },
    }, ["name"]),
    run: (a) => api("POST", "/api/projects", a),
  },
  {
    name: "deploy_project",
    description: "Spawn the microVM for a registered project and wire Caddy routing.",
    inputSchema: S({ name: { type: "string" } }, ["name"]),
    run: (a) => api("POST", `/api/projects/${encodeURIComponent(a.name)}/deploy`, {}),
  },
  {
    name: "sleep_project",
    description: "Scale a project's microVM to zero (fc-kill) and update Caddy.",
    inputSchema: S({ name: { type: "string" } }, ["name"]),
    run: (a) => api("POST", `/api/projects/${encodeURIComponent(a.name)}/sleep`, {}),
  },
  {
    name: "delete_project",
    description: "Delete a project (kills VM + removes routing).",
    inputSchema: S({ name: { type: "string" } }, ["name"]),
    run: (a) => api("DELETE", `/api/projects/${encodeURIComponent(a.name)}`),
  },
  {
    name: "flyio_list_apps",
    description: "List Fly.io apps + machines for an org (uses provided token or FLY_TOKEN env).",
    inputSchema: S({ token: { type: "string", description: "Fly token; omit to use FLY_TOKEN env" } }),
    run: (a) => api("POST", "/api/flyio/list", { token: a.token || FLY_TOKEN }),
  },
  {
    name: "pull_fly_image",
    description: "Pull a Fly.io image into the Forgejo registry + convert to a microVM rootfs (migration step 1).",
    inputSchema: S({
      image: { type: "string", description: "registry.fly.io/<app>:<tag>" },
      name: { type: "string", description: "local rootfs/project name (optional)" },
      fly_token: { type: "string", description: "Fly token; omit to use FLY_TOKEN env" },
    }, ["image"]),
    run: (a) => api("POST", "/api/flyio/pull", { image: a.image, name: a.name, fly_token: a.fly_token || FLY_TOKEN }),
  },
  {
    name: "list_images",
    description: "List container images available in the Forgejo registry.",
    inputSchema: S({}),
    run: () => api("GET", "/api/images"),
  },
  {
    name: "sync_cf_kv",
    description: "Push the scheduler's routing decisions to the Cloudflare Workers KV table read by the o3c-router Worker (control plane → data plane).",
    inputSchema: S({
      account_id: { type: "string", description: "default from CF_ACCOUNT env" },
      kv_namespace_id: { type: "string", description: "default from CF_KV_NS env" },
      cf_token: { type: "string", description: "default from CF_TOKEN env" },
    }),
    run: (a) => api("POST", "/api/cf/kv/sync", {
      account_id: a.account_id || CF_ACCOUNT,
      kv_namespace_id: a.kv_namespace_id || CF_KV_NS,
      cf_token: a.cf_token || CF_TOKEN,
    }),
  },
];
const toolMap = Object.fromEntries(tools.map((t) => [t.name, t]));

// ── JSON-RPC plumbing ─────────────────────────────────────────────────────────
function send(msg) { process.stdout.write(JSON.stringify(msg) + "\n"); }
function reply(id, result) { send({ jsonrpc: "2.0", id, result }); }
function fail(id, code, message) { send({ jsonrpc: "2.0", id, error: { code, message } }); }

async function handle(msg) {
  const { id, method, params } = msg;
  if (method === "initialize") {
    reply(id, {
      protocolVersion: params?.protocolVersion || "2025-06-18",
      capabilities: { tools: {} },
      serverInfo: { name: "o3c-console-mcp", version: "0.1.0" },
    });
  } else if (method === "notifications/initialized") {
    // no response
  } else if (method === "ping") {
    reply(id, {});
  } else if (method === "tools/list") {
    reply(id, { tools: tools.map(({ name, description, inputSchema }) => ({ name, description, inputSchema })) });
  } else if (method === "tools/call") {
    const t = toolMap[params?.name];
    if (!t) return fail(id, -32602, `unknown tool: ${params?.name}`);
    try {
      const out = await t.run(params.arguments || {});
      reply(id, { content: [{ type: "text", text: typeof out === "string" ? out : JSON.stringify(out, null, 2) }] });
    } catch (e) {
      reply(id, { content: [{ type: "text", text: `Error: ${e.message}` }], isError: true });
    }
  } else if (id !== undefined) {
    fail(id, -32601, `method not found: ${method}`);
  }
}

const rl = createInterface({ input: process.stdin });
rl.on("line", (line) => {
  line = line.trim();
  if (!line) return;
  let msg; try { msg = JSON.parse(line); } catch { return; }
  handle(msg).catch((e) => { if (msg?.id !== undefined) fail(msg.id, -32603, e.message); });
});
process.stderr.write(`o3c-console-mcp ready → ${BASE}\n`);
