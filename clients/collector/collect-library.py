#!/usr/bin/env python3
"""Fleet Stat library collector: which model weights sit on which machine's disk.

Runs OUTSIDE the container (cron, every few hours) on a box with SSH access to
the nodes, like the other collectors. stdlib only. POSTs one inventory per
(node, source) to /api/library/inventory, replacing the previous one.

    collect-library.py /path/to/library.json

library.json:
{
  "server": "http://10.0.0.5:8090",
  "targets": [
    {"node": "gpu-box", "ssh": "root@10.0.0.10",
     "hf": ["/root/.cache/huggingface/hub", "/home/me/.cache/huggingface/hub"],
     "dirs": ["/opt/models"]},                # each child = one model (GGUF etc.)
    {"node": "apu", "ssh": "apu", "sudo": true, "dirs": ["/opt/models"]},
    {"node": "hypervisor", "pct": 165, "dirs": ["/opt/models/*"], "source": "comfy"}
  ]
}
"hf" = Hugging Face hub caches (models--org--name). "dirs" = folders whose
children are models; a glob like /opt/models/* goes one level deeper. Items
under 1 MB are skipped. Ollama nodes are inventoried by Fleet Stat itself.
"""
import json
import re
import subprocess
import sys
import urllib.request

QUANT = re.compile(r"(NVFP4|MXFP4|FP8|FP16|BF16|AWQ|GPTQ(?:-Int[48])?|Int[48]|IQ\d_[A-Z_\d]+|Q\d_[A-Z_\d]+|Q\d_\d)", re.I)


def run(t, cmd):
    if t.get("sudo"):
        cmd = "sudo -n sh -c " + json.dumps(cmd)
    if t.get("ssh"):
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", t["ssh"], cmd]
    elif t.get("pct"):
        argv = ["/usr/sbin/pct", "exec", str(t["pct"]), "--", "sh", "-c", cmd]
    else:
        argv = ["sh", "-c", cmd]
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=300).stdout
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"FAIL {t['node']}: {e}", file=sys.stderr)
        return None


def du(t, pattern):
    # -L: some HF caches keep files in a shared blobs/ dir behind symlinks
    out = run(t, f"du -sbL --time --time-style=+%s {pattern} 2>/dev/null")
    if out is None:
        return None
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].isdigit():
            rows.append((int(parts[0]), float(parts[1]), parts[2]))
    return rows


def describe(mid):
    q = QUANT.search(mid)
    a = re.search(r"-A(\d+\.?\d*)B", mid)
    p = re.search(r"(\d+\.?\d*)B(?![a-z])", mid)
    return {"quant": q.group(1).upper() if q else None,
            "params": (p.group(1) + "B" + (f" A{a.group(1)}B" if a else "")) if p else None}


def collect(t):
    """-> {source: rows} or None per source when the node could not be read."""
    out = {}
    if t.get("hf"):
        rows, ok = [], False
        for hub in t["hf"]:
            got = du(t, hub.rstrip("/") + "/models--*")
            if got is None:
                continue
            ok = True
            for size, mtime, path in got:
                name = path.rstrip("/").split("/")[-1]
                if not name.startswith("models--"):
                    continue
                mid = name[len("models--"):].replace("--", "/", 1).replace("--", "/")
                rows.append({"id": mid, "path": path, "size_bytes": size, "mtime": mtime, **describe(mid)})
        out["hf-cache"] = rows if ok else None
    if t.get("dirs"):
        rows, ok = [], False
        for d in t["dirs"]:
            got = du(t, d if "*" in d else d.rstrip("/") + "/*")
            if got is None:
                continue
            ok = True
            for size, mtime, path in got:
                if size < 1_000_000:
                    continue
                mid = path.rstrip("/").split("/")[-1] if "*" not in d else path.replace(d.split("*")[0], "")
                rows.append({"id": mid, "path": path, "size_bytes": size, "mtime": mtime, **describe(mid)})
        out[t.get("source", "files")] = rows if ok else None
    return out


def main():
    cfg = json.load(open(sys.argv[1]))
    for t in cfg["targets"]:
        for source, rows in collect(t).items():
            if rows is None:     # unreachable: keep the last inventory rather than wipe it
                print(f"skip {t['node']}/{source}: unreachable", file=sys.stderr)
                continue
            body = json.dumps({"node": t["node"], "source": source, "models": rows}).encode()
            req = urllib.request.Request(cfg["server"].rstrip("/") + "/api/library/inventory",
                                         data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                print(f"ok {t['node']}/{source}: {len(rows)} models")


if __name__ == "__main__":
    main()
