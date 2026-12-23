"""Fit planner data: a catalogue of models with their memory footprint per
machine, so combinations can be checked before a swap.

Footprint sources, best first:
  measured  - seen loaded on that machine (recorded from each GPU report)
  config    - `catalog:` entries in config.yaml (mem_gb per node, tok_s, note)
  estimate  - weights on disk (Library inventory) x ESTIMATE_FACTOR
"""
import time

ESTIMATE_FACTOR = 1.2   # weights + KV cache / activations headroom
FIXED_ENGINES = ("vllm", "llama.cpp")   # pre-allocate their memory at start


def record_observations(store, loadout):
    """Store what each loaded model/job uses right now (called per GPU report)."""
    rows = []
    for n in loadout["nodes"]:
        if n.get("stale"):
            continue
        for d in n["devices"]:
            for b in d["blocks"]:
                if b["mem_mib"] < 32:
                    continue          # idle CUDA context, not a footprint
                if b["kind"] != "model" and not b.get("ct"):
                    continue          # unmatched engine process (e.g. mid-swap): not a catalogue item
                tps = None   # speed comes from LiteLLM request timings (store.speeds)
                rows.append((b.get("model") or b["label"], n["id"], b["mem_mib"], tps,
                             b["kind"]))
    if rows:
        store.record_footprints(rows)


def _short(model_id):
    return model_id.split("/")[-1]


def build_fit(cfg, store, loadout):
    now = time.time()
    models = {m["name"]: m for m in cfg["models"]}
    repo_to_model = {}
    for m in cfg["models"]:
        for k in ((m.get("identity") or {}).get("repo"), m.get("ollama_model")):
            if k:
                repo_to_model[k] = m["name"]
    items = {}

    def item(key, label=None, kind="model"):
        if key not in items:
            m = models.get(key)
            items[key] = {
                "key": key, "label": label or key, "kind": kind if not m else "model",
                "model": key if m else None, "engine": (m or {}).get("engine"),
                "cluster_nodes": list(m.get("hosts") or []) if m and m.get("cluster") else None,
                "tok_s": None, "tok_s_source": None, "note": None, "per_node": {},
                "on_disk": [],
            }
        return items[key]

    # 1. measured
    for r in store.footprints():
        it = item(r["model"], kind=r["kind"] or "model")
        # vLLM / llama.cpp reserve a fixed block at start: the latest size is the
        # footprint (a peak would keep restart overlaps). Others grow with load: peak.
        fixed = (models.get(r["model"]) or {}).get("engine") in FIXED_ENGINES
        it["per_node"][r["node"]] = {"mem_mib": r["mem_mib"] if fixed else (r.get("peak_mib") or r["mem_mib"]),
                                     "current_mib": r["mem_mib"], "source": "measured",
                                     "last_seen": r["last_seen"]}

    # 2. config catalog
    for c in cfg.get("catalog") or []:
        it = item(c["name"])
        for node, gbv in (c.get("mem_gb") or {}).items():
            it["per_node"].setdefault(node, {"mem_mib": gbv * 1024, "source": "config"})
        if c.get("tok_s") and not it["tok_s"]:
            it["tok_s"], it["tok_s_source"] = c["tok_s"], "config"
        it["note"] = c.get("note") or it["note"]
        if c.get("label"):
            it["label"] = c["label"]

    # measured speed from LiteLLM request timings beats config seeds
    for name, (tps, how) in store.speeds().items():
        if name in items or name in models:
            it = item(name)
            it["tok_s"], it["tok_s_source"] = tps, how

    # 3. library (on disk) -> estimate. Weights present on every node of a
    #    cluster (e.g. two Sparks) are assumed split across it (tensor parallel).
    cluster_of = {n["id"]: n.get("cluster") for n in cfg["nodes"]}
    lib = store.get_library()
    where = {}
    for r in lib:
        where.setdefault(r["model_id"], set()).add(r["node"])
    for r in lib:
        key = repo_to_model.get(r["model_id"], r["model_id"])
        it = item(key, label=key if key in models else _short(r["model_id"]))
        it["on_disk"].append(r["node"])
        cl = cluster_of.get(r["node"])
        members = {n for n, c in cluster_of.items() if cl and c == cl}
        split = len(members) if members and members <= where[r["model_id"]] else 1
        if split > 1 and not it["cluster_nodes"]:
            it["cluster_nodes"] = sorted(members)
        if r.get("size_bytes"):
            est = r["size_bytes"] / 2**20 * ESTIMATE_FACTOR / split
            it["per_node"].setdefault(r["node"], {"mem_mib": est, "source": "estimate"})
        if not it["engine"]:
            it["engine"] = "ollama" if r.get("source") == "ollama" else "vllm"
        if r.get("size_bytes"):
            it["weights_mib"] = max(it.get("weights_mib") or 0, r["size_bytes"] / 2**20)
        it["params"] = it.get("params") or r.get("params")
        it["quant"] = it.get("quant") or r.get("quant")

    # configured models never seen and not on disk still get a row
    for m in cfg["models"]:
        if not m.get("hidden"):
            item(m["name"])

    rank = {"measured": 0, "config": 1, "estimate": 2}
    for it in items.values():
        best = sorted(it["per_node"].values(), key=lambda v: (rank[v["source"]], -v["mem_mib"]))
        it["default_mem_mib"] = best[0]["mem_mib"] if best else None
        it["default_source"] = best[0]["source"] if best else None

    nodes = []
    for n in loadout["nodes"]:
        if not n["devices"]:
            continue
        d = n["devices"][0]
        nodes.append({"id": n["id"], "label": n["label"], "hw": n["hw"],
                      "device": d["name"], "unified": d.get("unified"),
                      "total_mib": d.get("mem_total_mib"),
                      "profile": (n.get("profile") or {}).get("name"),
                      "current": [b.get("model") or b["label"] for b in d["blocks"]
                                  if b["mem_mib"] >= 32]})
    order = {"model": 0, "process": 1}
    out = sorted(items.values(), key=lambda i: (order.get(i["kind"], 2),
                                                 -(i["default_mem_mib"] or 0)))
    return {"ts": now, "nodes": nodes, "items": out, "groups": loadout.get("groups") or []}
