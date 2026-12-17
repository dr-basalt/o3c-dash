#!/usr/bin/env python3
"""
o3c Control Plane API v2 — microVM + scheduler + FinOps + CF KV sync.

Env vars:
  HOST_API_URL         http://127.0.0.1:7700
  FORGE_URL            https://forge.fly.ori3com.cloud
  FORGE_USER           dr-basalt
  FORGE_TOKEN          <Forgejo API token>
  BUILD_WEBHOOK_URL    https://build.fly.ori3com.cloud
  CF_ACCOUNT_ID        <Cloudflare account id>
  CF_KV_NAMESPACE_ID   <KV namespace id>
  CF_TOKEN             <Cloudflare API token>
  PORT                 8080
"""
import os, json, httpx
import s3store
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from typing import Optional, Dict, Any, List
from pathlib import Path

HOST_API    = os.getenv("HOST_API_URL", "http://127.0.0.1:7700")
FORGE       = os.getenv("FORGE_URL",    "https://forge.fly.ori3com.cloud")
FORGE_USER  = os.getenv("FORGE_USER",  "dr-basalt")
FORGE_TOKEN = os.getenv("FORGE_TOKEN", "")
BUILD_HOOK  = os.getenv("BUILD_WEBHOOK_URL", "https://build.fly.ori3com.cloud")
CF_ACCOUNT  = os.getenv("CF_ACCOUNT_ID", "") or os.getenv("CF_ACCOUNT", "")
CF_KV_NS    = os.getenv("CF_KV_NAMESPACE_ID", "") or os.getenv("CF_KV_NS", "")
CF_TOKEN    = os.getenv("CF_TOKEN", "")
# Broker-held secrets: agents (OpenClaw) call param-less; the console injects these.
FLY_TOKEN   = os.getenv("FLY_TOKEN", "")

def _s3_env():
    """Shared Hetzner S3 creds injected into migrated app VMs (console = trusted broker)."""
    e = {}
    for k_src, k_dst in [("S3_ENDPOINT", "S3_ENDPOINT"), ("S3_ACCESS_KEY", "S3_ACCESS_KEY"),
                         ("S3_SECRET_KEY", "S3_SECRET_KEY"), ("S3_REGION", "S3_REGION")]:
        v = os.getenv(k_src, "")
        if v:
            e[k_dst] = v
    return e

DATA_DIR = Path(__file__).parent / "data"
DATA_DIR.mkdir(exist_ok=True)
SCHED_FILE = DATA_DIR / "scheduler.json"

