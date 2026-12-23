#!/usr/bin/env python3
"""Fleet Stat GPU collector: what is loaded on each GPU, process by process.

Runs OUTSIDE the container (cron, every minute) on a box that already has SSH
access to the nodes, like collect-logs.py, so the dashboard never holds SSH
keys. stdlib only. Pushes to Fleet Stat's /api/gpus/ingest.

    collect-gpus.py /path/to/gpus.json

gpus.json:
{
  "server": "http://10.0.0.5:8090",
  "token": "events.ingest_token from Fleet Stat's config.yaml",
  "targets": [
    {"node": "gpu-box", "ssh": "root@10.0.0.10",
     "status_cmd": "my-mode status --json"},          # optional: profile JSON
    {"node": "apu-box", "ssh": "apu-box", "sudo": true}, # sudo -n: read other users'
                                                       # /proc/*/fdinfo (AMD per-process VRAM)
    {"node": "hypervisor"}                             # no "ssh" = run locally
  ],
  "jobs": [                                             # optional background jobs
    {"node": "hypervisor", "label": "Transcripts", "unit": "tx-queue",
     "status_file": "/path/status.json"}
  ]
}
NVIDIA GPUs are read with nvidia-smi; AMD GPUs (amdgpu, incl. APUs) from
sysfs mem_info_vram_* plus per-process drm-memory-vram in /proc/<pid>/fdinfo.
Per GPU process it sends memory, the listening ports of its process tree (to
match it to a model endpoint), the LXC container it runs in, and the model
argument from its command line. Full command lines are never sent.
"""
import json
import subprocess
import sys
import time
import urllib.request

# Runs on each node (python3, stdlib only). Prints one JSON object.
PROBE = r'''
import json, os, re, subprocess
def sh(c):
    try: return subprocess.run(c, shell=True, capture_output=True, text=True, timeout=20).stdout
    except Exception: return ""
def num(x):
    x = x.strip()
    return float(x) if re.match(r"^[\d.]+$", x) else None
gpus = []
q = "index,uuid,name,memory.used,memory.total,utilization.gpu,temperature.gpu,power.draw"
for l in sh("nvidia-smi --query-gpu=%s --format=csv,noheader,nounits" % q).splitlines():
    f = [x.strip() for x in l.split(",")]
    if len(f) < 8: continue
    gpus.append({"index": int(f[0]), "uuid": f[1], "name": f[2], "mem_used_mib": num(f[3]),
                 "mem_total_mib": num(f[4]), "util_pct": num(f[5]), "temp_c": num(f[6]),
                 "power_w": num(f[7])})
amd_cards = {}
if not gpus:
    import glob
    for dev in sorted(glob.glob("/sys/class/drm/card*/device")):
        try:
            total = int(open(dev + "/mem_info_vram_total").read())
            used = int(open(dev + "/mem_info_vram_used").read())
        except Exception:
            continue
        pdev = os.path.basename(os.path.realpath(dev))
        if pdev in amd_cards: continue
        def rd(path, div):
            try: return int(open(glob.glob(path)[0]).read()) / div
            except Exception: return None
        name = "AMD GPU (amdgpu)"
        for line in sh("lspci -s %s 2>/dev/null" % pdev).splitlines():
            n2 = line.split(": ", 1)[-1].strip()
            if n2 and not re.search(r"Device [0-9a-f]{4}", n2): name = n2
        amd_cards[pdev] = len(gpus)
        gpus.append({"index": len(gpus), "uuid": pdev, "name": name,
                     "mem_used_mib": used / 2**20, "mem_total_mib": total / 2**20,
                     "util_pct": rd(dev + "/gpu_busy_percent", 1),
                     "temp_c": rd(dev + "/hwmon/hwmon*/temp1_input", 1000),
                     "power_w": rd(dev + "/hwmon/hwmon*/power1_average", 1e6)})
if any(g["mem_total_mib"] is None for g in gpus):          # unified memory (GB10 etc.)
    mt = re.search(r"MemTotal:\s+(\d+)", open("/proc/meminfo").read())
    for g in gpus:
        g["unified"] = True
        g["mem_total_mib"] = g["mem_total_mib"] or (int(mt.group(1)) / 1024 if mt else None)
ports = {}
for l in sh("ss -ltnpH").splitlines():
    m = re.search(r":(\d+)\s", l.split()[3] + " ") if len(l.split()) > 3 else None
    for pid in re.findall(r"pid=(\d+)", l):
        if m: ports.setdefault(int(pid), set()).add(int(m.group(1)))
def ppid(p):
    try: return int(open("/proc/%d/stat" % p).read().rsplit(")", 1)[1].split()[1])
    except Exception: return 0
def argv(p):
    try: return open("/proc/%d/cmdline" % p, "rb").read().decode(errors="replace").split("\0")
    except Exception: return []
cts = {}
for l in sh("PATH=$PATH:/usr/sbin:/sbin pct list 2>/dev/null").splitlines()[1:]:
    f = l.split()
    if len(f) >= 3: cts[f[0]] = f[-1]
def describe(pid):
    found = set(); chain = []; p = pid
    for _ in range(10):
        if p <= 1: break
        found |= ports.get(p, set()); chain.append(p); p = ppid(p)
    model_arg = served = None
    for c in chain:
        a = argv(c)
        for i, x in enumerate(a):
            if x == "--served-model-name" and i + 1 < len(a): served = served or a[i + 1]
            if x in ("--model", "-m") and i + 1 < len(a): model_arg = model_arg or a[i + 1]
            if x == "serve" and i + 1 < len(a) and not a[i + 1].startswith("-"): model_arg = model_arg or a[i + 1]
    ct = None
    try:
        m = re.search(r"lxc(?:\.payload\.|/)(\d+)", open("/proc/%d/cgroup" % pid).read())
        ct = m.group(1) if m else None
    except Exception: pass
    if model_arg and "/blobs/" in model_arg: model_arg = None   # ollama blob path says nothing
    return {"ports": sorted(found), "served_name": served, "model_arg": model_arg,
            "ct": ct, "ct_name": cts.get(ct) if ct else None}
procs = []
if amd_cards:
    for pid_s in os.listdir("/proc"):
        if not pid_s.isdigit(): continue
        seen, vram, pdev = set(), 0, None
        try: fds = os.listdir("/proc/%s/fdinfo" % pid_s)
        except Exception: continue
        for fd in fds:
            try: txt = open("/proc/%s/fdinfo/%s" % (pid_s, fd)).read()
            except Exception: continue
            if "drm-driver:\tamdgpu" not in txt: continue
            cid = re.search(r"drm-client-id:\s*(\d+)", txt)
            if not cid or cid.group(1) in seen: continue
            seen.add(cid.group(1))
            m = re.search(r"drm-memory-vram:\s*(\d+) KiB", txt)
            d = re.search(r"drm-pdev:\s*(\S+)", txt)
            vram += int(m.group(1)) if m else 0
            pdev = d.group(1) if d else pdev
        if vram >= 64 * 1024:
            pid = int(pid_s)
            try: exe = open("/proc/%d/comm" % pid).read().strip()
            except Exception: exe = ""
            procs.append({"pid": pid, "gpu_uuid": pdev if pdev in amd_cards else next(iter(amd_cards)),
                          "mem_mib": vram / 1024, "exe": exe, **describe(pid)})
for l in sh("nvidia-smi --query-compute-apps=pid,gpu_uuid,used_memory,process_name --format=csv,noheader,nounits").splitlines():
    f = [x.strip() for x in l.split(",", 3)]
    if len(f) < 4: continue
    pid = int(f[0])
    procs.append({"pid": pid, "gpu_uuid": f[1], "mem_mib": num(f[2]),
                  "exe": os.path.basename(f[3].split()[0]) if f[3] else "", **describe(pid)})
print(json.dumps({"gpus": gpus, "procs": procs}))
'''


