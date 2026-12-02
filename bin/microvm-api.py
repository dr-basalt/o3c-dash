#!/usr/bin/env python3
"""fcpd — o3c microVM control plane v0.2 (Phase 4 proto)
Routes: existing fc-spawn/kill/list wraps + projects + Caddy routing
"""
import json, os, subprocess, threading, tomllib, re
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
from pathlib import Path

PORT      = 7700
VM_DIR    = "/opt/firecracker/vms"
PROJ_DIR  = "/opt/firecracker/projects"
CADDY_CFG = "/etc/caddy/Caddyfile"
DOMAIN    = "fly.ori3com.cloud"

os.makedirs(PROJ_DIR, exist_ok=True)

# ── Caddy config management ───────────────────────────────────────────────────

def _caddy_routes():
    """Read all project meta and return list of (hostname, vm_ip, port) tuples."""
    routes = []
    for proj_file in Path(PROJ_DIR).glob("*/project.json"):
        try:
            p = json.loads(proj_file.read_text())
            if p.get("vm_ip") and p.get("port"):
                hostname = f"{p['name']}.{DOMAIN}"
                routes.append((hostname, p["vm_ip"], p["port"]))
        except Exception:
            pass
    return routes

def _caddy_rewrite():
    """Regenerate Caddyfile from project registry and reload Caddy."""
    routes = _caddy_routes()
    lines = ['{\n  email kurushi9000@gmail.com\n}\n\n']
    lines.append(f'*.{DOMAIN}, {DOMAIN} {{\n')
    lines.append(f'  tls {{\n    dns cloudflare {os.environ.get("CLOUDFLARE_API_TOKEN","")}\n  }}\n\n')
    # Static: forge
    lines.append(f'  @forgejo host forge.{DOMAIN}\n')
    lines.append(f'  handle @forgejo {{\n    reverse_proxy 172.16.2.2:3000\n  }}\n\n')
    for hostname, vm_ip, port in routes:
        safe = re.sub(r'[^a-z0-9_]', '_', hostname.split('.')[0])
        lines.append(f'  @{safe} host {hostname}\n')
        lines.append(f'  handle @{safe} {{\n    reverse_proxy {vm_ip}:{port}\n  }}\n\n')
    lines.append(f'  respond "No app found for {{http.request.host}}" 404\n}}\n')
    with open(CADDY_CFG, 'w') as f:
        f.writelines(lines)
    subprocess.run(["caddy-cf", "reload", "--config", CADDY_CFG],
                   capture_output=True, timeout=10)

def _parse_machine_toml(toml_str):
    """Parse machine.toml content, return dict with run/resources/scale sections."""
    try:
        d = tomllib.loads(toml_str)
        return {
            "port": d.get("run", {}).get("port", 8080),
            "cmd":  d.get("run", {}).get("cmd", ""),
            "ready_path": d.get("run", {}).get("ready", {}).get("http", "/"),
            "vcpu":   d.get("resources", {}).get("vcpu", 1),
            "mem_mb": d.get("resources", {}).get("memory_mb", 512),
            "scale_min": d.get("scale", {}).get("min", 0),
            "scale_max": d.get("scale", {}).get("max", 1),
            "idle_timeout": d.get("scale", {}).get("idle_timeout", "30s"),
        }
    except Exception as e:
        return {"error": str(e)}