DEFAULT_PROVIDERS = [
    {"id": "ouiheberg", "name": "ouiheberg microVM", "type": "microvm",
     "region": "FSN1-DE", "cost_eur_s": 0.000002, "wake_ms": 280,
     "availability": 0.999, "priority": 1, "active": True, "note": "cloud privé",
     "host_api_url": os.getenv("HOST_API_URL", "http://127.0.0.1:7700"),
     "billing_granularity": "mensuelle", "min_commitment": "au mois", "provisioner": "firecracker", "k8s_join": False},
    {"id": "pvm-hetzner", "name": "Hetzner cx (PVM)", "type": "microvps",
     "region": "FSN1-DE", "cost_eur_s": 0.0000033, "wake_ms": 2500,
     "availability": 0.999, "priority": 2, "active": True, "note": "CH microVM via PVM",
     "host_api_url": "http://5.222.22.12:7700",
     "billing_granularity": "horaire", "min_commitment": "à l'heure", "provisioner": "ch-spawn", "k8s_join": True},
    {"id": "hetzner-cx", "name": "Hetzner Cloud (cx)", "type": "vps",
     "region": "FSN1/NBG/HEL", "cost_eur_s": 0.0000040, "wake_ms": 0,
     "availability": 0.999, "priority": 3, "active": False, "note": "serveur cloud",
     "billing_granularity": "horaire", "min_commitment": "à l'heure", "provisioner": "terraform", "k8s_join": True},
    {"id": "exoscale", "name": "Exoscale", "type": "vps",
     "region": "CH/DE", "cost_eur_s": 0.0000050, "wake_ms": 0,
     "availability": 0.999, "priority": 4, "active": False, "note": "",
     "billing_granularity": "seconde", "min_commitment": "à la seconde", "provisioner": "terraform", "k8s_join": True},
    {"id": "scaleway", "name": "Scaleway", "type": "vps",
     "region": "PAR/AMS", "cost_eur_s": 0.0000045, "wake_ms": 0,
     "availability": 0.999, "priority": 5, "active": False, "note": "",
     "billing_granularity": "minute/heure", "min_commitment": "selon offre", "provisioner": "terraform", "k8s_join": True},
    {"id": "ovh", "name": "OVHcloud", "type": "vps",
     "region": "GRA/SBG", "cost_eur_s": 0.0000042, "wake_ms": 0,
     "availability": 0.999, "priority": 6, "active": False, "note": "",
     "billing_granularity": "horaire/mensuelle", "min_commitment": "à l'heure", "provisioner": "terraform", "k8s_join": True},
    {"id": "flyio", "name": "Fly.io", "type": "microvm",
     "region": "cdg (Paris)", "cost_eur_s": 0.0000185, "wake_ms": 1500,
     "availability": 0.999, "priority": 7, "active": False, "note": "",
     "billing_granularity": "seconde", "min_commitment": "à la seconde", "provisioner": "flyctl", "k8s_join": False},
    {"id": "k8s-hetzner", "name": "K8s Hetzner (origin)", "type": "k8s-pod",
     "region": "FSN1-DE", "cost_eur_s": 0.0000045, "wake_ms": 8000,
     "availability": 0.9995, "priority": 8, "active": False, "note": "cluster existant · join Cilium",
     "billing_granularity": "mensuelle", "min_commitment": "au mois", "provisioner": "cilium-join", "k8s_join": True},
    {"id": "wasm-cf", "name": "CF Workers", "type": "wasm",
     "region": "edge", "cost_eur_s": 0.0000005, "wake_ms": 50,
     "availability": 0.9999, "priority": 9, "active": False, "note": "burst seulement",
     "billing_granularity": "requête", "min_commitment": "aucun", "provisioner": "wrangler", "k8s_join": False},
]

app = FastAPI(title="o3c Control Plane", version="2.0.0")

# ─── Clerk auth guard (reuses the org Clerk instance — same as chat/platform) ──
from auth import verify_request, is_public, AUTH_ENABLED, CLERK_ISSUER, CLERK_PUBLISHABLE_KEY

@app.middleware("http")
async def _clerk_guard(request: Request, call_next):
    """Protect /api/* with Clerk session JWT (or service token). The SPA shell and
    /api/public-config stay public so the browser can boot Clerk and sign in."""
    path = request.url.path
    if AUTH_ENABLED and path.startswith("/api/") and not is_public(path):
        try:
            request.state.user = verify_request(request)
        except HTTPException as e:
            return JSONResponse({"error": e.detail}, status_code=e.status_code)
    return await call_next(request)

@app.get("/api/public-config")
async def public_config():
    """Public bootstrap config for the SPA (publishable key is public by design)."""
    return {"clerk_publishable_key": CLERK_PUBLISHABLE_KEY,
            "clerk_issuer": CLERK_ISSUER, "auth_enabled": AUTH_ENABLED}

# ─── helpers ────────────────────────────────────────────────────────────────

def forge_headers():
    return {"Authorization": f"token {FORGE_TOKEN}"} if FORGE_TOKEN else {}

async def _get(url: str, **kw):
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(url, **kw)
        r.raise_for_status()
        return r.json()

async def _post(url: str, **kw):
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(url, **kw)
        r.raise_for_status()
        return r.json()

def _load_sched() -> dict:
    # Durability: local file first; else restore from S3 (survives microVM respawn).
    if SCHED_FILE.exists():
        return json.loads(SCHED_FILE.read_text())
    try:
        blob = s3store.get_bytes()
        if blob:
            data = json.loads(blob)
            SCHED_FILE.write_text(json.dumps(data, indent=2))
            return data
    except Exception:
        pass
    return {"apps": [], "providers": DEFAULT_PROVIDERS}

def _save_sched(data: dict):
    body = json.dumps(data, indent=2)
    SCHED_FILE.write_text(body)
    s3store.put_bytes(body.encode())   # best-effort durable backup (no-op if S3 unset)

def _providers() -> list:
    return _load_sched().get("providers", DEFAULT_PROVIDERS)

