#!/usr/bin/env python3
"""fc-gateway — scale-to-zero wake-on-request proxy for ouiheberg microVMs.

Flow:  Caddy ──> fc-gateway(:9200) ──> [wake VM if asleep, wait ready] ──> microVM

Resolves the target project from the request Host header (first label == project
name), ensures its microVM is running (fc-spawn from ROOTFS_DIR/<name>/latest.ext4
if down), waits for the app TCP port, then reverse-proxies. A background reaper
fc-kills projects whose last request is older than their idle timeout.

Reads /opt/firecracker/projects/<name>/project.json  (fields: name, port,
machine.mem_mb/vcpu, scale_to_zero, idle_timeout_s).  No external deps (stdlib).
"""
import json, os, socket, subprocess, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT       = 9200
PROJ_DIR   = "/opt/firecracker/projects"
VM_DIR     = "/opt/firecracker/vms"
ROOTFS_DIR = "/opt/firecracker/rootfs"
BIN        = "/opt/firecracker/bin"
DEFAULT_IDLE = 300          # seconds
READY_TIMEOUT = 35          # max seconds to wait for a woken VM's port

_last_active = {}           # project -> epoch of last request
_locks = {}                 # project -> Lock (serialize wake per project)
_locks_guard = threading.Lock()

def _lock_for(name):
    with _locks_guard:
        if name not in _locks:
            _locks[name] = threading.Lock()
        return _locks[name]

# ── project + VM helpers ──────────────────────────────────────────────────────

def _project_for_host(host):
    """Resolve project by first DNS label == project name, or by matching its hostname/urls."""
    host = (host or "").split(":")[0]
    label = host.split(".")[0]
    pf = f"{PROJ_DIR}/{label}/project.json"
    if os.path.isfile(pf):
        try:
            return json.loads(open(pf).read())
        except Exception:
            pass
    import glob
    for f in glob.glob(f"{PROJ_DIR}/*/project.json"):
        try:
            pr = json.loads(open(f).read())
            if pr.get("hostname") == host or host in (pr.get("urls") or []):
                return pr
        except Exception:
            pass
    return None

def _vm_meta(name):
    mf = f"{VM_DIR}/{name}/meta.json"
    if os.path.isfile(mf):
        try:
            return json.loads(open(mf).read())
        except Exception:
            return None
    return None

def _alive(name):
    m = _vm_meta(name)
    if not m:
        return None
    try:
        os.kill(m.get("pid", 0), 0)
        return m
    except Exception:
        return None

def _tcp_ready(ip, port, timeout=1):
    try:
        with socket.create_connection((ip, int(port)), timeout=timeout):
            return True
    except Exception:
        return False

def _wake(proj):
    """Ensure the project's VM is up and its port is accepting; return guest_ip or None.
    Prefers Firecracker snapshot restore (~200ms, stateful-safe) over cold spawn."""
    name = proj["name"]
    port = proj.get("port", 8080)
    with _lock_for(name):
        m = _alive(name)
        if not m:
            snap = f"{VM_DIR}/{name}/snap.state"
            base = proj.get("base_rootfs") or f"{ROOTFS_DIR}/{name}/latest.ext4"
            if os.path.isfile(snap):
                # fast resume from snapshot (preserves memory + disk state)
                subprocess.run([f"{BIN}/fc-restore", name], capture_output=True, text=True, timeout=90)
            elif os.path.isfile(base):
                # cold spawn from image (stateless). clean stale dir/sentinel first.
                subprocess.run([f"{BIN}/fc-kill", name], capture_output=True, timeout=20)
                mc = proj.get("machine", {})
                subprocess.run([f"{BIN}/fc-spawn", f"--name={name}",
                                f"--mem={mc.get('mem_mb', 512)}", f"--cpu={mc.get('vcpu', 1)}",
                                f"--base={base}"], capture_output=True, text=True, timeout=120)
            else:
                return None  # no snapshot and no base image → cannot wake
            m = _vm_meta(name)
        if not m:
            return None
        ip = m["guest_ip"]
        deadline = time.time() + READY_TIMEOUT
        while time.time() < deadline:
            if _tcp_ready(ip, port):
                return ip
            time.sleep(0.3)
        return ip if _tcp_ready(ip, port) else None

# ── reaper ──────────────────────────────────────────────────────────────────────

def _reaper():
    while True:
        time.sleep(30)
        now = time.time()
        for pf in list(__import__("glob").glob(f"{PROJ_DIR}/*/project.json")):
            try:
                p = json.loads(open(pf).read())
            except Exception:
                continue
            if not p.get("scale_to_zero"):
                continue
            name = p["name"]
            idle = p.get("idle_timeout_s", DEFAULT_IDLE)
            last = _last_active.get(name, 0)
            if _alive(name) and last and (now - last) > idle:
                # stateful (snapshot) → pause+snapshot (preserve data); else kill+respawn
                if p.get("snapshot"):
                    subprocess.run([f"{BIN}/fc-snapshot", name], capture_output=True, timeout=90)
                else:
                    subprocess.run([f"{BIN}/fc-kill", name], capture_output=True, timeout=20)

# ── HTTP proxy handler ────────────────────────────────────────────────────────

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade", "content-length", "host"}

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass

    def _proxy(self):
        host = self.headers.get("Host", "")
        proj = _project_for_host(host)
        if not proj:
            self._err(404, f"fc-gateway: no project for {host}"); return
        name = proj["name"]; port = proj.get("port", 8080)
        _last_active[name] = time.time()
        ip = _wake(proj)
        if not ip:
            self._err(503, f"fc-gateway: {name} failed to wake"); return

        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else None
        url = f"http://{ip}:{port}{self.path}"
        req = urllib.request.Request(url, data=body, method=self.command)
        for k, v in self.headers.items():
            if k.lower() not in HOP:
                req.add_header(k, v)
        req.add_header("Host", host.split(":")[0])
        try:
            resp = urllib.request.urlopen(req, timeout=60)
        except urllib.error.HTTPError as e:
            resp = e
        except Exception as e:
            self._err(502, f"fc-gateway: upstream error — {e}"); return
        data = resp.read()
        self.send_response(resp.status if hasattr(resp, "status") else resp.getcode())
        for k, v in resp.headers.items():
            if k.lower() not in HOP:
                self.send_header(k, v)
        self.send_header("X-O3C-Woke", name)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try: self.wfile.write(data)
        except Exception: pass

    def _err(self, code, msg):
        b = msg.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        try: self.wfile.write(b)
        except Exception: pass

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _proxy

if __name__ == "__main__":
    threading.Thread(target=_reaper, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"fc-gateway on 0.0.0.0:{PORT}", flush=True)
    srv.serve_forever()
