#!/usr/bin/env python3
"""fcpd — o3c microVM control plane v0.3
Routes: fc-spawn/kill/list wraps + projects + Caddy routing + image pull + env injection
"""
import json, os, subprocess, shlex, threading, tomllib, re
from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
from pathlib import Path

PORT       = 7700
VM_DIR     = "/opt/firecracker/vms"
PROJ_DIR   = "/opt/firecracker/projects"
ROOTFS_DIR = "/opt/firecracker/rootfs"
CADDY_CFG  = "/etc/caddy/Caddyfile"
DOMAIN     = "fly.ori3com.cloud"

os.makedirs(PROJ_DIR, exist_ok=True)

# ── Caddy config management ───────────────────────────────────────────────────

# Hand-maintained static routes that must survive every regeneration. A project
# with the same subdomain name overrides the static entry (dynamic wins).
STATIC_ROUTES = {
    "forge":   ("172.16.1.2", 3000),
    "console": ("172.16.2.2", 8080),
    "build":   ("127.0.0.1", 9100),
    "lago":    ("172.16.4.2", 80),
}
# Scale-to-zero wake proxy (fc-gateway): scale_to_zero projects route here instead
# of directly at their microVM IP, so requests wake the VM on demand.
GATEWAY = ("127.0.0.1", 9200)

# Extra site blocks (custom domains outside *.DOMAIN) appended verbatim, and
# preserved across every regeneration. Format: fqdn -> (ip, port).
_CF_TOK = os.environ.get("CLOUDFLARE_API_TOKEN", "")
EXTRA_CUSTOM_DOMAINS = {
    # mehdibaehr is scale-to-zero → route its custom domain through the gateway.
    "mehdibaehr-attraction.ori3com.cloud": GATEWAY,
}
EXTRA_SITES = (
    "harbor.evo.coachlibre.com {\n"
    "  tls {\n    dns cloudflare " + _CF_TOK + "\n  }\n"
    "  reverse_proxy 127.0.0.1:5080\n}\n\n"
) + "".join(
    f"{fqdn} {{\n  tls {{\n    dns cloudflare {_CF_TOK}\n  }}\n  reverse_proxy {ip}:{port}\n}}\n\n"
    for fqdn, (ip, port) in EXTRA_CUSTOM_DOMAINS.items()
)

def _caddy_routes():
    """Return (hostname, ip, port) per project. scale_to_zero → gateway (so a
    request wakes the VM); otherwise the live VM IP (only if currently up)."""
    routes = []
    for proj_file in Path(PROJ_DIR).glob("*/project.json"):
        try:
            p = json.loads(proj_file.read_text())
            name = p["name"]; port = p.get("port", 8080)
            hostname = f"{name}.{DOMAIN}"
            if p.get("scale_to_zero"):
                routes.append((hostname, GATEWAY[0], GATEWAY[1]))
            elif p.get("vm_ip"):
                routes.append((hostname, p["vm_ip"], port))
        except Exception:
            pass
    return routes

def _caddy_rewrite():
    """Regenerate Caddyfile from static routes + project registry, then reload Caddy."""
    # Merge static routes with dynamic project routes; dynamic (project) wins.
    merged = dict(STATIC_ROUTES)  # name -> (ip, port)
    for hostname, vm_ip, port in _caddy_routes():
        merged[hostname.split('.')[0]] = (vm_ip, port)

    lines = ['{\n  email kurushi9000@gmail.com\n}\n\n']
    lines.append(f'*.{DOMAIN}, {DOMAIN} {{\n')
    lines.append(f'  tls {{\n    dns cloudflare {os.environ.get("CLOUDFLARE_API_TOKEN","")}\n  }}\n\n')
    for name, (vm_ip, port) in merged.items():
        safe = re.sub(r'[^a-z0-9_]', '_', name)
        lines.append(f'  @{safe} host {name}.{DOMAIN}\n')
        lines.append(f'  handle @{safe} {{\n    reverse_proxy {vm_ip}:{port}\n  }}\n\n')
    lines.append(f'  respond "No app found for {{http.request.host}}" 404\n}}\n\n')
    lines.append(EXTRA_SITES)
    with open(CADDY_CFG, 'w') as f:
        f.writelines(lines)
    subprocess.run(["caddy-cf", "reload", "--config", CADDY_CFG],
                   capture_output=True, timeout=10)

