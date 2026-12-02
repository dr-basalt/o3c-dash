#!/usr/bin/env python3
"""
o3c Control Plane API — wraps ouiheberg microVM API + Forgejo registry + build webhook.

Env vars:
  HOST_API_URL       http://127.0.0.1:7700         microVM REST API (from guest: http://172.16.X.1:7700)
  FORGE_URL          https://forge.fly.ori3com.cloud Forgejo instance
  FORGE_USER         dr-basalt
  FORGE_TOKEN        <Forgejo API token>
  BUILD_WEBHOOK_URL  https://build.fly.ori3com.cloud/v1/projects/{id}/deployments
  PORT               8080
"""
import os, json, httpx
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel
from typing import Optional

HOST_API = os.getenv("HOST_API_URL", "http://127.0.0.1:7700")
FORGE    = os.getenv("FORGE_URL",    "https://forge.fly.ori3com.cloud")
FORGE_USER  = os.getenv("FORGE_USER",  "dr-basalt")
FORGE_TOKEN = os.getenv("FORGE_TOKEN", "")
BUILD_HOOK  = os.getenv("BUILD_WEBHOOK_URL", "https://build.fly.ori3com.cloud")

app = FastAPI(title="o3c Control Plane", version="1.0.0")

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

# ─── VMs ────────────────────────────────────────────────────────────────────

@app.get("/api/vms")
async def list_vms():
    try:
        return await _get(f"{HOST_API}/vms")
    except Exception as e:
        raise HTTPException(502, f"microVM API unreachable: {e}")

class SpawnRequest(BaseModel):
    name: str
    mem: int = 256
    cpu: int = 1
    disk: int = 2
    base: Optional[str] = None

@app.post("/api/vms")
async def spawn_vm(req: SpawnRequest):
    payload = {"name": req.name, "mem": req.mem, "cpu": req.cpu, "disk": req.disk}
    if req.base:
        payload["base"] = req.base
    try:
        return await _post(f"{HOST_API}/vms", json=payload)
    except Exception as e:
        raise HTTPException(502, str(e))

@app.delete("/api/vms/{vm_id}")
async def kill_vm(vm_id: str):
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.delete(f"{HOST_API}/vms/{vm_id}")
            r.raise_for_status()
            return r.json()
    except Exception as e:
        raise HTTPException(502, str(e))

@app.get("/api/host")
async def host_status():
    try:
        return await _get(f"{HOST_API}/v1/healthz")
    except Exception as e:
        raise HTTPException(502, str(e))

# ─── Images (Forgejo OCI registry) ──────────────────────────────────────────

@app.get("/api/images")
async def list_images():
    try:
        # Use Forgejo packages API (OCI = container type)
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
    token: str

@app.post("/api/flyio/list")
async def flyio_list(req: FlyListReq):
    hdrs = {"Authorization": f"Bearer {req.token}"}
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
