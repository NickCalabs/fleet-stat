# Fleet Stat

One pane of glass for a self-hosted LLM fleet. If you run models on your own
GPUs behind a [LiteLLM](https://github.com/BerriAI/litellm) proxy and scrape
your boxes with Prometheus, Fleet Stat unifies what Grafana can't: it knows
your **topology** — which model runs on which machine, each model's context
ceiling, which hosts form a tensor-parallel cluster, and which API key or IP
belongs to which client ("harness").

![Fleet view — demo data](docs/screenshot-fleet.png)


Three views, one container:

- **Fleet** — every model (up/down, in-flight requests, live tok/s, KV-cache
  fill, serving host or cluster) and every node (CPU/RAM/load/uptime, GPU
  util/VRAM/temp/power, heat warnings).
- **Sessions** — every conversation across all harnesses, live, with a
  **context-fill bar** against that model's ceiling. Open WebUI chats get
  their titles and users attached.
- **Usage** — tokens, requests, and latency over time, grouped by harness or
  by model, with a totals table.
- **Library** — a model registry per node: what is on disk (size, params,
  quant), what is loaded right now, with keep/testing/prune status tags and
  notes. Ollama nodes are inventoried automatically over HTTP; for HF-hub
  caches, run `clients/collector/collect-hf-cache.sh` from a box with SSH
  access to your GPU nodes (cron it) — it POSTs inventories to
  `/api/library/inventory`, so SSH keys never enter the container.
- **Events** — a curated, live feed of what changed across the fleet: models
  going up/down or switching weights, ollama loads/unloads, ComfyUI jobs, GPU
  heat crossings, data-source failures, and bursts of failed LiteLLM requests
  (detected in-process), plus engine/kernel log lines worth seeing (vLLM
  errors and restarts, OOM kills, Xid faults) pushed by
  `clients/collector/collect-logs.py`. Not a log viewer: access logs and
  throughput chatter are dropped, secrets are redacted at ingest.

## How it works

A FastAPI backend polls three sources and serves a React dashboard:

| Source | What it provides | How |
|---|---|---|
| Prometheus | node + GPU health, vLLM live metrics | instant queries every 10s (`node_exporter`, `nvidia_gpu_exporter`, vLLM `/metrics`, optional ollama exporter) |
| LiteLLM proxy | per-request spend logs: tokens, timing, model, key, source IP | `/spend/logs/ui` + `/key/list`, incrementally, stored in its own SQLite |
| Open WebUI (optional) | chat titles/users for session enrichment | read-only copy of `webui.db` |

Sessions are reconstructed from the spend logs: requests from the same harness
and model within a 30-minute gap form a session. The context size shown is the
session's **largest** prompt+completion — chat UIs fire small title/tag
generation calls after each turn, so the newest request is usually not the
conversation. Requests are attributed to harnesses by LiteLLM virtual-key
alias first, then by requester IP.

### Harness-reported session titles

A proxy only sees model + key + source IP, so a CLI agent's session name
(Claude Code, etc.) can't be read server-side. A harness can report it:

```
POST /api/sessions/report
Authorization: Bearer <that harness's report_token>
{"session_id": "abc123", "event": "start" | "stop" | "ping",
 "title": "Fix the parser", "model": "code", "ts": 1767225600}
```

`start` (prompt sent) → `stop` (turn done) brackets a turn; every request
from that harness inside the bracket belongs to that session. The token
decides the harness. Add `"request_ids": [...]` (the response ids the
harness received — LiteLLM logs the same id) for exact request→session links;
side calls without an id (compaction, title generation) that fall inside the
session's span are folded in. Ready-made clients:
`clients/hooks/claude-code/` (hook, turn brackets) and
`clients/hooks/omp/` (oh-my-pi: tails its session files, exact ids).
Sessions with no reports stay labeled by harness + model.

Context shown is the largest of a session's last 5 requests (exact-linked
sessions: the newest linked request), so agent compaction shows up as the
bar dropping; the all-time `ctx_peak` is kept alongside. Sessions list every
model they touched (`models`) and the alias the client asked for
(`model_alias`, e.g. a `-Deep` variant routed to the same weights).

### API for clients

`/api/fleet`, `/api/sessions?hours=`, `/api/usage?hours=&group=`,
`/api/library`, `/api/events?after=&hours=&level=&node=` (newest first,
returns a `cursor`), and `/api/events/stream` (server-sent events, one
`event` message per new row; pass `after=<cursor>`).

## Quick start

Requirements: Docker, a Prometheus already scraping your nodes, and a LiteLLM
proxy with its database enabled (spend logging on).

