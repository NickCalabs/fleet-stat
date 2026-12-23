# Fleet Stat API (for clients such as the macOS menubar app)

Base URL: `http://<fleet-stat-host>:8090`. All GET endpoints are open on the LAN
and return JSON. Poll intervals the web UI uses are given per endpoint.

## Status at a glance

| Endpoint | Poll | What it is |
|---|---|---|
| `GET /api/fleet` | 10 s | Nodes (CPU/RAM/GPU, temps) and models (up, running, queue, KV cache, tok/s). Models found automatically in LiteLLM have `discovered: true`. |
| `GET /api/events?hours=1&level=error&limit=200` | 10 s | Event feed. One GPU fault is one event; repeats carry `(×N)` in the title. |
| `GET /api/events/stream` | SSE | Same events pushed live. |
| `GET /api/sessions?hours=` | 30 s | Agent/chat sessions. `reported: true` = the harness reported its own title (show a checkmark). |

## Loadout: what is in GPU memory now — `GET /api/loadout` (10 s)

```
nodes[]: id, label, hw, stale,
  profile: {name, auto_return} | null      # node-local mode, e.g. buddha "chat"
  link:    {group, linked, models[], peers[]} | absent   # machines that split one model
  devices[]: name, unified, mem_total_mib, mem_used_mib, util_pct, temp_c, power_w,
    blocks[]: label, model|null, mem_mib, kind ("model"|"process"), up, running,
              gen_tps, aliases[] (LiteLLM names that reach it), ct (container)
  jobs[]: label, active, status{}          # e.g. transcription queue
aliases_down[]                              # LiteLLM names whose server is not up
groups[]: id, nodes[], linked, models[], label
```
Draw one bar per device: blocks sized by `mem_mib`, free = total - used.

## Fleet profiles — `GET /api/profiles` (30 s)

```
active: profile id | null
profiles[]: id, name, note, source ("config"|"saved"), active,
  slots{node or "group:<id>": [model names]}, modes{group: "linked"|"unlinked"},
  diffs[]: slot, label, kind ("models"|"link"), add[], remove[], mode{name, command}
```
Show the active profile name; for others, `diffs` say what each machine would load
or stop and the command to run there. Fleet Stat never runs those commands.
`POST /api/profiles {name, slots, modes}` saves one; `DELETE /api/profiles/<id>`.

## Fit planner data — `GET /api/fit` (60 s)

`nodes[]` (total_mib, current[]), `items[]` (catalogue: per_node{node: {mem_mib,
source: measured|config|estimate}}, default_mem_mib, tok_s, cluster_nodes, note),
`groups[]`. The web UI does the planning client-side.

## Library: every model — `GET /api/models` (30 s)

```
models[]: key, name,
  kind: "served" | "disk" (on disk only) | "routed" (LiteLLM routes it, nothing answers) | "retired",
  running[] (nodes where loaded now), footprint{node: GPU MiB}, disk[] {node, id, path,
  size_bytes, quant, status (user tag), notes}, disk_nodes[], disk_bytes,
  usage: {out_24h, out_7d, out_30d, out_all, in_all, requests_30d, requests_all,
          last_used, first_used, harnesses{harness: requests_30d}} | null,
  tok_s, tok_s_source, identity{repo, params, quant, arch}, hf{repo, url, base_model, license, downloads},
  evals[]  (ours):   suite, metric, score, unit, higher_better, n, run_by, notes, ts, category
  public[] (HF card): suite, score, category, via_base (score taken from the base model)
```
`out_*` are output (completion) tokens, credited to the backend that answered.
Group evals by `suite` (one experiment) and filter by `category`
(Course notes, Coding, Agents & tool use, Reasoning & math, Speed, ...).
For `higher_better: 0` the lowest value is best.

## Writing (token = `events.ingest_token`)

`POST /api/evals` (eval results), `POST /api/sessions/report` (harness session
titles, per-harness `report_token`), `POST /api/events/ingest`, `POST /api/gpus/ingest`.
