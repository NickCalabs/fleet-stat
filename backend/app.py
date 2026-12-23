import asyncio
import hmac
import json
import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import Body, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .config import load_config
from .events import LEVELS, Detector, normalize_ingest
from .pollers import start_pollers, state
from .catalog import build_catalog
from .fit import build_fit, record_observations
from . import hf as hf_mod
from .profiles import build_profiles, slug
from .loadout import build_loadout
from .sessions import build_sessions
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
log = logging.getLogger("fleet-stat")

cfg = load_config()
store = Store(os.environ.get("FC_DB", "/data/fleet.db"))

# range -> bucket size (seconds)
def _bucket_for(hours):
    if hours <= 6:
        return 900
    if hours <= 24:
        return 3600
    if hours <= 168:
        return 21600
    return 86400


@asynccontextmanager
async def lifespan(app):
    try:   # last GPU snapshot, so a restart does not blank the Loadout tab
        state["gpus"] = json.loads(store.get_meta("gpus_snapshot") or "null") or state["gpus"]
    except ValueError:
        pass
    tasks = start_pollers(cfg, store)
    tasks.append(asyncio.create_task(Detector(cfg, store).run()))
    tasks.append(asyncio.create_task(hf_mod.run(store, lambda: _catalog()["repos"])))
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="Fleet Stat", lifespan=lifespan)


@app.get("/api/config")
def api_config():
    return {
        "harnesses": [
            {"id": h["id"], "label": h.get("label", h["id"])} for h in cfg["harnesses"]
        ],
        "models": [
            {"name": m["name"], "ctx": m.get("ctx"), "hosts": m.get("hosts", []),
             "cluster": bool(m.get("cluster")), "hidden": bool(m.get("hidden"))}
            for m in cfg["models"]
        ],
        "nodes": [{"id": n["id"], "label": n["label"]} for n in cfg["nodes"]],
        "langfuse_enabled": bool(cfg["sources"].get("langfuse", {}).get("enabled")),
    }


def _fleet_model(m, prom):
    out = {**prom["models"][m["name"]], "identity": m.get("identity")}
    if m.get("engine") == "comfyui":
        c = state["comfy"].get(m["name"]) or {}
        out.update({
            "up": c.get("up", False), "running": c.get("running"),
            "waiting": c.get("pending"), "served_model": c.get("current_model"),
            "comfy": {k: c.get(k) for k in ("vram_total", "vram_free", "version")},
        })
    om = m.get("ollama_model")
    if m.get("engine") == "ollama" and om:
        loaded = []
        for h in m.get("hosts", []):
            loaded.extend(state["ollama"].get(h, {}).get("loaded") or [])
        out["ollama_loaded"] = om in loaded
        out["served_model"] = om
    return out


@app.get("/api/fleet")
def api_fleet():
    prom = state["prom"]
    litellm = state["litellm"]
    owui = state["owui"]
    now = time.time()
    return {
        "ts": now,
        "nodes": [prom["nodes"].get(n["id"], {"id": n["id"], "label": n["label"],
                                              "hw": n.get("hw", ""), "up": None})
                  for n in cfg["nodes"]],
        "models": [_fleet_model(m, prom) for m in cfg["models"]
                   if prom["models"].get(m["name"])],
        "sources": {
            "prometheus": {"up": bool(prom["ts"]) and now - prom["ts"] < 60,
                           "error": prom.get("error")},
            "litellm": {"up": litellm.get("up", False), "error": litellm.get("error")},
            "openwebui": {"up": (bool(owui["ts"]) and now - owui["ts"] < 120)
                                if owui.get("enabled") else None,
                          "error": owui.get("error")},
            "langfuse": {"enabled": bool(cfg["sources"].get("langfuse", {}).get("enabled"))},
        },
    }


@app.get("/api/sessions")
def api_sessions(hours: float = Query(default=None, ge=0.1, le=336)):
    hours = hours or cfg["sessions"]["window_hours_default"]
    return {"window_hours": hours, "sessions": build_sessions(cfg, store, hours)}