def _inject_env(guest_ip, ssh_key, env_dict):
    """SSH into a booted VM and write env vars to /etc/app-env."""
    if not env_dict:
        return
    lines = "\n".join(f'export {k}="{v}"' for k, v in env_dict.items())
    script = f"printf '%s\\n' {shlex.quote(lines)} > /etc/app-env && chmod 600 /etc/app-env && ln -sf /etc/app-env /etc/profile.d/app-env.sh"
    subprocess.run(
        ["ssh", "-i", ssh_key, "-o", "StrictHostKeyChecking=no",
         "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
         f"root@{guest_ip}", script],
        timeout=15, capture_output=True
    )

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

def _vm_running(name):
    """True if the project's microVM process is alive."""
    mf = f"{VM_DIR}/{name}/meta.json"
    if not os.path.isfile(mf):
        return False
    try:
        pid = json.loads(open(mf).read()).get("pid", 0)
        os.kill(pid, 0)
        return True
    except Exception:
        return False

def _vm_ip(name):
    try:
        return json.loads(open(f"{VM_DIR}/{name}/meta.json").read()).get("guest_ip")
    except Exception:
        return None

def _rss_mib(pid):
    """Actual host memory committed by a (firecracker) process, in MiB."""
    try:
        for line in open(f"/proc/{pid}/status"):
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024)
    except Exception:
        pass
    return 0

def _meminfo():
    d = {}
    try:
        for line in open("/proc/meminfo"):
            k, v = line.split(":", 1)
            d[k] = int(v.strip().split()[0])  # kB
    except Exception:
        pass
    ksm = 0
    try:
        ksm = int(open("/sys/kernel/mm/ksm/run").read().strip())
    except Exception:
        pass
    return {
        "mem_total_mib": round(d.get("MemTotal", 0) / 1024),
        "mem_available_mib": round(d.get("MemAvailable", 0) / 1024),
        "swap_total_mib": round(d.get("SwapTotal", 0) / 1024),
        "swap_free_mib": round(d.get("SwapFree", 0) / 1024),
        "ksm": ksm,
    }

