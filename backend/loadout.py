"""Loaded-now view: what occupies each GPU (or each ollama box's memory).

Fed by clients/collector/collect-gpus.py (per-process GPU memory, pushed to
/api/gpus/ingest) plus the ollama poller, LiteLLM routes from discovery.py and
live model status from the Prometheus/discovery pollers.
"""
import time
from urllib.parse import urlparse

from .discovery import node_by_ip

STALE_S = 180


def _hostport(v):
    if not v:
        return None
    v = v if "://" in v else f"http://{v}"
    u = urlparse(v)
    return u.hostname, u.port or 80


def _model_endpoints(cfg):
    out = {}
    for m in cfg["models"]:
        for k in ("vllm_instance", "base_url", "comfy_url"):
            hp = _hostport(m.get(k))
            if hp:
                out.setdefault(hp, m)
    return out


def _match(cfg, node_id, ips, proc, endpoints, status, ollama=None):
    """GPU process -> (model dict or None, endpoint (host, port) or None)."""
    node = next((n for n in cfg["nodes"] if n["id"] == node_id), {})
    ohp = _hostport(node.get("ollama_url"))
    if ohp and ohp[1] in (proc.get("ports") or []) and (ollama or {}).get("sizes"):
        # an ollama runner: pick the loaded model whose size is closest
        sizes = ollama["sizes"]
        name = min(sizes, key=lambda k: abs(sizes[k] / 2**20 - (proc.get("mem_mib") or 0)))
        m = next((x for x in cfg["models"] if x.get("ollama_model") == name), None)
        return (m or {"name": name, "aliases": [], "_ollama": True}), ohp
    for port in proc.get("ports") or []:
        for ip in ips:
            m = endpoints.get((ip, port))
            if m:
                return m, (ip, port)
    hints = {proc.get("model_arg"), proc.get("served_name")} - {None}
    for m in cfg["models"]:
        names = {m["name"], *(m.get("aliases") or []),
                 (m.get("identity") or {}).get("repo"), status.get(m["name"], {}).get("served_model")}
        if hints & names:
            return m, None
    if "vllm" in (proc.get("exe") or "").lower():
        cands = [m for m in cfg["models"] if node_id in (m.get("hosts") or [])
                 and m.get("engine") == "vllm"]
        if len(cands) == 1:
            return cands[0], None
    ct = (proc.get("ct_name") or "").lower()
    if ct:
        for m in cfg["models"]:
            if m["name"].lower() == ct:
                return m, None
    return None, None


def _aliases(m, endpoint, routes):
    if m and (m.get("ollama_model") or m.get("_ollama")):
        # one ollama port serves every model there; only this model's own names
        return [m["name"], *(m.get("aliases") or [])]
    if endpoint and f"{endpoint[0]}:{endpoint[1]}" in routes:
        return routes[f"{endpoint[0]}:{endpoint[1]}"]
    for hp, names in routes.items():
        if m and m["name"] in names:
            return names
    return [m["name"], *(m.get("aliases") or [])] if m else []


def link_groups(cfg, nodes):
    """Nodes sharing `cluster:` in config can be linked (one model split across
    them, tensor parallel). Linked = a cluster model is loaded on every member
    right now. Sets n["link"] on each member and returns the groups."""
    cluster_models = {m["name"] for m in cfg["models"] if m.get("cluster")}
    by_id = {n["id"]: n for n in nodes}
    groups = {}
    for n in cfg["nodes"]:
        if n.get("cluster"):
            groups.setdefault(n["cluster"], []).append(n["id"])
    out = []
    for gid, members in groups.items():
        if len(members) < 2:
            continue
        loaded = [{b.get("model") for d in by_id[m]["devices"] for b in d["blocks"]}
                  if m in by_id else set() for m in members]
        shared = sorted(set.intersection(*loaded) & cluster_models) if loaded else []
        g = {"id": gid, "nodes": members, "linked": bool(shared), "models": shared,
             "label": " + ".join(by_id[m]["label"] if m in by_id else m for m in members)}
        out.append(g)
        for m in members:
            if m in by_id:
                by_id[m]["link"] = {"group": gid, "linked": g["linked"], "models": shared,
                                    "peers": [p for p in members if p != m]}
    return out