def _host_for(provider: Optional[str] = None) -> str:
    """Resolve the microVM host-agent (fcpd) URL for a provider id.

    Multi-host / k8s-independent: a provider may carry its own `host_api_url`
    (e.g. a PVM cx host). Falls back to the env HOST_API (legacy single-host)
    when the param is absent or the provider has no host_api_url set."""
    if provider:
        p = next((pp for pp in _providers() if pp.get("id") == provider), None)
        if p and p.get("host_api_url"):
            return str(p["host_api_url"]).rstrip("/")
    return HOST_API

# ─── VMs ────────────────────────────────────────────────────────────────────

@app.get("/api/vms")
async def list_vms(provider: Optional[str] = None):
    try:
        return await _get(f"{_host_for(provider)}/vms")
    except Exception as e:
        raise HTTPException(502, f"microVM API unreachable: {e}")

class SpawnRequest(BaseModel):
    name: str
    mem: int = 256
    cpu: int = 1
    disk: int = 2
    base: Optional[str] = None
    env: Optional[Dict[str, str]] = None

@app.post("/api/vms")
async def spawn_vm(req: SpawnRequest, provider: Optional[str] = None):
    payload = {"name": req.name, "mem": req.mem, "cpu": req.cpu, "disk": req.disk}
    if req.base:
        payload["base"] = req.base
    if req.env:
        payload["env"] = req.env
    try:
        return await _post(f"{_host_for(provider)}/vms", json=payload)
    except Exception as e:
        raise HTTPException(502, str(e))

@app.delete("/api/vms/{vm_id}")
async def kill_vm(vm_id: str, provider: Optional[str] = None):
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.delete(f"{_host_for(provider)}/vms/{vm_id}")
            r.raise_for_status()
            return r.json()
    except Exception as e:
        raise HTTPException(502, str(e))

@app.get("/api/host")
async def host_status(provider: Optional[str] = None):
    try:
        return await _get(f"{_host_for(provider)}/v1/healthz")
    except Exception as e:
        raise HTTPException(502, str(e))

@app.get("/api/hosts")
async def list_hosts():
    """MicroVM backend hosts (providers carrying a host_api_url) + live health.
    This is what makes the console multi-host / k8s-independent: each PVM host is
    a drivable backend, addressed by provider id (see ?provider= on /api/vms…)."""
    out = []
    for p in _providers():
        url = p.get("host_api_url") or (HOST_API if p.get("id") == "ouiheberg" else "")
        if not url:
            continue
        entry = {"provider": p["id"], "name": p.get("name"), "type": p.get("type"),
                 "region": p.get("region"), "host_api_url": url.rstrip("/"), "ok": False}
        try:
            entry["health"] = await _get(f"{url.rstrip('/')}/v1/healthz")
            entry["ok"] = True
        except Exception as e:
            entry["error"] = str(e)[:200]
        out.append(entry)
    return {"hosts": out}

# ─── Projects (register + deploy, creates Caddy route automatically) ─────────

class RegisterProjectReq(BaseModel):
    name: str
    port: int = 8080
    github_url: Optional[str] = None
    branch: str = "main"
    machine_toml: Optional[str] = None
    base_rootfs: Optional[str] = None
    env: Optional[Dict[str, str]] = None

@app.get("/api/projects")
async def list_projects(provider: Optional[str] = None):
    try:
        return await _get(f"{_host_for(provider)}/v1/projects")
    except Exception as e:
        raise HTTPException(502, str(e))

@app.post("/api/projects")
async def register_project(req: RegisterProjectReq, provider: Optional[str] = None):
    payload = {
        "name": req.name, "port": req.port,
        "github_url": req.github_url or "",
        "branch": req.branch,
        "machine_toml": req.machine_toml or "",
    }
    # Merge broker-held S3 creds (endpoint/keys/region); body env wins (e.g. S3_BUCKET).
    env = dict(_s3_env())
    if req.env:
        env.update(req.env)
    if env:
        payload["env"] = env
    try:
        return await _post(f"{_host_for(provider)}/v1/projects", json=payload)
    except Exception as e:
        raise HTTPException(502, str(e))