@app.get("/api/usage")
def api_usage(hours: int = Query(default=24, ge=1, le=2160),
              group: str = Query(default="harness", pattern="^(harness|model)$")):
    now = time.time()
    bucket = _bucket_for(hours)
    since = (int(now) // bucket) * bucket - hours * 3600
    rows = store.usage(since, bucket, group)
    buckets = list(range(int(since), int(now) + bucket, bucket))
    series_keys = []
    if group == "harness":
        series_keys = [h["id"] for h in cfg["harnesses"]] + ["other"]
    else:
        series_keys = [m["name"] for m in cfg["models"] if not m.get("hidden")]
    idx = {b: i for i, b in enumerate(buckets)}
    series = {}
    for r in rows:
        g = r["grp"]
        if g not in series_keys:
            series_keys.append(g)
        s = series.setdefault(g, {
            "key": g,
            "tokens": [0] * len(buckets), "prompt": [0] * len(buckets),
            "completion": [0] * len(buckets), "requests": [0] * len(buckets),
            "latency": [None] * len(buckets),
        })
        i = idx.get(int(r["bucket"]))
        if i is None:
            continue
        s["tokens"][i] = r["total_tokens"]
        s["prompt"][i] = r["prompt_tokens"]
        s["completion"][i] = r["completion_tokens"]
        s["requests"][i] = r["requests"]
        s["latency"][i] = r["avg_latency_s"]
    ordered = [series[k] for k in series_keys if k in series]
    return {
        "group": group, "hours": hours, "bucket_s": bucket, "buckets": buckets,
        "series": ordered,
        "totals": store.totals(since, group),
    }


def _norm(s):
    return "".join(c for c in (s or "").lower() if c.isalnum())


@app.get("/api/library")
def api_library():
    inv = store.get_library()
    prom = state["prom"]
    # what each node is serving right now
    loaded_by_node = {}
    for m in prom.get("models", {}).values():
        served = m.get("served_model")
        if m.get("up") and served:
            for h in m.get("hosts", []):
                loaded_by_node.setdefault(h, []).append(served)
    for node_id, o in state["ollama"].items():
        loaded_by_node.setdefault(node_id, []).extend(o.get("loaded") or [])

    nodes = {}
    for r in inv:
        served = loaded_by_node.get(r["node"], [])
        nr, loaded = _norm(r["model_id"]), False
        for s in served:
            ns = _norm(s)
            if ns and (ns in nr or nr in ns):
                loaded = True
        entry = nodes.setdefault(r["node"], {"id": r["node"], "models": [],
                                             "disk_bytes": 0})
        entry["models"].append({**r, "loaded": loaded})
        entry["disk_bytes"] += r.get("size_bytes") or 0
    labels = {n["id"]: n["label"] for n in cfg["nodes"]}
    out = [{**v, "label": labels.get(k, k)} for k, v in nodes.items()]
    order = {n["id"]: i for i, n in enumerate(cfg["nodes"])}
    out.sort(key=lambda n: order.get(n["id"], 99))
    return {"nodes": out}


@app.post("/api/library/tag")
def api_library_tag(payload: dict = Body(...)):
    store.set_tag(payload["node"], payload["model_id"],
                  payload.get("status") or "untested", payload.get("notes") or "")
    return {"ok": True}


@app.post("/api/library/inventory")
def api_library_inventory(payload: dict = Body(...)):
    rows = payload.get("models") or []
    store.replace_inventory(payload["node"], payload.get("source") or "hf-cache", rows)
    return {"ok": True, "count": len(rows)}


def _bearer(authorization):
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def _levels_from(min_level):
    if not min_level:
        return None
    return list(LEVELS[LEVELS.index(min_level):])


@app.get("/api/events")
def api_events(after: int = Query(default=0, ge=0),
               hours: float = Query(default=24, gt=0, le=24 * 30),
               limit: int = Query(default=200, ge=1, le=1000),
               level: str = Query(default=None, pattern="^(info|warn|error)$"),
               node: str = Query(default=None, max_length=64)):
    """Newest first. `cursor` = highest seq seen; pass it back as `after`."""
    rows = store.get_events(after_seq=after, since_ts=time.time() - hours * 3600,
                            limit=limit, levels=_levels_from(level), node=node)
    return {"cursor": max([r["seq"] for r in rows] + [after or store.max_event_seq()]),
            "events": rows}


@app.get("/api/events/stream")
async def api_events_stream(request: Request,
                            after: int = Query(default=None, ge=0),
                            level: str = Query(default=None,
                                               pattern="^(info|warn|error)$")):
    """Server-sent events: one `event` message per new row, oldest first."""
    cursor = store.max_event_seq() if after is None else after
    levels = _levels_from(level)

    async def gen():
        nonlocal cursor
        yield "retry: 5000\n\n"
        last_beat = time.time()
        while not await request.is_disconnected():
            rows = store.get_events(after_seq=cursor, limit=500, levels=levels)
            for r in reversed(rows):
                cursor = max(cursor, r["seq"])
                yield f"id: {r['seq']}\nevent: event\ndata: {json.dumps(r)}\n\n"
            if time.time() - last_beat > 20:
                yield ": keepalive\n\n"
                last_beat = time.time()
            await asyncio.sleep(2)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.post("/api/events/ingest")
def api_events_ingest(payload: dict = Body(...),
                      authorization: str = Header(default=None)):
    want = (cfg.get("events") or {}).get("ingest_token")
    if want and not hmac.compare_digest(_bearer(authorization) or "", want):
        raise HTTPException(401, "bad ingest token")
    events = normalize_ingest(payload)
    return {"ok": True, "received": len(events), "inserted": store.add_events(events)}


@app.post("/api/gpus/ingest")
def api_gpus_ingest(payload: dict = Body(...),
                    authorization: str = Header(default=None)):
    """Per-process GPU snapshot from clients/collector/collect-gpus.py."""
    want = (cfg.get("events") or {}).get("ingest_token")
    if want and not hmac.compare_digest(_bearer(authorization) or "", want):
        raise HTTPException(401, "bad ingest token")
    known = {n["id"] for n in cfg["nodes"]}
    reports = {r["node"]: r for r in payload.get("reports") or []
               if r.get("node") in known and r.get("ok")}
    state["gpus"] = {"ts": time.time(),
                     "reports": {**state["gpus"].get("reports", {}), **reports},
                     "jobs": [j for j in payload.get("jobs") or [] if j.get("node") in known]}
    store.set_meta("gpus_snapshot", json.dumps(state["gpus"]))
    try:
        if state["discovery"].get("ts"):   # models known; else blocks are unmatched
            record_observations(store, _loadout())
    except Exception as e:
        log.warning("footprint record failed: %s", e)
    return {"ok": True, "nodes": sorted(reports)}


def _loadout():
    prom = state["prom"]
    status = {m["name"]: _fleet_model(m, prom) for m in cfg["models"]
              if prom["models"].get(m["name"])}
    return build_loadout(cfg, state, status)


@app.get("/api/loadout")
def api_loadout():
    return _loadout()


@app.get("/api/fit")
def api_fit():
    return build_fit(cfg, store, _loadout())


def _catalog():
    lo = _loadout()
    return build_catalog(cfg, store, state, lo, build_fit(cfg, store, lo),
                         (state.get("discovery") or {}).get("backends") or {})


@app.get("/api/models")
def api_models():
    """One row per model: disk, placement, usage, speed, our evals, public benchmarks."""
    return _catalog()


EVAL_FIELDS = ("model", "repo", "suite", "metric", "score", "unit", "higher_better", "n",
               "run_by", "notes", "url", "ts", "category")


@app.post("/api/evals")
def api_evals_post(payload: dict = Body(...), authorization: str = Header(default=None)):
    """Eval results from any harness/agent. Body: one result or {"results": [...]}.
    Each: model (FleetStat/LiteLLM name, alias, or HF repo), suite, metric, score;
    optional unit, higher_better (default true), n, run_by, notes, url, ts, and
    category (task type, e.g. "Coding", "Course notes"; guessed from the suite if absent)."""
    want = (cfg.get("events") or {}).get("ingest_token")
    if want and not hmac.compare_digest(_bearer(authorization) or "", want):
        raise HTTPException(401, "bad ingest token")
    items = payload.get("results") if isinstance(payload.get("results"), list) else [payload]
    rows = []
    for it in items:
        if not it.get("model") or not it.get("suite") or it.get("score") is None:
            raise HTTPException(400, "each result needs model, suite and score")
        r = {k: it.get(k) for k in EVAL_FIELDS}
        r["score"] = float(r["score"])
        r["ts"] = float(r["ts"] or time.time())
        r["higher_better"] = 0 if it.get("higher_better") is False else 1
        r["metric"] = r["metric"] or "score"
        r["source"], r["via_base"] = "fleet", None
        rows.append(r)
    return {"ok": True, "inserted": store.add_evals(rows)}


@app.get("/api/evals")
def api_evals_get(model: str = Query(default=None)):
    return {"evals": [e for e in store.get_evals(model) if e["source"] == "fleet"]}


@app.delete("/api/evals")
def api_evals_delete(payload: dict = Body(...), authorization: str = Header(default=None)):
    want = (cfg.get("events") or {}).get("ingest_token")
    if want and not hmac.compare_digest(_bearer(authorization) or "", want):
        raise HTTPException(401, "bad ingest token")
    return {"ok": True, "deleted": store.delete_evals([int(i) for i in payload.get("ids") or []])}


@app.get("/api/profiles")
def api_profiles():
    """Named fleet loadouts and which one matches what is loaded now. Read-only
    with respect to the fleet: nothing here starts or stops a model."""
    return build_profiles(cfg, store, build_fit(cfg, store, _loadout()))


@app.post("/api/profiles")
def api_profiles_save(payload: dict = Body(...)):
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name required")
    slots = {str(k): [str(x) for x in v] for k, v in (payload.get("slots") or {}).items()}
    modes = {str(k): v for k, v in (payload.get("modes") or {}).items()
             if v in ("linked", "unlinked")}
    pid = payload.get("id") or slug(name)
    if pid.startswith("cfg-"):
        raise HTTPException(400, "config profiles are read-only; save under a new name")
    store.save_profile(pid, name, payload.get("note") or "", slots, modes)
    return {"ok": True, "id": pid}


@app.delete("/api/profiles/{pid}")
def api_profiles_delete(pid: str):
    return {"ok": True, "deleted": store.delete_profile(pid)}


@app.post("/api/sessions/report")
def api_sessions_report(payload: dict = Body(...),
                        authorization: str = Header(default=None)):
    """A harness reports its own session identity (title, id).

    Body is one report or {"reports": [...]}. Each report: session_id, event
    (start|stop|ping), optional title, model, ts, and request_ids — the
    LiteLLM/OpenAI response ids it received, which link requests exactly.
    Auth: the harness's `report_token`; the token decides which harness this is.
    """
    tok = _bearer(authorization) or ""
    harness = next((h["id"] for h in cfg["harnesses"]
                    if h.get("report_token")
                    and hmac.compare_digest(tok, h["report_token"])), None)
    if not harness:
        raise HTTPException(401, "unknown report token")
    reports = payload.get("reports") if "reports" in payload else [payload]
    if not isinstance(reports, list) or len(reports) > 500:
        raise HTTPException(422, "reports must be a list of at most 500")
    now = time.time()
    n_ids = 0
    for rep in reports:
        sid = str(rep.get("session_id") or "")[:128]
        event = rep.get("event") or "ping"
        if not sid or event not in ("start", "stop", "ping"):
            raise HTTPException(422, "need session_id and event in start|stop|ping")
        try:
            ts = float(rep.get("ts") or now)
        except (TypeError, ValueError):
            ts = now
        if ts > now + 300 or ts < now - 14 * 86400:
            ts = now   # implausible client clock; trust arrival time instead
        title = (str(rep["title"]).strip()[:200] or None) if rep.get("title") else None
        model = str(rep["model"])[:128] if rep.get("model") else None
        store.add_session_report(harness, sid, event, ts, title, model)
        ids = [str(i)[:128] for i in (rep.get("request_ids") or [])[:5000] if i]
        if ids:
            store.map_requests(harness, sid, ids, ts)
            n_ids += len(ids)
    return {"ok": True, "harness": harness, "reports": len(reports), "request_ids": n_ids}


@app.get("/healthz")
def healthz():
    return {"ok": True}


static_dir = os.path.join(os.path.dirname(__file__), "..", "static")
if os.path.isdir(static_dir):
    app.mount("/assets", StaticFiles(directory=os.path.join(static_dir, "assets")), name="assets")

    @app.get("/{path:path}")
    def spa(path: str):
        full = os.path.join(static_dir, path)
        if path and os.path.isfile(full):
            return FileResponse(full)
        return FileResponse(os.path.join(static_dir, "index.html"))
