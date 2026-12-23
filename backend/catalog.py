"""Models catalogue: one row per model, joining everything FleetStat knows.

  where it is on disk      Library inventory (collect-library.py, ollama poller)
  where it runs / its size Loadout blocks + Fit footprints
  how much it is used      LiteLLM request log, attributed by the backend that
                           actually answered (not the alias the client called,
                           since aliases get re-pointed when models are swapped)
  how fast                 LiteLLM request timings (store.speeds)
  how good                 our evals (POST /api/evals) + public benchmarks
                           (Hugging Face model-index, see hf.py)

Backends that answered in the past but are no longer routed by LiteLLM and not
on any disk show up as "retired", so old usage is never credited to a new model.
"""
import re
import time


# Category of a benchmark / eval, by keyword (first match wins).
CATEGORIES = [
    ("Safety & refusals", r"refus|drift|harmless|unanswerable|steerab"),
    ("Coding", r"swe|terminal|code|repo|livecode|codeforces|ojbench|fullstack|dsbench|cybergym|vision2web"),
    ("Agents & tool use", r"osworld|webarena|android|tool|tau\d|claw|mcp|bfcl|browsecomp|widesearch|planning|agent|automation|cowork|jobbench|recreation|screenspot|vita|skillsbench|webbench|seal"),
    ("Instruction following", r"ifbench|ifeval|multichallenge|maxife"),
    ("Vision & documents", r"mmmu|mmbench|mmstar|ocr|docbench|doc|ai2d|charxiv|realworldqa|erqa|video|mvbench|mlvu|lvbench|vision|hallusion|countbench|refcoco|spatial|odinw|v\*|zerobench|vqa|slake|medxpert|nuscene|hypersim|sunrgbd|lingoqa|dynamath|mathvista|mmvu|vlms|tir-bench|mbct|hpct|vct"),
    ("Reasoning & math", r"gpqa|hle|aime|hmmt|imo|math|reasoning"),
    ("Knowledge & language", r"mmlu|c-eval|include|multilingual|wmt|nova|piqa|longbench|lcr|squad"),
    ("Speed", r"throughput|speed|tok/s"),
    ("Course notes", r"lesson|notes|transcri|course"),
]


def categorize(suite, metric=None, unit=None):
    text = " ".join(x for x in (suite, metric, unit) if x).lower()
    if (unit or "").lower() in ("tok/s", "tokens/s") or "speed" in (metric or "").lower():
        return "Speed"
    for name, pat in CATEGORIES:
        if re.search(pat, text):
            return name
    return "Other"


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def strip_provider(backend):
    """'hosted_vllm/qwen3.8-27b' -> 'qwen3.8-27b'; 'openai/org/name' -> 'org/name'."""
    if not backend:
        return backend
    head, _, rest = backend.partition("/")
    if rest and head in ("openai", "hosted_vllm", "ollama", "ollama_chat", "vllm",
                         "huggingface", "llamacpp", "text-completion-openai"):
        return rest
    return backend


class Entities:
    def __init__(self):
        self.rows, self.by_key = {}, {}

    def get(self, key):
        return self.rows.get(key)

    def add(self, key, **kw):
        if key not in self.rows:
            self.rows[key] = {"key": key, "name": key, "kind": "disk", "aliases": [],
                              "keys": set(), "disk": [], "running": [], "footprint": {},
                              "engine": None, "identity": None, "up": None,
                              "usage": None, "evals": [], "public": [], "hf": None,
                              "tok_s": None, "tok_s_source": None}
        self.rows[key].update({k: v for k, v in kw.items() if v is not None})
        self.link(key, key)
        return self.rows[key]

    def link(self, key, *names):
        for n in names:
            if n:
                k = norm(n)
                if k:
                    self.by_key.setdefault(k, key)
                    self.rows[key]["keys"].add(k)

    def find(self, name):
        return self.by_key.get(norm(name)) if name else None