@app.post("/api/projects/{name}/deploy")
async def deploy_project(name: str, provider: Optional[str] = None):
    try:
        async with httpx.AsyncClient(timeout=150) as c:
            r = await c.post(f"{_host_for(provider)}/v1/projects/{name}/deploy", json={})
            r.raise_for_status()
            return r.json()
    except Exception as e:
        raise HTTPException(502, str(e))

@app.post("/api/projects/{name}/sleep")
async def sleep_project(name: str, provider: Optional[str] = None):
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{_host_for(provider)}/v1/projects/{name}/sleep", json={})
            r.raise_for_status()
            return r.json()
    except Exception as e:
        raise HTTPException(502, str(e))

class Scale2ZeroReq(BaseModel):
    enabled: bool = True
    idle_timeout_s: Optional[int] = None

@app.post("/api/projects/{name}/scale2zero")
async def scale2zero_project(name: str, req: Scale2ZeroReq, provider: Optional[str] = None):
    payload = {"enabled": req.enabled}
    if req.idle_timeout_s is not None:
        payload["idle_timeout_s"] = req.idle_timeout_s
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{_host_for(provider)}/v1/projects/{name}/scale2zero", json=payload)
            r.raise_for_status()
            return r.json()
    except Exception as e:
        raise HTTPException(502, str(e))

@app.post("/api/projects/{name}/wake")
async def wake_project(name: str, provider: Optional[str] = None):
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(f"{_host_for(provider)}/v1/projects/{name}/wake", json={})
            r.raise_for_status()
            return r.json()
    except Exception as e:
        raise HTTPException(502, str(e))

@app.delete("/api/projects/{name}")
async def delete_project(name: str, provider: Optional[str] = None):
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.delete(f"{_host_for(provider)}/v1/projects/{name}")
            r.raise_for_status()
            return r.json()
    except Exception as e:
        raise HTTPException(502, str(e))

# ─── Images (Forgejo OCI registry) ──────────────────────────────────────────

@app.get("/api/images")
async def list_images():
    try:
        packages = await _get(
            f"{FORGE}/api/v1/packages/{FORGE_USER}?type=container&limit=50",
            headers=forge_headers(),
        )
        images = []
        seen = set()
        for pkg in (packages if isinstance(packages, list) else []):
            name = pkg.get("name", "")
            ver  = pkg.get("version", "")
            if name not in seen:
                seen.add(name)
                images.append({"name": name, "tags": [ver]})
            else:
                for img in images:
                    if img["name"] == name and ver not in img["tags"]:
                        img["tags"].append(ver)
        return {"images": images}
    except Exception as e:
        raise HTTPException(502, str(e))

# ─── Fly.io image pull → Forgejo + rootfs ────────────────────────────────────

class PullImageReq(BaseModel):
    fly_token: Optional[str] = ""
    image: str
    name: Optional[str] = None

@app.post("/api/flyio/pull")
async def pull_fly_image(req: PullImageReq, provider: Optional[str] = None):
    name = req.name or req.image.split("/")[-1].split(":")[0]
    forge_host = FORGE.replace("https://", "").replace("http://", "")
    payload = {
        "fly_token": req.fly_token or FLY_TOKEN,
        "image": req.image,
        "name": name,
        "forge_url": forge_host,
        "forge_user": FORGE_USER,
        "forge_token": FORGE_TOKEN,
    }
    try:
        async with httpx.AsyncClient(timeout=600) as c:
            r = await c.post(f"{_host_for(provider)}/v1/images/pull", json=payload)
            r.raise_for_status()
            return r.json()
    except Exception as e:
        raise HTTPException(502, str(e))

# ─── Deploy ──────────────────────────────────────────────────────────────────

class DeployRequest(BaseModel):
    project: str
    branch: str = "main"
    repo: Optional[str] = None

@app.post("/api/deploy")
async def trigger_deploy(req: DeployRequest):
    try:
        return await _post(
            f"{BUILD_HOOK}/v1/projects/{req.project}/deployments",
            json={"branch": req.branch, "repo": req.repo or req.project},
        )
    except Exception as e:
        raise HTTPException(502, str(e))

# ─── Volumes (ZeroFS) ────────────────────────────────────────────────────────

@app.get("/api/volumes")
async def list_volumes():
    return {"volumes": []}

# ─── GitHub proxy ────────────────────────────────────────────────────────────