# ── HTTP handler ──────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args): pass

    def _send(self, code, data):
        body = json.dumps(data, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", len(body))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/")

        if path == "/health":
            self._send(200, {"ok": True, "version": "fcpd-0.2"})

        elif path == "/vms":
            r = subprocess.run(["fc-list", "--json"], capture_output=True, text=True, timeout=5)
            try: self._send(200, {"vms": json.loads(r.stdout or "[]")})
            except: self._send(200, {"vms": []})

        elif path.startswith("/vms/"):
            vm_id = path[5:]
            meta = f"{VM_DIR}/{vm_id}/meta.json"
            if not os.path.isfile(meta):
                self._send(404, {"error": f"VM '{vm_id}' not found"}); return
            with open(meta) as f: m = json.load(f)
            pid = m.get("pid", 0)
            try: os.kill(pid, 0); m["status"] = "running"
            except: m["status"] = "dead"
            self._send(200, m)

        elif path == "/v1/projects":
            projects = []
            for pf in Path(PROJ_DIR).glob("*/project.json"):
                try: projects.append(json.loads(pf.read_text()))
                except: pass
            self._send(200, {"projects": projects})

        elif path.startswith("/v1/projects/"):
            name = path[13:]
            pfile = f"{PROJ_DIR}/{name}/project.json"
            if not os.path.isfile(pfile):
                self._send(404, {"error": f"project '{name}' not found"}); return
            self._send(200, json.loads(open(pfile).read()))

        elif path == "/v1/healthz":
            self._send(200, {"ok": True, "domain": DOMAIN,
                             "projects": len(list(Path(PROJ_DIR).glob("*/project.json")))})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")

        # ── POST /vms (legacy spawn) ──
        if path == "/vms":
            body = self._read_body()
            args = ["fc-spawn"]
            if "name" in body: args.append(f"--name={body['name']}")
            if "mem"  in body: args.append(f"--mem={body['mem']}")
            if "cpu"  in body: args.append(f"--cpu={body['cpu']}")
            if "disk" in body: args.append(f"--disk={body['disk']}")
            if "base" in body: args.append(f"--base={body['base']}")
            try:
                r = subprocess.run(args, capture_output=True, text=True, timeout=120)
            except subprocess.TimeoutExpired:
                self._send(504, {"error": "spawn timeout"}); return
            if r.returncode != 0:
                self._send(500, {"error": r.stderr or r.stdout}); return
            meta = None
            for line in reversed(r.stdout.strip().splitlines()):
                try: meta = json.loads(line); break
                except: pass
            self._send(201, meta or {"stdout": r.stdout})

        # ── POST /v1/projects (register project) ──
        elif path == "/v1/projects":
            body = self._read_body()
            name = body.get("name")
            if not name or not re.match(r'^[a-z0-9-]+$', name):
                self._send(400, {"error": "name required, lowercase alphanum-dash"}); return
            machine_toml = body.get("machine_toml", "")
            parsed = _parse_machine_toml(machine_toml) if machine_toml else {}
            project = {
                "name": name,
                "github_url": body.get("github_url", ""),
                "branch": body.get("branch", "main"),
                "machine": parsed,
                "vm_ip": None,
                "port": parsed.get("port", 8080),
                "status": "registered",
                "hostname": f"{name}.{DOMAIN}",
            }
            os.makedirs(f"{PROJ_DIR}/{name}", exist_ok=True)
            with open(f"{PROJ_DIR}/{name}/project.json", "w") as f:
                json.dump(project, f, indent=2)
            if machine_toml:
                with open(f"{PROJ_DIR}/{name}/machine.toml", "w") as f:
                    f.write(machine_toml)
            self._send(201, project)

        # ── POST /v1/projects/:name/deploy (spawn VM for project) ──
        elif re.match(r'^/v1/projects/[a-z0-9-]+/deploy$', path):
            name = path.split("/")[3]
            pfile = f"{PROJ_DIR}/{name}/project.json"
            if not os.path.isfile(pfile):
                self._send(404, {"error": f"project '{name}' not found"}); return
            p = json.loads(open(pfile).read())
            m = p.get("machine", {})
            args = ["fc-spawn", f"--name={name}",
                    f"--mem={m.get('mem_mb', 512)}",
                    f"--cpu={m.get('vcpu', 1)}"]
            if p.get("base_rootfs"):
                args.append(f"--base={p['base_rootfs']}")
            try:
                r = subprocess.run(args, capture_output=True, text=True, timeout=120)
            except subprocess.TimeoutExpired:
                self._send(504, {"error": "deploy timeout"}); return
            if r.returncode != 0:
                self._send(500, {"error": r.stderr}); return
            meta = None
            for line in reversed(r.stdout.strip().splitlines()):
                try: meta = json.loads(line); break
                except: pass
            if meta:
                p["vm_ip"]  = meta["guest_ip"]
                p["status"] = "running"
                with open(pfile, "w") as f: json.dump(p, f, indent=2)
                _caddy_rewrite()
            self._send(200, {"deployed": name, "vm": meta})

        # ── POST /v1/projects/:name/wake ──
        elif re.match(r'^/v1/projects/[a-z0-9-]+/wake$', path):
            name = path.split("/")[3]
            pfile = f"{PROJ_DIR}/{name}/project.json"
            if not os.path.isfile(pfile):
                self._send(404, {"error": "project not found"}); return
            # Same as deploy
            self.path = f"/v1/projects/{name}/deploy"
            self.do_POST()

        # ── POST /v1/projects/:name/sleep ──
        elif re.match(r'^/v1/projects/[a-z0-9-]+/sleep$', path):
            name = path.split("/")[3]
            subprocess.run(["fc-kill", name], capture_output=True, timeout=15)
            pfile = f"{PROJ_DIR}/{name}/project.json"
            if os.path.isfile(pfile):
                p = json.loads(open(pfile).read())
                p["vm_ip"] = None; p["status"] = "stopped"
                with open(pfile, "w") as f: json.dump(p, f, indent=2)
                _caddy_rewrite()
            self._send(200, {"slept": name})

        else:
            self._send(404, {"error": "not found"})

    def do_DELETE(self):
        path = urlparse(self.path).path.rstrip("/")
        if path.startswith("/vms/"):
            vm_id = path[5:]
            r = subprocess.run(["fc-kill", vm_id], capture_output=True, text=True, timeout=15)
            if r.returncode == 0: self._send(200, {"killed": vm_id})
            else: self._send(500, {"error": r.stderr or r.stdout})
        elif path.startswith("/v1/projects/"):
            name = path[13:]
            subprocess.run(["fc-kill", name], capture_output=True, timeout=15)
            pdir = f"{PROJ_DIR}/{name}"
            if os.path.isdir(pdir):
                import shutil; shutil.rmtree(pdir)
                _caddy_rewrite()
                self._send(200, {"deleted": name})
            else:
                self._send(404, {"error": "project not found"})
        else:
            self._send(404, {"error": "not found"})


if __name__ == "__main__":
    srv = HTTPServer(("0.0.0.0", PORT), Handler)
    print(f"fcpd 0.2 on 0.0.0.0:{PORT} | domain={DOMAIN}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
