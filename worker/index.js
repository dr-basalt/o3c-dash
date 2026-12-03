/**
 * o3c-router — Cloudflare Worker (data plane)
 * Routes incoming requests to the right backend based on the KV routing table
 * written by the control plane (console.fly.ori3com.cloud).
 *
 * KV key   : "hostname:<fqdn>"
 * KV value : {
 *   target:       "https://82.41.137.33"   // PUBLIC origin reachable from CF edge
 *   host_header:  "console.fly.ori3com.cloud" // optional: Host sent to origin (for ingress routing)
 *   provider:     "ouiheberg",
 *   wake_ms:      280,
 *   updated_at:   "2026-12-03"
 * }
 *
 * NB: CF Workers run on the global edge and can only reach PUBLIC origins.
 * Internal microVM IPs (172.16.x.x) are not reachable — target the public
 * ingress (Caddy on the host's public IP) and use host_header so it routes
 * to the right internal app.
 */
export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    const host = url.hostname;

    // Health check (does not touch KV)
    if (url.pathname === "/_o3c/health") {
      return Response.json({ ok: true, worker: "o3c-router", host });
    }

    // Lookup routing decision
    const route = await env.ROUTING_KV.get("hostname:" + host, { type: "json" });
    if (!route || !route.target) {
      // No explicit route → fall through to origin. A subrequest to the same
      // zone hostname bypasses this Worker and hits origin, so proxied hosts
      // not yet in KV keep working unchanged.
      return fetch(req);
    }

    // Build the proxied URL: swap scheme/host/port, keep path + query.
    const target = new URL(route.target);
    const proxiedUrl = new URL(req.url);
    proxiedUrl.protocol = target.protocol;
    proxiedUrl.hostname = target.hostname;
    proxiedUrl.port = target.port || "";

    // Clean headers: forward everything except Host (let it be derived, or set
    // explicitly for ingress routing). Forwarding the edge Host causes error 1003.
    const headers = new Headers(req.headers);
    headers.delete("host");
    if (route.host_header) headers.set("host", route.host_header);

    const proxyReq = new Request(proxiedUrl.toString(), {
      method: req.method,
      headers,
      body: ["GET", "HEAD"].includes(req.method) ? undefined : req.body,
      redirect: "follow"
    });

    try {
      const resp = await fetch(proxyReq);
      const outHeaders = new Headers(resp.headers);
      outHeaders.set("X-O3C-Provider", route.provider || "unknown");
      outHeaders.set("X-O3C-Wake-Ms", String(route.wake_ms || 0));
      return new Response(resp.body, {
        status: resp.status,
        statusText: resp.statusText,
        headers: outHeaders
      });
    } catch (err) {
      return new Response("o3c-router: upstream error — " + err.message, {
        status: 502,
        headers: { "Content-Type": "text/plain" }
      });
    }
  }
};