@app.get("/api/github/user")
async def github_user(token: str = ""):
    t = token or os.getenv("GITHUB_TOKEN", "")
    if not t:
        raise HTTPException(400, "token required")
    try:
        return await _get("https://api.github.com/user",
            headers={"Authorization": f"token {t}", "Accept": "application/vnd.github.v3+json"})
    except Exception as e:
        raise HTTPException(502, str(e))

@app.get("/api/github/repos")
async def github_repos(token: str = "", page: int = 1):
    t = token or os.getenv("GITHUB_TOKEN", "")
    if not t:
        raise HTTPException(400, "token required")
    try:
        return await _get(
            f"https://api.github.com/user/repos?per_page=100&sort=updated&page={page}&affiliation=owner",
            headers={"Authorization": f"token {t}", "Accept": "application/vnd.github.v3+json"})
    except Exception as e:
        raise HTTPException(502, str(e))

# ─── Fly.io proxy ────────────────────────────────────────────────────────────

class FlyListReq(BaseModel):
    token: Optional[str] = ""

@app.post("/api/flyio/list")
async def flyio_list(req: FlyListReq):
    tok = req.token or FLY_TOKEN
    if not tok:
        raise HTTPException(422, "Fly token required (pass token or set FLY_TOKEN on the console)")
    hdrs = {"Authorization": f"Bearer {tok}"}
    try:
        apps_resp = await _get("https://api.machines.dev/v1/apps?org_slug=personal", headers=hdrs)
        apps_list = apps_resp.get("apps") or []
        out = []
        for a in apps_list:
            name = a.get("name", "")
            try:
                machines = await _get(f"https://api.machines.dev/v1/apps/{name}/machines", headers=hdrs)
                mlist = machines if isinstance(machines, list) else []
            except Exception:
                mlist = []
            out.append({"name": name, "status": a.get("status", ""), "machines": mlist})
        return {"apps": out}
    except Exception as e:
        raise HTTPException(502, str(e))

# ─── Fly.io → microVM migration (choose the target provider) ──────────────────

class MigrateFlyReq(BaseModel):
    app: str                           # Fly app name
    provider: str                      # target microvm provider id (e.g. pvm-hetzner)
    image: Optional[str] = None        # default: resolved from the Fly machine config
    port: int = 8080
    mem_mb: int = 512
    vcpu: int = 1
    env: Optional[Dict[str, str]] = None   # Fly SECRETS to re-provide (write-only on Fly → not auto-migratable)

@app.post("/api/migrate/flyio")
async def migrate_flyio(req: MigrateFlyReq):
    """Migrate a Fly.io app to a microVM on the CHOSEN provider: pull image → rootfs →
    register project → deploy. Stops BEFORE DNS cutover / `fly scale 0` — those are
    deliberate gated steps you run once the microVM is verified."""
    host = _host_for(req.provider)
    image = req.image
    forge_host = FORGE.replace("https://", "").replace("http://", "")
    steps = {}
    last = "resolve-image"
    try:
        async with httpx.AsyncClient(timeout=900) as c:
            # 0. read the Fly machine config: resolve the deployed image tag (Fly tags
            #    images deployment-<id>, not :latest) + carry the non-secret env.
            cfg_env = {}
            m = await c.get(f"https://api.machines.dev/v1/apps/{req.app}/machines",
                            headers={"Authorization": f"Bearer {FLY_TOKEN}"})
            ml = m.json() if m.status_code == 200 else []
            if isinstance(ml, list) and ml:
                cfg = ml[0].get("config") or {}
                if not image:
                    image = cfg.get("image") or ""
                cfg_env = cfg.get("env") or {}
            steps["image"] = image
            if not image:
                raise HTTPException(422, f"could not resolve image for '{req.app}'; pass 'image' (registry.fly.io/{req.app}:deployment-…)")
            # env = Fly non-secret config env + caller-provided secrets (Fly secrets are write-only).
            env = dict(cfg_env); env.update(req.env or {})
            # 1. pull the Fly image → rootfs on the target host (skopeo login w/ Fly token)
            last = "pull"
            r = await c.post(f"{host}/v1/images/pull", json={
                "fly_token": FLY_TOKEN, "image": image, "name": req.app,
                "forge_url": forge_host, "forge_user": FORGE_USER, "forge_token": FORGE_TOKEN})
            r.raise_for_status(); steps["pull"] = r.json()
            # 2. register the project (machine sizing); deploy auto-resolves the pulled rootfs by name
            last = "register"
            mt = f"[resources]\nvcpu={req.vcpu}\nmemory_mb={req.mem_mb}\n[run]\nport={req.port}\n"
            r = await c.post(f"{host}/v1/projects",
                             json={"name": req.app, "port": req.port, "machine_toml": mt, "env": env})
            r.raise_for_status(); steps["register"] = r.json()
            # 3. deploy → spawn the microVM booting the migrated image
            last = "deploy"
            r = await c.post(f"{host}/v1/projects/{req.app}/deploy", json={})
            r.raise_for_status(); steps["deploy"] = r.json()
    except Exception as e:
        raise HTTPException(502, f"migrate '{req.app}' failed at {last}: {e}")
    vm = (steps.get("deploy") or {}).get("vm") or {}
    return {"migrated": req.app, "provider": req.provider,
            "vm_ip": vm.get("guest_ip"), "boot_ms": vm.get("boot_ms"),
            "verify": f"curl http://{vm.get('guest_ip')}:{req.port} (depuis l'hôte/tunnel)",
            "next_gated_steps": ["DNS cutover (Cloudflare A → provider IP)", "fly apps suspend / scale 0"],
            "steps": steps}