def build_loadout(cfg, state, model_status):
    """model_status: {model name: fleet entry with up/running/gen_tps/...}."""
    now = time.time()
    ips_of = {}
    for ip, nid in node_by_ip(cfg).items():
        ips_of.setdefault(nid, set()).add(ip)
    endpoints = _model_endpoints(cfg)
    routes = (state.get("discovery") or {}).get("routes") or {}
    gpus_state = state.get("gpus") or {}
    nodes = []
    for n in cfg["nodes"]:
        nid = n["id"]
        rep = (gpus_state.get("reports") or {}).get(nid)
        out = {"id": nid, "label": n.get("label", nid), "hw": n.get("hw", ""),
               "cluster": n.get("cluster"), "devices": [], "profile": None,
               "stale": None, "jobs": [j for j in gpus_state.get("jobs") or []
                                        if j.get("node") == nid]}
        if rep:
            out["stale"] = now - rep.get("ts", 0) > STALE_S
            prof = rep.get("profile")
            if prof:
                out["profile"] = {"name": prof.get("profile"),
                                  "auto_return": prof.get("auto_return") or None}
            for g in rep.get("gpus") or []:
                blocks = {}
                for p in rep.get("procs") or []:
                    if p.get("gpu_uuid") != g.get("uuid"):
                        continue
                    m, ep = _match(cfg, nid, ips_of.get(nid, set()), p, endpoints, model_status,
                                   (state.get("ollama") or {}).get(nid))
                    key = m["name"] if m else (p.get("ct_name") or (f"CT {p['ct']}" if p.get("ct") else None)
                                               or p.get("served_name")
                                               or p.get("model_arg") or p.get("exe") or "process")
                    b = blocks.setdefault(key, {"label": key, "model": m["name"] if m else None,
                                                "mem_mib": 0.0, "ct": p.get("ct_name"),
                                                "endpoint": ep, "args": []})
                    b["args"] += [a for a in (p.get("model_arg"), p.get("served_name")) if a]
                    b["mem_mib"] += p.get("mem_mib") or 0
                    b["endpoint"] = b["endpoint"] or ep
                dev_blocks = []
                for b in blocks.values():
                    st = model_status.get(b["model"]) or {}
                    m = next((x for x in cfg["models"] if x["name"] == b["model"]), None) \
                        or ({"name": b["model"], "aliases": []} if b["model"] else None)
                    ep = b.pop("endpoint")
                    b.update({"kind": "model" if m else "process",
                              "up": st.get("up") if m else True,
                              "running": st.get("running"), "gen_tps": st.get("gen_tps"),
                              "aliases": _aliases(m, ep, routes) if m else []})
                    dev_blocks.append(b)
                dev_blocks.sort(key=lambda b: -b["mem_mib"])
                used = g.get("mem_used_mib")
                if used is None:
                    used = sum(b["mem_mib"] for b in dev_blocks)
                out["devices"].append({
                    "name": g.get("name"), "kind": "gpu", "unified": bool(g.get("unified")),
                    "mem_total_mib": g.get("mem_total_mib"), "mem_used_mib": used,
                    "util_pct": g.get("util_pct"), "temp_c": g.get("temp_c"),
                    "power_w": g.get("power_w"), "blocks": dev_blocks})
        o = (state.get("ollama") or {}).get(nid)
        if o and "sizes" in o and not out["devices"]:
            on_gpu = o.get("on_gpu")
            blocks = []
            for name, size in o["sizes"].items():
                m = next((x for x in cfg["models"] if x.get("ollama_model") == name), None)
                st = model_status.get(m["name"]) if m else {}
                blocks.append({"label": m["name"] if m else name, "model": m["name"] if m else None,
                               "mem_mib": size / 2**20, "ct": None, "kind": "model",
                               "up": (st or {}).get("up", True), "running": None, "gen_tps": None,
                               "aliases": [m["name"], *(m.get("aliases") or [])] if m else [name]})
            blocks.sort(key=lambda b: -b["mem_mib"])
            total = n.get("mem_gb")
            out["devices"].append({
                "name": ("Unified memory · ollama on GPU" if on_gpu
                         else "Unified memory · ollama (partly on CPU)" if on_gpu is False
                         else "Unified memory · ollama"),
                "kind": "ram", "unified": True,
                "mem_total_mib": total * 1024 if total else None,
                "mem_used_mib": sum(b["mem_mib"] for b in blocks),
                "util_pct": None, "temp_c": None, "power_w": None, "blocks": blocks})
            out["stale"] = now - o.get("ts", 0) > STALE_S
        nodes.append(out)

    # LiteLLM aliases whose backend does not answer right now.
    up_eps = set()
    for m in cfg["models"]:
        if (model_status.get(m["name"]) or {}).get("up"):
            for k in ("vllm_instance", "base_url", "comfy_url"):
                hp = _hostport(m.get(k))
                if hp:
                    up_eps.add(f"{hp[0]}:{hp[1]}")
    for nid, o in (state.get("ollama") or {}).items():
        if o.get("ts") and now - o["ts"] < STALE_S:
            n = next((x for x in cfg["nodes"] if x["id"] == nid), {})
            hp = _hostport(n.get("ollama_url"))
            if hp:
                up_eps.add(f"{hp[0]}:{hp[1]}")
    down = sorted(name for ep, names in routes.items() if ep not in up_eps for name in names)
    groups = link_groups(cfg, nodes)
    return {"ts": now, "nodes": [x for x in nodes if x["devices"] or x["profile"]],
            "aliases_down": down, "groups": groups,
            "collector": {"ts": gpus_state.get("ts"),
                          "stale": not gpus_state.get("ts") or now - gpus_state["ts"] > STALE_S}}
