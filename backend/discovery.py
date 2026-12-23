"""Auto-discover served models from LiteLLM's routing table.

config.yaml `models:` stays the place for overrides (identity, aliases, clusters).
Any LiteLLM deployment whose endpoint is not covered there shows up on its own:
FleetStat probes the endpoint's /v1/models and (for vLLM) /metrics directly,
so no Prometheus change is needed for a newly loaded model.
"""
import asyncio
import ipaddress
import json
import logging
import time
from urllib.parse import urlparse

import httpx

log = logging.getLogger("fleet-stat")

SHOW_AFTER_DOWN_S = 24 * 3600   # keep a card for a model that went away this long
VLLM_GAUGES = {
    "vllm:num_requests_running": "running",
    "vllm:num_requests_waiting": "waiting",
    "vllm:kv_cache_usage_perc": "kv",
    "vllm:gpu_cache_usage_perc": "kv",
}
VLLM_COUNTERS = {"vllm:prompt_tokens_total": "prompt", "vllm:generation_tokens_total": "gen"}
# llama.cpp llama-server --metrics
LLAMACPP = {"llamacpp:requests_processing": "running", "llamacpp:requests_deferred": "waiting",
            "llamacpp:tokens_predicted_total": "gen", "llamacpp:prompt_tokens_total": "prompt"}


def _endpoint(api_base):
    """'http://192.168.1.100:8003/v1' -> ('192.168.1.100', 8003, 'http://192.168.1.100:8003')."""
    if not api_base:
        return None
    u = urlparse(api_base)
    if not u.hostname:
        return None
    try:
        if not ipaddress.ip_address(u.hostname).is_private:
            return None          # cloud providers are not fleet hardware
    except ValueError:
        if not u.hostname.endswith((".lan", ".local", ".lab.af")) and "." in u.hostname:
            return None
    port = u.port or (443 if u.scheme == "https" else 80)
    return u.hostname, port, f"{u.scheme}://{u.hostname}:{port}"


def _host_of(instance):
    if not instance:
        return None
    s = str(instance)
    if "://" in s:
        return urlparse(s).hostname
    return s.split(":")[0]


def covered_endpoints(cfg):
    """host:port pairs already described by hand-written config entries."""
    out = set()
    for m in cfg.get("_configured_models", cfg["models"]):
        for k in ("vllm_instance", "comfy_url", "base_url"):
            v = m.get(k)
            if v:
                v = v if "://" in v else f"http://{v}"
                u = urlparse(v)
                out.add(f"{u.hostname}:{u.port or 80}")
    return out


def node_by_ip(cfg):
    out = {}
    for n in cfg["nodes"]:
        for k in ("node_instance", "gpu_instance", "ollama_url", "ip"):
            h = _host_of(n.get(k))
            if h:
                out.setdefault(h, n["id"])
    return out


def group_deployments(cfg, rows):
    """LiteLLM /model/info rows -> {endpoint_base: {...}} for endpoints not in config."""
    covered = covered_endpoints(cfg)
    known = cfg["_configured_by_name"]
    nodes = node_by_ip(cfg)
    groups = {}
    for r in rows:
        name = r.get("model_name")
        lp = r.get("litellm_params") or {}
        ep = _endpoint(lp.get("api_base"))
        if not name or not ep:
            continue
        host, port, base = ep
        if f"{host}:{port}" in covered:
            continue
        g = groups.setdefault(base, {"base": base, "host": host, "names": set(),
                                     "node": nodes.get(host, host), "ctx": None,
                                     "max_output": None, "upstream": lp.get("model")})
        g["names"].add(name)
        mi = r.get("model_info") or {}
        g["ctx"] = g["ctx"] or mi.get("max_input_tokens")
        g["max_output"] = g["max_output"] or mi.get("max_output_tokens") or lp.get("max_tokens")
    # An endpoint whose names are all configured aliases is just routing, not a new model.
    return {b: g for b, g in groups.items() if not g["names"] <= set(known)}


def routes(rows):
    """{'host:port': [LiteLLM model names routed there]} for LAN endpoints."""
    out = {}
    for r in rows:
        ep = _endpoint((r.get("litellm_params") or {}).get("api_base"))
        if ep and r.get("model_name"):
            out.setdefault(f"{ep[0]}:{ep[1]}", set()).add(r["model_name"])
    return {k: sorted(v) for k, v in out.items()}


def parse_metrics(text):
    """-> (engine or None, values). Understands vLLM and llama.cpp."""
    vals, engine = {}, None
    for line in text.splitlines():
        if line.startswith("vllm:"):
            engine = "vllm"
        elif line.startswith("llamacpp:"):
            engine = "llama.cpp"
        else:
            continue
        key, _, rest = line.partition(" ")
        metric = key.split("{")[0]
        try:
            v = float(rest.split()[0])
        except (ValueError, IndexError):
            continue
        field = VLLM_GAUGES.get(metric) or VLLM_COUNTERS.get(metric) or LLAMACPP.get(metric)
        if field:
            vals[field] = vals.get(field, 0.0) + v
    return engine, vals