def build_catalog(cfg, store, state, loadout, fit, routes_backends):
    """routes_backends: {litellm model_name: [backend model strings]} (current routing)."""
    E = Entities()
    status = {}
    for n in loadout["nodes"]:
        for d in n["devices"]:
            for b in d["blocks"]:
                if b.get("model"):
                    status.setdefault(b["model"], {"nodes": set(), "args": []})
                    status[b["model"]]["nodes"].add(n["id"])
                    status[b["model"]]["args"].extend((n["id"], a) for a in b.get("args") or [])

    # 1. models the fleet serves (config + discovered)
    disc = (state.get("discovery") or {}).get("models") or {}
    for m in cfg["models"]:
        ident = m.get("identity") or {}
        e = E.add(m["name"], name=m["name"], kind="served", engine=m.get("engine"),
                  identity=ident or None, aliases=list(m.get("aliases") or []),
                  hosts=list(m.get("hosts") or []), ctx=m.get("ctx"))
        d = disc.get(m["name"]) or {}
        om = m.get("ollama_model")
        E.link(m["name"], *(m.get("aliases") or []), ident.get("repo"), om,
               om.removesuffix(":latest") if om else None, d.get("served_model"), d.get("served_id"))
        for be in routes_backends.get(m["name"], []):
            E.link(m["name"], be, strip_provider(be))
        for a in m.get("aliases") or []:
            for be in routes_backends.get(a, []):
                E.link(m["name"], be, strip_provider(be))
    for c in cfg.get("catalog") or []:
        if E.get(c["name"]):
            E.link(c["name"], c.get("repo"), *(c.get("library_ids") or []))

    # live status from the fleet view
    for f in fit.get("items") or []:
        e = E.get(f["key"])
        if e:
            e["footprint"] = {k: v["mem_mib"] for k, v in f["per_node"].items() if v["source"] == "measured"}
            e["tok_s"], e["tok_s_source"] = f.get("tok_s"), f.get("tok_s_source")
    prom_models = (state.get("prom") or {}).get("models") or {}
    for name, e in E.rows.items():
        pm = prom_models.get(name) or {}
        e["up"] = pm.get("up")
        for k in (pm.get("served_model"),):
            E.link(name, k)
        e["running"] = sorted((status.get(name) or {}).get("nodes") or [])

    # 2. disk inventory: link to a served model, else one entity per weights id
    for r in store.get_library():
        key = E.find(r["model_id"])
        if not key:
            # a running process loads files from this path -> that model
            for name, st in status.items():
                if any(node == r["node"] and r.get("path") and str(arg).startswith(r["path"])
                       for node, arg in st["args"]):
                    key = name
                    E.link(name, r["model_id"])
                    break
        if not key and r["source"] == "comfy":
            key = next((k for k, e in E.rows.items() if e.get("engine") == "comfyui"
                        and r["node"] in (e.get("hosts") or [])), None)
        if not key:
            key = r["model_id"]
            E.add(key, name=r["model_id"], kind="disk",
                  engine={"ollama": "ollama", "comfy": "comfyui"}.get(r["source"]))
        E.rows[key]["disk"].append({"node": r["node"], "id": r["model_id"], "path": r.get("path"),
                                    "source": r["source"], "size_bytes": r.get("size_bytes"),
                                    "quant": r.get("quant"), "params": r.get("params"),
                                    "mtime": r.get("mtime"), "status": r.get("status"),
                                    "notes": r.get("notes")})

    # 3. usage, attributed by backend
    now = time.time()
    for u in store.usage_by_backend():
        be, group = u["model"] or "", u["model_group"] or ""
        if not be and not group:
            continue
        key = E.find(be) or E.find(strip_provider(be))
        if not key and (not be or be == group):
            key = E.find(group)          # failed / unrouted calls carry only the alias
            for cur in routes_backends.get(group, []):   # an alias LiteLLM still routes
                key = key or E.find(cur) or E.find(strip_provider(cur))
        if not key and (be in routes_backends.get(group, []) or (be in ("", group) and group in routes_backends)):
            # this exact backend is still routed by LiteLLM, but nothing serves it now
            key = "routed:" + group
            E.add(key, name=group, kind="routed")
            for cur in routes_backends[group]:
                E.link(key, cur, strip_provider(cur))
        if not key:
            label = strip_provider(be) or group or "unknown"
            key = "retired:" + label
            E.add(key, name=label, kind="retired")
            E.rows[key]["aliases"] = sorted(set(E.rows[key]["aliases"]) | ({group} if group else set()))
        acc = E.rows[key]["usage"] or {"out_24h": 0, "out_7d": 0, "out_30d": 0, "out_all": 0,
                                       "in_all": 0, "requests_30d": 0, "requests_all": 0,
                                       "last_used": None, "first_used": None, "harnesses": {}}
        for k in ("out_24h", "out_7d", "out_30d", "out_all", "in_all", "requests_30d", "requests_all"):
            acc[k] += u[k] or 0
        acc["last_used"] = max(filter(None, [acc["last_used"], u["last_used"]]), default=None)
        acc["first_used"] = min(filter(None, [acc["first_used"], u["first_used"]]), default=None)
        for h, n in (u.get("harnesses") or {}).items():
            acc["harnesses"][h] = acc["harnesses"].get(h, 0) + n
        E.rows[key]["usage"] = acc

    # 4. evals (ours + public)
    for ev in store.get_evals():
        key = E.find(ev["model"])
        if not key:
            for d in [ev.get("repo")]:
                key = key or E.find(d)
        if not key:
            continue
        ev["category"] = ev.get("category") or categorize(ev.get("suite"), ev.get("metric"), ev.get("unit"))
        (E.rows[key]["public"] if ev["source"] == "public" else E.rows[key]["evals"]).append(ev)
    hf = store.hf_meta()
    for e in E.rows.values():
        repos = [d["id"] for d in e["disk"] if d["source"] == "hf-cache"]
        if (e.get("identity") or {}).get("repo") and "/" in e["identity"]["repo"]:
            repos.insert(0, e["identity"]["repo"])
        for r in repos:
            if r in hf:
                e["hf"] = {**hf[r], "repo": r}
                break

    out = []
    for e in E.rows.values():
        e.pop("keys", None)
        per_node = {}
        for d in e["disk"]:
            per_node[d["node"]] = per_node.get(d["node"], 0) + (d["size_bytes"] or 0)
        e["disk_bytes"] = max(per_node.values(), default=0)   # one copy, not the sum of replicas
        e["disk_nodes"] = sorted({d["node"] for d in e["disk"]})
        if e["kind"] == "served" and not e["up"] and not e["running"] and not e["disk"] \
                and not (e["usage"] or {}).get("requests_all"):
            continue
        out.append(e)
    out.sort(key=lambda e: (-((e["usage"] or {}).get("out_30d") or 0), e["kind"] == "retired", e["name"].lower()))
    return {"ts": now, "models": out, "repos": sorted({r for e in out for r in
            ([d["id"] for d in e["disk"] if d["source"] == "hf-cache"] +
             ([e["identity"]["repo"]] if (e.get("identity") or {}).get("repo", "").count("/") == 1 else []))})}