# ─── Koyeb proxy ─────────────────────────────────────────────────────────────

class KoyebListReq(BaseModel):
    token: str

@app.post("/api/koyeb/list")
async def koyeb_list(req: KoyebListReq):
    hdrs = {"Authorization": f"Bearer {req.token}"}
    try:
        apps_data = await _get("https://app.koyeb.com/v1/apps", headers=hdrs)
        apps = apps_data.get("apps") or []
        out = []
        for a in apps:
            app_id = a.get("id", "")
            app_name = a.get("name", "")
            try:
                svc_data = await _get(
                    f"https://app.koyeb.com/v1/services?app_id={app_id}", headers=hdrs)
                services = svc_data.get("services") or []
            except Exception:
                services = []
            out.append({
                "id": app_id, "name": app_name,
                "status": a.get("status", ""), "services": services
            })
        return {"apps": out}
    except Exception as e:
        raise HTTPException(502, str(e))

# ─── Custom provider proxy ───────────────────────────────────────────────────

class CustomListReq(BaseModel):
    base_url: str
    auth_header: str = "Authorization"
    auth_value: str
    apps_path: str = "/v1/apps"
    services_path: str = ""

@app.post("/api/custom/list")
async def custom_list(req: CustomListReq):
    hdrs = {req.auth_header: req.auth_value}
    try:
        data = await _get(
            f"{req.base_url.rstrip('/')}{req.apps_path}", headers=hdrs)
        return {"raw": data, "source": req.base_url}
    except Exception as e:
        raise HTTPException(502, str(e))

# ─── Scheduler / App routing registry ────────────────────────────────────────

@app.get("/api/scheduler")
async def get_scheduler():
    return _load_sched()

class AppConfig(BaseModel):
    fqdn: str
    providers: List[str] = ["ouiheberg"]
    slo_wake_ms: int = 2000
    slo_availability: float = 0.99
    budget_month_eur: float = 5.0
    current_provider: str = ""
    target_url: Optional[str] = None

@app.post("/api/scheduler/apps")
async def upsert_sched_app(req: AppConfig):
    data = _load_sched()
    apps = data.get("apps", [])
    idx = next((i for i, a in enumerate(apps) if a["fqdn"] == req.fqdn), -1)
    entry = req.dict()
    if idx >= 0:
        apps[idx] = entry
    else:
        apps.append(entry)
    data["apps"] = apps
    _save_sched(data)
    return entry

@app.delete("/api/scheduler/apps/{fqdn:path}")
async def delete_sched_app(fqdn: str):
    data = _load_sched()
    data["apps"] = [a for a in data.get("apps", []) if a["fqdn"] != fqdn]
    _save_sched(data)
    return {"deleted": fqdn}

class ProviderConfig(BaseModel):
    id: str
    name: str
    type: str = "microvm"
    region: str = ""
    cost_eur_s: float = 0.000002
    wake_ms: int = 500
    availability: float = 0.999
    priority: int = 99
    active: bool = False
    note: str = ""
    host_api_url: str = ""   # microVM host-agent (fcpd) URL for this provider; "" = legacy HOST_API