def run(target, cmd, stdin=None):
    if target.get("ssh"):
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", target["ssh"], cmd]
    else:
        cmd = ["sh", "-c", cmd]
    try:
        out = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=40)
        return out.stdout
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"FAIL {target.get('node')}: {e}", file=sys.stderr)
        return ""


def collect(target):
    rep = {"node": target["node"], "ts": time.time(), "ok": False}
    out = run(target, "sudo -n python3 -" if target.get("sudo") else "python3 -", stdin=PROBE)
    try:
        rep.update(json.loads(out.strip().splitlines()[-1]))
        rep["ok"] = True
    except (ValueError, IndexError):
        rep["error"] = "probe failed"
    if target.get("status_cmd"):
        try:
            rep["profile"] = json.loads(run(target, target["status_cmd"]).strip().splitlines()[-1])
        except (ValueError, IndexError):
            rep["profile"] = None
    return rep


def job(j):
    rep = {"node": j["node"], "label": j["label"], "active": None, "status": None}
    if j.get("unit"):
        r = subprocess.run(["systemctl", "is-active", j["unit"]], capture_output=True, text=True)
        rep["active"] = r.stdout.strip() == "active"
    if j.get("status_file"):
        try:
            with open(j["status_file"]) as f:
                rep["status"] = json.load(f)
        except (OSError, ValueError):
            pass
    return rep


def main():
    cfg = json.load(open(sys.argv[1]))
    reports = [collect(t) for t in cfg.get("targets", [])]
    body = json.dumps({"reports": reports, "jobs": [job(j) for j in cfg.get("jobs", [])]}).encode()
    req = urllib.request.Request(cfg["server"].rstrip("/") + "/api/gpus/ingest", data=body,
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {cfg.get('token', '')}"})
    with urllib.request.urlopen(req, timeout=15) as r:
        print(r.read().decode()[:200])


if __name__ == "__main__":
    main()
