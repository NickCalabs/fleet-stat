import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
  request_id TEXT PRIMARY KEY,
  start_ts REAL, end_ts REAL, completion_start_ts REAL,
  model_group TEXT, model TEXT, api_base TEXT,
  key_hash TEXT, key_alias TEXT, harness TEXT,
  user_id TEXT, requester_ip TEXT,
  prompt_tokens INTEGER, completion_tokens INTEGER, total_tokens INTEGER,
  spend REAL, call_type TEXT, status TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_start ON requests(start_ts);
CREATE INDEX IF NOT EXISTS idx_requests_harness ON requests(harness, start_ts);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS inventory (
  node TEXT NOT NULL, model_id TEXT NOT NULL, source TEXT,
  path TEXT, size_bytes INTEGER, mtime REAL,
  quant TEXT, params TEXT, updated_at REAL,
  PRIMARY KEY (node, model_id)
);
CREATE TABLE IF NOT EXISTS model_tags (
  node TEXT NOT NULL, model_id TEXT NOT NULL,
  status TEXT, notes TEXT, updated_at REAL,
  PRIMARY KEY (node, model_id)
);
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY,
  seq INTEGER,
  ts REAL, node TEXT, source TEXT, kind TEXT, level TEXT,
  title TEXT, detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_seq ON events(seq);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS session_reports (
  harness TEXT NOT NULL, session_id TEXT NOT NULL,
  event TEXT, ts REAL NOT NULL, title TEXT, model TEXT
);
CREATE INDEX IF NOT EXISTS idx_reports_ts ON session_reports(ts);
CREATE TABLE IF NOT EXISTS evals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL, model TEXT NOT NULL, repo TEXT, suite TEXT, metric TEXT, score REAL,
  unit TEXT, higher_better INTEGER, n INTEGER, source TEXT, run_by TEXT,
  notes TEXT, url TEXT, via_base TEXT
);
CREATE INDEX IF NOT EXISTS idx_evals_model ON evals(model);
CREATE TABLE IF NOT EXISTS hf_meta (repo TEXT PRIMARY KEY, meta TEXT, fetched REAL);
CREATE TABLE IF NOT EXISTS profiles (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, note TEXT,
  slots TEXT, modes TEXT, created REAL, updated REAL
);
CREATE TABLE IF NOT EXISTS footprints (
  model TEXT NOT NULL, node TEXT NOT NULL, kind TEXT,
  mem_mib REAL, tok_s REAL, first_seen REAL, last_seen REAL, peak_mib REAL,
  PRIMARY KEY (model, node)
);
CREATE TABLE IF NOT EXISTS session_request_map (
  request_id TEXT PRIMARY KEY, harness TEXT NOT NULL, session_id TEXT NOT NULL,
  ts REAL
);
"""

EVENT_LEVELS = ("info", "warn", "error")
RECENT_SPEED_SAMPLES = 30

REQUEST_COLS = [
    "request_id", "start_ts", "end_ts", "completion_start_ts",
    "model_group", "model", "api_base",
    "key_hash", "key_alias", "harness",
    "user_id", "requester_ip",
    "prompt_tokens", "completion_tokens", "total_tokens",
    "spend", "call_type", "status", "model_alias", "error",
]


class Store:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._lock = threading.Lock()
        self._con = sqlite3.connect(path, check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        self._con.execute("PRAGMA journal_mode=WAL")
        with self._lock:
            self._con.executescript(SCHEMA)
            cols = {r[1] for r in self._con.execute("PRAGMA table_info(requests)")}
            if "model_alias" not in cols:   # the name the client asked for (e.g. a -Deep alias)
                self._con.execute("ALTER TABLE requests ADD COLUMN model_alias TEXT")
            if "error" not in cols:         # short error text for failed requests
                self._con.execute("ALTER TABLE requests ADD COLUMN error TEXT")
            ecols = {r[1] for r in self._con.execute("PRAGMA table_info(evals)")}
            if "category" not in ecols:      # task type: Coding, Course notes, Speed, ...
                self._con.execute("ALTER TABLE evals ADD COLUMN category TEXT")
            fcols = {r[1] for r in self._con.execute("PRAGMA table_info(footprints)")}
            if "peak_mib" not in fcols:
                self._con.execute("ALTER TABLE footprints ADD COLUMN peak_mib REAL")

    def upsert_requests(self, rows):
        if not rows:
            return 0
        sql = "INSERT OR REPLACE INTO requests ({}) VALUES ({})".format(
            ",".join(REQUEST_COLS), ",".join("?" for _ in REQUEST_COLS)
        )
        vals = [[r.get(c) for c in REQUEST_COLS] for r in rows]
        with self._lock:
            self._con.executemany(sql, vals)
            self._con.commit()
        return len(rows)

    def get_meta(self, k, default=None):
        with self._lock:
            row = self._con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return row["v"] if row else default

    def set_meta(self, k, v):
        with self._lock:
            self._con.execute("INSERT OR REPLACE INTO meta (k,v) VALUES (?,?)", (k, str(v)))
            self._con.commit()

    def usage(self, since_ts, bucket_s, group_by="harness"):
        col = {"harness": "harness", "model": "model_group"}[group_by]
        sql = f"""
          SELECT CAST(start_ts / :b AS INTEGER) * :b AS bucket,
                 COALESCE({col}, 'other') AS grp,
                 COUNT(*) AS requests,
                 COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                 COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                 COALESCE(SUM(total_tokens), 0) AS total_tokens,
                 AVG(end_ts - start_ts) AS avg_latency_s,
                 COALESCE(SUM(spend), 0) AS spend
          FROM requests WHERE start_ts >= :since
          GROUP BY bucket, grp ORDER BY bucket
        """
        with self._lock:
            rows = self._con.execute(sql, {"b": bucket_s, "since": since_ts}).fetchall()
        return [dict(r) for r in rows]

    def totals(self, since_ts, group_by="harness"):
        col = {"harness": "harness", "model": "model_group"}[group_by]
        sql = f"""
          SELECT COALESCE({col}, 'other') AS grp,
                 COUNT(*) AS requests,
                 COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                 COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                 COALESCE(SUM(total_tokens), 0) AS total_tokens,
                 AVG(end_ts - start_ts) AS avg_latency_s,
                 AVG(CASE WHEN end_ts > start_ts AND completion_tokens > 0
                     THEN completion_tokens / (end_ts - start_ts) END) AS avg_gen_tps,
                 COALESCE(SUM(spend), 0) AS spend
          FROM requests WHERE start_ts >= :since
          GROUP BY grp ORDER BY total_tokens DESC
        """
        with self._lock:
            rows = self._con.execute(sql, {"since": since_ts}).fetchall()
        return [dict(r) for r in rows]

    def replace_inventory(self, node, source, rows):
        now = time.time()
        with self._lock:
            self._con.execute("DELETE FROM inventory WHERE node=? AND source=?",
                              (node, source))
            self._con.executemany(
                """INSERT OR REPLACE INTO inventory
                   (node, model_id, source, path, size_bytes, mtime, quant, params, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                [(node, r.get("id"), source, r.get("path"), r.get("size_bytes"),
                  r.get("mtime"), r.get("quant"), r.get("params"), now)
                 for r in rows if r.get("id")])
            self._con.commit()

    def record_footprints(self, rows):
        """rows: (model, node, mem_mib, tok_s or None, kind). peak_mib = highest
        use, decaying ~half a day per day so a model reconfigured smaller is
        relearned; speed = smoothed single-stream samples."""
        now = time.time()
        with self._lock:
            for model, node, mem, tps, kind in rows:
                old = self._con.execute("SELECT tok_s, peak_mib FROM footprints WHERE model=? AND node=?",
                                        (model, node)).fetchone()
                peak = max(mem, (old["peak_mib"] or 0) * 0.9995) if old else mem
                if tps and old and old["tok_s"]:
                    tps = old["tok_s"] * 0.7 + tps * 0.3
                elif not tps and old:
                    tps = old["tok_s"]
                self._con.execute(
                    """INSERT INTO footprints (model, node, kind, mem_mib, tok_s, first_seen, last_seen, peak_mib)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(model, node) DO UPDATE SET kind=excluded.kind,
                         mem_mib=excluded.mem_mib, tok_s=excluded.tok_s,
                         last_seen=excluded.last_seen, peak_mib=excluded.peak_mib""",
                    (model, node, kind, mem, tps, now, now, peak))
            self._con.commit()

    def speeds(self, days=7):
        """{model: (tok/s, how)}. Best source first: the latest eval that measured
        generation speed (controlled conditions); else the median of the newest
        streamed requests (pure generation); else of the newest whole requests
        (includes prompt processing). Newest-first so a swapped build shows fast."""
        import statistics
        since = time.time() - days * 86400
        with self._lock:
            rows = self._con.execute(
                """SELECT model_group, completion_tokens, end_ts - completion_start_ts,
                          end_ts - start_ts FROM requests
                   WHERE start_ts > ? AND completion_tokens >= 100 AND status = 'success'
                     AND end_ts > start_ts ORDER BY start_ts DESC""", (since,)).fetchall()
            ev = self._con.execute(
                """SELECT model, score, suite FROM evals
                   WHERE source = 'fleet' AND lower(metric) LIKE '%generation speed%'
                     AND lower(coalesce(unit, '')) IN ('tok/s', 'tokens/s')
                   ORDER BY ts DESC""").fetchall()
        stream, whole = {}, {}
        for m, toks, gen_s, tot_s in rows:
            if gen_s and gen_s > 1 and len(stream.get(m, [])) < RECENT_SPEED_SAMPLES:
                stream.setdefault(m, []).append(toks / gen_s)
            if len(whole.get(m, [])) < RECENT_SPEED_SAMPLES:
                whole.setdefault(m, []).append(toks / tot_s)
        out = {}
        for m in whole:
            if len(stream.get(m, [])) >= 3:
                out[m] = (statistics.median(stream[m]), "streamed requests")
            elif len(whole[m]) >= 3:
                out[m] = (statistics.median(whole[m]), "whole requests")
        seen = set()
        for m, score, suite in ev:
            if m not in seen:
                seen.add(m)
                out[m] = (score, f"eval {suite}")
        return out

    def usage_by_backend(self):
        """Per (alias, backend) usage: output tokens by window, requests, harnesses."""
        now = time.time()
        d1, d7, d30 = now - 86400, now - 7 * 86400, now - 30 * 86400
        with self._lock:
            rows = [dict(r) for r in self._con.execute(
                """SELECT model_group, model,
                     SUM(CASE WHEN start_ts > ? THEN completion_tokens ELSE 0 END) AS out_24h,
                     SUM(CASE WHEN start_ts > ? THEN completion_tokens ELSE 0 END) AS out_7d,
                     SUM(CASE WHEN start_ts > ? THEN completion_tokens ELSE 0 END) AS out_30d,
                     SUM(completion_tokens) AS out_all, SUM(prompt_tokens) AS in_all,
                     SUM(CASE WHEN start_ts > ? THEN 1 ELSE 0 END) AS requests_30d,
                     COUNT(*) AS requests_all, MAX(start_ts) AS last_used, MIN(start_ts) AS first_used
                   FROM requests GROUP BY model_group, model""", (d1, d7, d30, d30))]
            hs = self._con.execute(
                """SELECT model_group, model, harness, COUNT(*) FROM requests
                   WHERE start_ts > ? GROUP BY 1, 2, 3""", (d30,)).fetchall()
        by = {(r["model_group"], r["model"]): r for r in rows}
        for g, m, h, n in hs:
            r = by.get((g, m))
            if r is not None:
                r.setdefault("harnesses", {})[h or "other"] = n
        return rows

    def add_evals(self, rows):
        with self._lock:
            self._con.executemany(
                """INSERT INTO evals (ts, model, repo, suite, metric, score, unit, higher_better,
                                      n, source, run_by, notes, url, via_base, category)
                   VALUES (:ts, :model, :repo, :suite, :metric, :score, :unit, :higher_better,
                           :n, :source, :run_by, :notes, :url, :via_base, :category)""", rows)
            self._con.commit()
        return len(rows)

    def get_evals(self, model=None):
        q, args = "SELECT * FROM evals", ()
        if model:
            q, args = q + " WHERE model = ?", (model,)
        with self._lock:
            return [dict(r) for r in self._con.execute(q + " ORDER BY ts DESC", args)]

    def delete_evals(self, ids):
        with self._lock:
            n = self._con.executemany("DELETE FROM evals WHERE id = ?", [(i,) for i in ids]).rowcount
            self._con.commit()
        return n

    def set_hf(self, repo, meta, results):
        import json
        now = time.time()
        with self._lock:
            self._con.execute("INSERT OR REPLACE INTO hf_meta (repo, meta, fetched) VALUES (?,?,?)",
                              (repo, json.dumps(meta), now))
            self._con.execute("DELETE FROM evals WHERE source = 'public' AND repo = ?", (repo,))
            self._con.executemany(
                """INSERT INTO evals (ts, model, repo, suite, metric, score, source, notes, url, via_base)
                   VALUES (?,?,?,?,?,?,'public',?,?,?)""",
                [(now, repo, repo, r.get("suite"), r.get("metric"), r["score"], r.get("notes"),
                  r.get("url"), r.get("via_base")) for r in results])
            self._con.commit()

    def hf_age(self, repo):
        with self._lock:
            r = self._con.execute("SELECT fetched FROM hf_meta WHERE repo = ?", (repo,)).fetchone()
        return r[0] if r else 0

    def hf_meta(self):
        import json
        with self._lock:
            rows = self._con.execute("SELECT repo, meta FROM hf_meta").fetchall()
        return {r[0]: json.loads(r[1]) for r in rows if r[1] and "missing" not in r[1]}

    def get_profiles(self):
        import json
        with self._lock:
            rows = [dict(r) for r in self._con.execute("SELECT * FROM profiles ORDER BY name")]
        for r in rows:
            r["slots"] = json.loads(r["slots"] or "{}")
            r["modes"] = json.loads(r["modes"] or "{}")
        return rows

    def save_profile(self, pid, name, note, slots, modes):
        import json
        now = time.time()
        with self._lock:
            self._con.execute(
                """INSERT INTO profiles (id, name, note, slots, modes, created, updated)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name, note=excluded.note,
                     slots=excluded.slots, modes=excluded.modes, updated=excluded.updated""",
                (pid, name, note, json.dumps(slots), json.dumps(modes), now, now))
            self._con.commit()

    def delete_profile(self, pid):
        with self._lock:
            n = self._con.execute("DELETE FROM profiles WHERE id=?", (pid,)).rowcount
            self._con.commit()
        return n

    def footprints(self):
        with self._lock:
            return [dict(r) for r in self._con.execute("SELECT * FROM footprints")]

    def get_library(self):
        with self._lock:
            inv = [dict(r) for r in self._con.execute(
                "SELECT * FROM inventory ORDER BY node, size_bytes DESC")]
            tags = {(r["node"], r["model_id"]): dict(r) for r in self._con.execute(
                "SELECT * FROM model_tags")}
        for r in inv:
            t = tags.get((r["node"], r["model_id"]), {})
            r["status"] = t.get("status") or "untested"
            r["notes"] = t.get("notes") or ""
        return inv

    def set_tag(self, node, model_id, status, notes):
        with self._lock:
            self._con.execute(
                """INSERT OR REPLACE INTO model_tags (node, model_id, status, notes, updated_at)
                   VALUES (?,?,?,?,?)""",
                (node, model_id, status, notes, time.time()))
            self._con.commit()

    def recent_requests(self, since_ts):
        with self._lock:
            rows = self._con.execute(
                "SELECT * FROM requests WHERE start_ts >= ? ORDER BY start_ts", (since_ts,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ── events ──
    def add_events(self, events):
        """Insert events; duplicates (same id) are ignored. Returns rows inserted."""
        if not events:
            return 0
        with self._lock:
            seq = self._con.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
            n = 0
            for e in events:
                cur = self._con.execute(
                    """INSERT OR IGNORE INTO events
                       (id, seq, ts, node, source, kind, level, title, detail)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (e["id"], seq + n + 1, e["ts"], e.get("node"), e.get("source"),
                     e.get("kind"), e.get("level") or "info", e.get("title"),
                     e.get("detail")))
                n += cur.rowcount
            self._con.commit()
        return n

    def get_events(self, after_seq=0, since_ts=None, limit=200, levels=None, node=None):
        where, args = ["seq > ?"], [after_seq]
        if since_ts:
            where.append("ts >= ?")
            args.append(since_ts)
        if levels:
            where.append("level IN ({})".format(",".join("?" for _ in levels)))
            args.extend(levels)
        if node:
            where.append("node = ?")
            args.append(node)
        sql = ("SELECT * FROM events WHERE " + " AND ".join(where) +
               " ORDER BY ts DESC, seq DESC LIMIT ?")
        with self._lock:
            rows = self._con.execute(sql, args + [limit]).fetchall()
        return [dict(r) for r in rows]

    def max_event_seq(self):
        with self._lock:
            return self._con.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]

    def prune_events(self, older_than_ts):
        with self._lock:
            self._con.execute("DELETE FROM events WHERE ts < ?", (older_than_ts,))
            self._con.execute("DELETE FROM session_reports WHERE ts < ?",
                              (older_than_ts,))
            self._con.execute("DELETE FROM session_request_map WHERE ts < ?",
                              (older_than_ts - 30 * 86400,))
            self._con.commit()

    # ── harness-reported sessions ──
    def add_session_report(self, harness, session_id, event, ts, title, model):
        with self._lock:
            self._con.execute(
                """INSERT INTO session_reports (harness, session_id, event, ts, title, model)
                   VALUES (?,?,?,?,?,?)""", (harness, session_id, event, ts, title, model))
            self._con.commit()

    def map_requests(self, harness, session_id, request_ids, ts):
        with self._lock:
            self._con.executemany(
                """INSERT OR REPLACE INTO session_request_map (request_id, harness, session_id, ts)
                   VALUES (?,?,?,?)""", [(rid, harness, session_id, ts) for rid in request_ids])
            self._con.commit()

    def request_map(self, request_ids):
        out = {}
        ids = list(request_ids)
        with self._lock:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                for r in self._con.execute(
                    "SELECT request_id, harness, session_id FROM session_request_map "
                    "WHERE request_id IN ({})".format(",".join("?" for _ in chunk)), chunk):
                    out[r["request_id"]] = (r["harness"], r["session_id"])
        return out

    def session_reports(self, since_ts):
        with self._lock:
            rows = self._con.execute(
                "SELECT * FROM session_reports WHERE ts >= ? ORDER BY ts", (since_ts,)
            ).fetchall()
        return [dict(r) for r in rows]