@app.post("/api/scheduler/providers")
async def upsert_provider(req: ProviderConfig):
    data = _load_sched()
    provs = data.get("providers", DEFAULT_PROVIDERS)
    idx = next((i for i, p in enumerate(provs) if p["id"] == req.id), -1)
    entry = req.dict()
    if idx >= 0:
        provs[idx] = entry
    else:
        provs.append(entry)
    data["providers"] = provs
    _save_sched(data)
    return entry

@app.delete("/api/scheduler/providers/{provider_id}")
async def delete_provider(provider_id: str):
    data = _load_sched()
    data["providers"] = [p for p in data.get("providers", []) if p["id"] != provider_id]
    _save_sched(data)
    return {"deleted": provider_id}

@app.post("/api/scheduler/score")
async def score_all():
    """Compute provider scores for every app and return recommendations."""
    data = _load_sched()
    apps = data.get("apps", [])
    providers = data.get("providers", DEFAULT_PROVIDERS)
    prov_map = {p["id"]: p for p in providers}
    results = []
    for a in apps:
        allowed = [p for p in providers if p["id"] in (a.get("providers") or [])]
        if not allowed:
            allowed = [p for p in providers if p.get("active")]
        scores = []
        for p in allowed:
            w_wake = 0.4 * (p["wake_ms"] / max(a.get("slo_wake_ms", 2000), 1))
            budget_per_s = a.get("budget_month_eur", 5) / (30 * 86400)
            w_cost = 0.4 * (p["cost_eur_s"] / max(budget_per_s, 1e-9))
            w_avail = 0.2 * (1 - p.get("availability", 0.999))
            scores.append({"provider": p["id"], "name": p["name"],
                           "score": round(w_wake + w_cost + w_avail, 4)})
        scores.sort(key=lambda x: x["score"])
        best = scores[0] if scores else None
        results.append({"fqdn": a["fqdn"], "current": a.get("current_provider"),
                        "recommended": best, "scores": scores})
    return {"recommendations": results}

# ─── Cloudflare KV sync ───────────────────────────────────────────────────────

class CfKvSyncReq(BaseModel):
    account_id: Optional[str] = None
    kv_namespace_id: Optional[str] = None
    cf_token: Optional[str] = None

@app.post("/api/cf/kv/sync")
async def sync_cf_kv(req: CfKvSyncReq):
    account  = req.account_id or CF_ACCOUNT
    ns_id    = req.kv_namespace_id or CF_KV_NS
    token    = req.cf_token or CF_TOKEN
    if not account or not ns_id or not token:
        raise HTTPException(400, "account_id, kv_namespace_id, cf_token required")

    data = _load_sched()
    apps = data.get("apps", [])
    prov_map = {p["id"]: p for p in data.get("providers", DEFAULT_PROVIDERS)}

    written = []
    errors = []
    async with httpx.AsyncClient(timeout=15) as c:
        for a in apps:
            prov_id = a.get("current_provider") or ""
            prov = prov_map.get(prov_id, {})
            value = json.dumps({
                "target": a.get("target_url") or "",
                "provider": prov_id,
                "formalism": prov.get("type", "microvm"),
                "wake_ms": prov.get("wake_ms", 0),
                "slo_wake_ms": a.get("slo_wake_ms", 2000),
                "updated_at": __import__("datetime").datetime.utcnow().isoformat() + "Z",
            })
            key = f"hostname:{a['fqdn']}"
            url = f"https://api.cloudflare.com/client/v4/accounts/{account}/storage/kv/namespaces/{ns_id}/values/{key}"
            try:
                r = await c.put(url, content=value,
                                headers={"Authorization": f"Bearer {token}",
                                         "Content-Type": "text/plain"})
                if r.is_success:
                    written.append(key)
                else:
                    errors.append(f"{key}: {r.text[:100]}")
            except Exception as e:
                errors.append(f"{key}: {e}")

    return {"written": len(written), "keys": written, "errors": errors}

# ─── MCP manifest (self-service catalog for agents, e.g. OpenClaw) ────────────