class Discovery:
    def __init__(self, cfg, store, state):
        self.cfg, self.store, self.state = cfg, store, state
        self.last_counters = {}
        try:
            self.last_up = json.loads(store.get_meta("discovery_last_up", "{}") or "{}")
        except Exception:
            self.last_up = {}

    async def _probe(self, client, g):
        st = {"up": False}
        try:
            r = await client.get(f"{g['base']}/v1/models", timeout=4)
            if r.status_code == 200:
                data = (r.json().get("data") or [{}])
                st["up"] = True
                st["served_model"] = data[0].get("root") or data[0].get("id")
                st["served_id"] = data[0].get("id")
                st["ctx_live"] = data[0].get("max_model_len") or (data[0].get("meta") or {}).get("n_ctx")
        except Exception:
            pass
        if not st["up"]:
            return st, None
        try:
            r = await client.get(f"{g['base']}/metrics", timeout=4)
            if r.status_code == 200:
                engine, vals = parse_metrics(r.text)
                if engine:
                    st["engine"] = engine
                    st["running"] = vals.get("running", 0)
                    st["waiting"] = vals.get("waiting", 0)
                    if "kv" in vals:
                        st["kv_cache_pct"] = vals["kv"] * 100
                    now = time.time()
                    prev = self.last_counters.get(g["base"])
                    self.last_counters[g["base"]] = (now, vals.get("prompt", 0), vals.get("gen", 0))
                    if prev and now > prev[0]:
                        dt = now - prev[0]
                        st["prompt_tps"] = max(0.0, (vals.get("prompt", 0) - prev[1]) / dt)
                        st["gen_tps"] = max(0.0, (vals.get("gen", 0) - prev[2]) / dt)
        except Exception:
            pass
        return st, st.get("engine")

    def _publish(self, groups, status):
        now = time.time()
        models, by_status = [], {}
        for base, g in sorted(groups.items()):
            st = status.get(base) or {"up": False}
            if st["up"]:
                self.last_up[base] = now
            seen = self.last_up.get(base)
            if not seen or now - seen > SHOW_AFTER_DOWN_S:
                continue          # never answered (or long gone): don't clutter the board
            names = sorted(g["names"], key=lambda n: (-len(n), n))
            name = names[0]
            ctx = st.get("ctx_live") or g["ctx"]
            m = {"name": name, "aliases": names[1:], "hosts": [g["node"]],
                 "engine": st.get("engine") or "openai", "ctx": ctx,
                 "max_output": g["max_output"], "discovered": True, "base_url": base,
                 "identity": {"repo": st["served_model"]} if st.get("served_model") and "/" in st["served_model"] else None}
            models.append(m)
            by_status[name] = {**st, "engine": m["engine"], "last_up": seen}
        self.store.set_meta("discovery_last_up", json.dumps(self.last_up))
        configured = self.cfg["_configured_models"]
        self.cfg["models"] = configured + models
        mb = dict(self.cfg["_configured_by_name"])
        for m in models:
            mb.setdefault(m["name"], m)
            for a in m["aliases"]:
                mb.setdefault(a, m)
        self.cfg["_models_by_name"] = mb
        self.state["discovery"] = {"ts": now, "models": by_status, "error": None}

    async def run(self):
        src = self.cfg["sources"]["litellm"]
        headers = {"Authorization": f"Bearer {src['master_key']}"}
        interval = (self.cfg.get("discovery") or {}).get("seconds", 30)
        async with httpx.AsyncClient() as client:
            while True:
                try:
                    r = await client.get(f"{src['url']}/model/info", headers=headers, timeout=10)
                    r.raise_for_status()
                    rows = r.json().get("data") or []
                    groups = group_deployments(self.cfg, rows)
                    probes = await asyncio.gather(*[self._probe(client, g) for g in groups.values()])
                    status = {b: p[0] for b, p in zip(groups, probes)}
                    cfg_probe = [m for m in self.cfg["_configured_models"]
                                 if m.get("base_url") and m.get("engine") not in ("vllm", "ollama", "comfyui")]
                    cfg_res = await asyncio.gather(*[self._probe(client, {"base": m["base_url"].rstrip("/").removesuffix("/v1")})
                                                     for m in cfg_probe])
                    self._publish(groups, status)
                    for m, (st, _) in zip(cfg_probe, cfg_res):
                        self.state["discovery"]["models"][m["name"]] = {**st, "engine": m["engine"]}
                    self.state["discovery"]["routes"] = routes(rows)
                    be = {}
                    for row in rows:
                        mdl = (row.get("litellm_params") or {}).get("model")
                        if row.get("model_name") and mdl:
                            be.setdefault(row["model_name"], []).append(mdl)
                    self.state["discovery"]["backends"] = be
                except Exception as e:
                    self.state["discovery"] = {**self.state.get("discovery", {}), "error": str(e)}
                    log.warning("model discovery failed: %s", e)
                await asyncio.sleep(interval)