```sh
git clone https://github.com/NickCalabs/fleet-stat
cd fleet-stat
cp config.example.yaml config.yaml   # describe YOUR fleet — this is the product
docker compose up -d --build
open http://localhost:8090
```

`config.example.yaml` documents every field: nodes (with their Prometheus
instance labels), models (host mapping, ctx ceilings, LiteLLM aliases,
cluster membership), and harnesses (key aliases / IPs, fixed chart colors).

To enrich sessions with Open WebUI chat titles, bind-mount its data directory
read-only in a `docker-compose.override.yml` (gitignored):

```yaml
services:
  fleet-stat:
    volumes:
      - /var/lib/docker/volumes/open-webui/_data:/owui:ro
```

## Security

There is no auth. The dashboard exposes usage data, chat titles, and your
config holds the LiteLLM master key — run it on a trusted LAN or behind an
authenticating reverse proxy, and keep `config.yaml` out of git (it already is).
The two write endpoints that external scripts call can be locked down:
`events.ingest_token` guards `/api/events/ingest`, and each harness's
`report_token` guards (and identifies) `/api/sessions/report`.

## Development

```sh
cd frontend && npm install && npm run dev   # Vite dev server, proxies /api
FC_CONFIG=./config.yaml FC_DB=./fleet.db uvicorn backend.app:app --port 8090
```

The first LiteLLM poll backfills 30 days of spend logs; the SQLite volume is
disposable (drop it and it re-backfills).

## License

MIT

## New models show up on their own

FleetStat reads LiteLLM's routing table every 30 s. Load a new model, add it to
LiteLLM, and its card appears (marked **auto**) with live status, queue and KV cache.
No FleetStat or Prometheus change is needed. Add it under `models:` in `config.yaml`
only when you want to set identity, aliases or cluster info. Endpoints that never
answer stay hidden; a model that goes away keeps its card (down) for 24 h.

## Loadout tab: what is on each GPU

The **Loadout** tab shows, per machine, a memory bar split into one block per
loaded model or job, the LiteLLM aliases each model answers to, and aliases
whose server is down. Per-process GPU memory comes from
`clients/collector/collect-gpus.py`, run every minute from a box with SSH access
to the nodes (the dashboard never holds SSH keys):

    * * * * * root /path/collect-gpus.py /path/gpus.json

See the script's docstring for `gpus.json`. A target may set `status_cmd`, a
command that prints one JSON line with a `profile` field; the tab shows it as
the node's active profile. Ollama nodes need no collector (set `mem_gb` on the
node for the bar total). Optional `jobs` show a systemd unit and a status JSON
file per node.

## Library: which weights are on which disk

`clients/collector/collect-library.py` (cron, every few hours, from a box with
SSH access) lists Hugging Face caches (`hf`, any user) and plain model folders
(`dirs`, e.g. GGUF files in /opt/models) per node and posts them to
`/api/library/inventory`. See its docstring for `library.json`. An unreachable
node keeps its last inventory. Ollama nodes are read by Fleet Stat directly.
(`collect-hf-cache.sh` is the older, HF-only version.)

## Library: every model, its use and its scores

The **Library** tab (`GET /api/models`) has one row per model: which disks hold
its weights, where it is loaded now and its GPU footprint, output tokens
(24h / 7d / 30d / all time, attributed to the backend that actually answered, so
a re-pointed alias never inherits an old model's history), speed, our evals and
public benchmarks. Backends no longer routed show as *retired*; aliases LiteLLM
still routes to a dead server show as *routed, not answering*.

**Our evals.** Any harness or agent can post results:

    POST /api/evals   Authorization: Bearer <events.ingest_token>
    {"model": "My-Model", "suite": "my-suite", "metric": "pass rate",
     "score": 92.5, "unit": "%", "higher_better": true, "n": 200,
     "run_by": "eval agent", "notes": "...", "url": "...",
     "category": "Coding"}      # optional; guessed from the suite name if absent

(`{"results": [...]}` for several; `GET /api/evals?model=`; `DELETE /api/evals
{"ids": [...]}`.) Use the same suite and metric names across models: the
"How they stack up" table compares any suite at least two models share.

**Public benchmarks** come from Hugging Face once a day: the card's
`model-index`, else the README's benchmark tables (markdown or HTML), taking
only the column named after the model. Repos without scores fall back to their
`base_model`'s, marked °. Only public repo ids are requested; no token is sent.


Client API reference (menubar app etc.): [docs/API.md](docs/API.md)