MCP_TOOLS = [
    {"name": "scheduler_get", "method": "GET", "path": "/api/scheduler",
     "description": "Read the full scheduler state: registered apps + provider registry (costs, wake times, SLAs).", "params": {}},
    {"name": "scheduler_score", "method": "POST", "path": "/api/scheduler/score",
     "description": "Compute multi-cloud scoring per app (0.4*wake + 0.4*cost + 0.2*(1-sla)) → recommended provider.", "params": {}},
    {"name": "scheduler_add_app", "method": "POST", "path": "/api/scheduler/apps",
     "description": "Register/update an app in the routing registry.",
     "params": {"fqdn": "string (required)", "providers": "string[] (required)", "current_provider": "string",
                "target_url": "string", "slo_wake_ms": "number", "budget_month_eur": "number"}},
    {"name": "list_vms", "method": "GET", "path": "/api/vms",
     "description": "List Firecracker microVMs known to the ouiheberg host.", "params": {}},
    {"name": "host_status", "method": "GET", "path": "/api/host",
     "description": "ouiheberg host status (resources, running VMs).", "params": {}},
    {"name": "list_projects", "method": "GET", "path": "/api/projects",
     "description": "List registered microVM projects.", "params": {}},
    {"name": "register_project", "method": "POST", "path": "/api/projects",
     "description": "Register a project (routing entry). Does not spawn the VM.",
     "params": {"name": "string (required)", "port": "number", "env": "object<string,string>", "github_url": "string", "machine_toml": "string"}},
    {"name": "deploy_project", "method": "POST", "path": "/api/projects/{name}/deploy",
     "description": "Spawn the microVM for a project and wire Caddy routing.", "params": {"name": "string (path)"}},
    {"name": "sleep_project", "method": "POST", "path": "/api/projects/{name}/sleep",
     "description": "Scale a project's microVM to zero (fc-kill) + update Caddy.", "params": {"name": "string (path)"}},
    {"name": "wake_project", "method": "POST", "path": "/api/projects/{name}/wake",
     "description": "Wake (spawn) a project's microVM now.", "params": {"name": "string (path)"}},
    {"name": "scale2zero_project", "method": "POST", "path": "/api/projects/{name}/scale2zero",
     "description": "Toggle wake-on-request scale-to-zero for a project (routes via fc-gateway).",
     "params": {"name": "string (path)", "enabled": "bool", "idle_timeout_s": "number"}},
    {"name": "delete_project", "method": "DELETE", "path": "/api/projects/{name}",
     "description": "Delete a project (kill VM + remove routing).", "params": {"name": "string (path)"}},
    {"name": "flyio_list_apps", "method": "POST", "path": "/api/flyio/list",
     "description": "List Fly.io apps + machines for an org.", "params": {"token": "string (Fly token)"}},
    {"name": "pull_fly_image", "method": "POST", "path": "/api/flyio/pull",
     "description": "Pull a Fly.io image into Forgejo + convert to a microVM rootfs (migration step 1).",
     "params": {"image": "string (required, registry.fly.io/<app>:<tag>)", "name": "string", "fly_token": "string"}},
    {"name": "list_images", "method": "GET", "path": "/api/images",
     "description": "List container images in the Forgejo registry.", "params": {}},
    {"name": "sync_cf_kv", "method": "POST", "path": "/api/cf/kv/sync",
     "description": "Push scheduler routing decisions to Cloudflare Workers KV read by the o3c-router Worker (control plane → data plane).",
     "params": {"account_id": "string", "kv_namespace_id": "string", "cf_token": "string"}},
]

@app.get("/api/mcp/manifest")
async def mcp_manifest():
    return {
        "server": "o3c-console-mcp",
        "version": "0.1.0",
        "transport": "stdio (newline-delimited JSON-RPC)",
        "base_url": os.getenv("PUBLIC_BASE_URL", "https://console.fly.ori3com.cloud"),
        "openapi": "/openapi.json",
        "swagger_ui": "/docs",
        "tools": MCP_TOOLS,
        "note": "Each MCP tool is a thin wrapper over the REST endpoint shown. "
                "Agents can call the REST API directly, or run the stdio MCP server "
                "(o3c-dash/mcp/console-mcp.mjs) via `node`.",
    }

# ─── Frontend ────────────────────────────────────────────────────────────────

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

@app.get("/", include_in_schema=False)
async def serve_index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))

app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")

# ─── Main ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8080)))