def _vm_url_map():
    """Map guest_ip → [exposed FQDNs], resolved from static routes + projects +
    custom domains (gateway-routed hosts resolve to their project's VM IP)."""
    m = {}
    def add(ip, host):
        if not ip:
            return
        m.setdefault(ip, [])
        if host not in m[ip]:
            m[ip].append(host)
    for name, (ip, port) in STATIC_ROUTES.items():
        if ip != GATEWAY[0]:
            add(ip, f"{name}.{DOMAIN}")
    for pf in Path(PROJ_DIR).glob("*/project.json"):
        try:
            p = json.loads(pf.read_text())
            add(_vm_ip(p["name"]), f"{p['name']}.{DOMAIN}")
        except Exception:
            pass
    for fqdn, _t in EXTRA_CUSTOM_DOMAINS.items():
        add(_vm_ip(fqdn.split(".")[0]), fqdn)
    return m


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
            self._send(200, {"ok": True, "version": "fcpd-0.3"})

        elif path == "/vms":
            r = subprocess.run(["fc-list", "--json"], capture_output=True, text=True, timeout=5)
            try:
                vms = json.loads(r.stdout or "[]")
                umap = _vm_url_map()
                live_names = set()
                for v in vms:
                    v["urls"] = umap.get(v.get("guest_ip"), [])
                    v["rss_mib"] = _rss_mib(v.get("pid", 0)) if v.get("status") == "running" else 0
                    live_names.add(v.get("id"))
                # Union registered projects that have no live VM dir → show as stopped
                for pf in Path(PROJ_DIR).glob("*/project.json"):
                    try:
                        p = json.loads(pf.read_text())
                        if p["name"] in live_names:
                            continue
                        vms.append({
                            "id": p["name"], "status": "stopped",
                            "guest_ip": _vm_ip(p["name"]) or "",
                            "mem_mib": p.get("machine", {}).get("mem_mb", 512),
                            "vcpu": p.get("machine", {}).get("vcpu", 1),
                            "slot": None, "pid": None, "rss_mib": 0,
                            "urls": umap.get(_vm_ip(p["name"]), []),
                            "scale_to_zero": p.get("scale_to_zero", False),
                        })
                    except Exception:
                        pass
                self._send(200, {"vms": vms})
            except Exception:
                self._send(200, {"vms": []})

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
                try:
                    p = json.loads(pf.read_text())
                    p["mem_mb"] = p.get("machine", {}).get("mem_mb", 512)
                    p["status"] = "running" if _vm_running(p["name"]) else "stopped"
                    projects.append(p)
                except Exception:
                    pass
            self._send(200, {"projects": projects})

        elif path.startswith("/v1/projects/"):
            name = path[13:]
            pfile = f"{PROJ_DIR}/{name}/project.json"
            if not os.path.isfile(pfile):
                self._send(404, {"error": f"project '{name}' not found"}); return
            self._send(200, json.loads(open(pfile).read()))

        elif path == "/v1/healthz":
            # sum actual RSS of all firecracker processes = real committed memory
            rss = 0
            for mf in Path(VM_DIR).glob("*/meta.json"):
                try:
                    pid = json.loads(mf.read_text()).get("pid", 0)
                    os.kill(pid, 0)
                    rss += _rss_mib(pid)
                except Exception:
                    pass
            info = {"ok": True, "domain": DOMAIN, "region": "FSN1",
                    "projects": len(list(Path(PROJ_DIR).glob("*/project.json"))),
                    "vm_rss_used_mib": rss}
            info.update(_meminfo())
            self._send(200, info)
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
            if meta and body.get("env"):
                _inject_env(meta["guest_ip"], meta.get("ssh_key", f"{VM_DIR}/{meta['id']}/id_fc"), body["env"])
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
                "env": body.get("env", {}),
                "vm_ip": None,
                "port": body.get("port", parsed.get("port", 8080)),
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
            # Base rootfs: explicit > pulled image (ROOTFS_DIR/<name>/latest.ext4) > default
            base = p.get("base_rootfs")
            if not base:
                pulled = f"{ROOTFS_DIR}/{name}/latest.ext4"
                if os.path.isfile(pulled):
                    base = pulled
            if base:
                args.append(f"--base={base}")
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
                if p.get("env"):
                    _inject_env(meta["guest_ip"],
                                meta.get("ssh_key", f"{VM_DIR}/{name}/id_fc"),
                                p["env"])
            self._send(200, {"deployed": name, "vm": meta})

        # ── POST /v1/projects/:name/scale2zero (toggle wake-on-request) ──
        elif re.match(r'^/v1/projects/[a-z0-9-]+/scale2zero$', path):
            name = path.split("/")[3]
            pfile = f"{PROJ_DIR}/{name}/project.json"
            if not os.path.isfile(pfile):
                self._send(404, {"error": "project not found"}); return
            body = self._read_body()
            p = json.loads(open(pfile).read())
            p["scale_to_zero"] = bool(body.get("enabled", True))
            if "idle_timeout_s" in body:
                p["idle_timeout_s"] = int(body["idle_timeout_s"])
            p.setdefault("idle_timeout_s", 300)
            with open(pfile, "w") as f: json.dump(p, f, indent=2)
            _caddy_rewrite()  # reroute via gateway (on) or direct VM IP (off)
            self._send(200, {"name": name, "scale_to_zero": p["scale_to_zero"],
                             "idle_timeout_s": p["idle_timeout_s"]})

        # ── POST /v1/projects/:name/wake ──
        elif re.match(r'^/v1/projects/[a-z0-9-]+/wake$', path):
            name = path.split("/")[3]
            pfile = f"{PROJ_DIR}/{name}/project.json"
            if not os.path.isfile(pfile):
                self._send(404, {"error": "project not found"}); return
            if os.path.isfile(f"{VM_DIR}/{name}/snap.state"):
                # resume from snapshot
                r = subprocess.run(["/opt/firecracker/bin/fc-restore", name],
                                   capture_output=True, text=True, timeout=90)
                try:
                    p = json.loads(open(pfile).read())
                    meta = json.loads(open(f"{VM_DIR}/{name}/meta.json").read())
                    p["vm_ip"] = meta.get("guest_ip"); p["status"] = "running"
                    with open(pfile, "w") as f: json.dump(p, f, indent=2)
                    _caddy_rewrite()
                except Exception: pass
                self._send(200 if r.returncode == 0 else 500,
                           {"woke": name, "mode": "restore", "out": (r.stdout or r.stderr)[:200]})
            else:
                # cold spawn (same as deploy)
                self.path = f"/v1/projects/{name}/deploy"
                self.do_POST()

        # ── POST /v1/projects/:name/sleep ──
        elif re.match(r'^/v1/projects/[a-z0-9-]+/sleep$', path):
            name = path.split("/")[3]
            pfile = f"{PROJ_DIR}/{name}/project.json"
            p = json.loads(open(pfile).read()) if os.path.isfile(pfile) else {}
            if p.get("snapshot"):
                # stateful: pause + snapshot (preserve data + fast resume)
                subprocess.run(["/opt/firecracker/bin/fc-snapshot", name], capture_output=True, timeout=90)
            else:
                subprocess.run(["fc-kill", name], capture_output=True, timeout=15)
            if os.path.isfile(pfile):
                p["vm_ip"] = None; p["status"] = "stopped"
                with open(pfile, "w") as f: json.dump(p, f, indent=2)
                _caddy_rewrite()
            self._send(200, {"slept": name})

        # ── POST /v1/images/pull (registry → rootfs, docker-less via skopeo) ──
        elif path == "/v1/images/pull":
            body = self._read_body()
            fly_token = body.get("fly_token", "")
            image     = body.get("image", "")
            name      = body.get("name") or re.sub(r'[^a-z0-9-]', '-', image.split("/")[-1].split(":")[0])
            size_gib  = int(body.get("size_gib", 4))

            if not image:
                self._send(400, {"error": "image required"}); return

            # Authenticate skopeo against the source registry; the credential persists
            # to the default auth file that oci-to-rootfs's internal `skopeo copy` reuses.
            src_registry = image.split("/")[0]
            if fly_token:
                login = subprocess.run(
                    ["skopeo", "login", "--username", "x", "--password-stdin", src_registry],
                    input=fly_token.encode(), capture_output=True, timeout=30
                )
                if login.returncode != 0:
                    self._send(500, {"error": f"skopeo login {src_registry}: {login.stderr.decode()[:300]}"}); return

            os.makedirs(f"{ROOTFS_DIR}/{name}", exist_ok=True)
            rootfs_path = f"{ROOTFS_DIR}/{name}/latest.ext4"
            r = subprocess.run(
                ["/opt/firecracker/bin/oci-to-rootfs", image, rootfs_path, f"--size={size_gib}"],
                capture_output=True, text=True, timeout=900
            )
            if r.returncode != 0:
                self._send(500, {"error": f"oci-to-rootfs: {(r.stderr or r.stdout)[:400]}"}); return

            self._send(201, {"name": name, "rootfs": rootfs_path})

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
    # Threaded: a slow handler (fc-spawn/SSH-wait/oci pull) must not freeze the whole
    # API — a single-threaded server hung the console's host view (empty VMs/RAM).
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"fcpd 0.3 (threaded) on 0.0.0.0:{PORT} | domain={DOMAIN}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
