"""Public model facts from Hugging Face (public repos only; no token sent).

Once a day, for each repo id FleetStat knows (HF caches, config identity.repo),
reads https://huggingface.co/api/models/<repo>: base model, license, downloads,
likes, and benchmark results: the card's `model-index`, else the README's
benchmark tables (markdown or HTML), taking only the column named after the
model itself. When a repo has no results of its own, its base model's are used
and marked `via_base`.
"""
import asyncio
import html
import logging
import re
import time

import httpx

log = logging.getLogger("fleet-stat")
API = "https://huggingface.co/api/models/"
REFRESH_S = 24 * 3600


def _results(info):
    out = []
    for entry in info.get("model-index") or (info.get("cardData") or {}).get("model-index") or []:
        for r in entry.get("results") or []:
            ds = r.get("dataset") or {}
            src = r.get("source") or {}
            for m in r.get("metrics") or []:
                try:
                    v = float(m.get("value"))
                except (TypeError, ValueError):
                    continue
                out.append({"suite": ds.get("name") or ds.get("type") or (r.get("task") or {}).get("name"),
                            "metric": m.get("name") or m.get("type"), "score": v,
                            "url": src.get("url"), "notes": src.get("name")})
    return out


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _cell_text(c):
    m = re.search(r'class="benchmark-name"[^>]*>(.*?)</div>', c, re.S)
    t = m.group(1) if m else c
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", html.unescape(t).replace("**", "")).strip()


def _tables(md):
    """-> [(header cells, [row cells])] from markdown pipe tables and HTML tables."""
    out, block = [], []
    for line in md.splitlines() + [""]:
        if line.strip().startswith("|"):
            block.append([c.strip() for c in line.strip().strip("|").split("|")])
            continue
        if len(block) >= 3 and set("".join(block[1])) <= set("-: "):
            out.append((block[0], block[2:]))
        block = []
    for t in re.findall(r"<table.*?</table>", md, re.S | re.I):
        rows = [re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", r, re.S | re.I)
                for r in re.findall(r"<tr.*?</tr>", t, re.S | re.I)]
        rows = [r for r in rows if r]
        if len(rows) >= 2:
            out.append((rows[0], rows[1:]))
    return [([_cell_text(c) for c in h], [[_cell_text(c) for c in r] for r in rows]) for h, rows in out]


def _readme_results(md, repo):
    """Scores from the README column whose header names this model."""
    want = _norm(repo.split("/")[-1])
    res = []
    for header, rows in _tables(md):
        col = next((i for i, h in enumerate(header) if i > 0 and _norm(h) and
                    (_norm(h) == want or (len(_norm(h)) >= 8 and want.startswith(_norm(h))))), None)
        if col is None:
            continue
        for r in rows:
            if len(r) <= col or not r[0]:
                continue
            m = re.match(r"^\s*(-?\d+(?:\.\d+)?)", r[col].replace("%", ""))
            if m:
                res.append({"suite": r[0].replace("†", "").strip(), "metric": "score",
                            "score": float(m.group(1)), "notes": f"model card ({header[col]})",
                            "url": f"https://huggingface.co/{repo}"})
    return res


def _meta(info):
    cd = info.get("cardData") or {}
    base = cd.get("base_model")
    if isinstance(base, list):
        base = base[0] if base else None
    return {"base_model": base, "license": cd.get("license"), "downloads": info.get("downloads"),
            "likes": info.get("likes"), "pipeline": info.get("pipeline_tag"),
            "gated": info.get("gated"), "created": info.get("createdAt"),
            "url": "https://huggingface.co/" + info.get("id", "")}


async def fetch(client, repo):
    r = await client.get(API + repo, timeout=15)
    if r.status_code != 200:
        return None
    return r.json()


async def readme(client, repo):
    r = await client.get(f"https://huggingface.co/{repo}/raw/main/README.md", timeout=20)
    return r.text if r.status_code == 200 else ""


async def results_for(client, repo, info):
    res = _results(info)
    if not res:
        res = _readme_results(await readme(client, repo), repo)
    return res


async def refresh(store, repos):
    async with httpx.AsyncClient(headers={"User-Agent": "fleet-stat"}) as client:
        for repo in repos:
            if "/" not in repo:
                continue
            try:
                info = await fetch(client, repo)
                if not info:
                    store.set_hf(repo, {"missing": True}, [])
                    continue
                meta = _meta(info)
                results = await results_for(client, repo, info)
                if not results and meta["base_model"]:
                    base = await fetch(client, meta["base_model"])
                    if base:
                        results = [{**x, "via_base": meta["base_model"]}
                                   for x in await results_for(client, meta["base_model"], base)]
                store.set_hf(repo, meta, results)
            except Exception as e:
                log.warning("hf fetch %s failed: %s", repo, e)
            await asyncio.sleep(1)          # be polite


async def run(store, repos_fn):
    await asyncio.sleep(60)
    while True:
        try:
            stale = [r for r in repos_fn() if time.time() - store.hf_age(r) > REFRESH_S]
            if stale:
                await refresh(store, stale)
        except Exception as e:
            log.warning("hf refresh failed: %s", e)
        await asyncio.sleep(3600)
