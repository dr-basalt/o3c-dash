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
        return await _get(f"{HOST_API}/host")
    except Exception as e:
        raise HTTPException(502, str(e))

# ─── Images (Forgejo OCI registry) ──────────────────────────────────────────

@app.get("/api/images")
async def list_images():
    try:
        data = await _get(f"{FORGE}/v2/_catalog",
                          headers={**forge_headers(), "Accept": "application/json"})
        repos = data.get("repositories", [])
        images = []
        for repo in repos:
            try:
                tags = await _get(f"{FORGE}/v2/{repo}/tags/list",
                                   headers=forge_headers())
                images.append({"name": repo, "tags": tags.get("tags", [])})
            except Exception:
                images.append({"name": repo, "tags": []})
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
    # Placeholder — ZeroFS volumes are managed per-host, no central API yet
    return {"volumes": []}

# ─── Frontend ────────────────────────────────────────────────────────────────

STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "static")

@app.get("/", include_in_schema=False)
async def serve_index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))

app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")

# ─── Main ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8080)))
