"""Fleet profiles: a named loadout for every machine (or linked group).

A profile maps plan slots to the models/jobs that should be loaded there:
  slots: {"buddha": [...], "group:deep": [...], "pve2": [...]}
  modes: {"deep": "linked" | "unlinked"}
Profiles come from config.yaml `profiles:` (read-only) and from the UI (sqlite).
Models on on-demand engines (ollama, ComfyUI) are ignored when matching.
FleetStat never switches anything; it shows which profile matches what is
loaded and, per machine, the command a node's `modes:` config gives for it.
"""
import re


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:40] or "profile"


def current_slots(fit):
    """Plan slots for what is loaded right now (same shape as a profile)."""
    group_of = {m: g for g in fit["groups"] for m in g["nodes"]}
    slots, modes = {}, {}
    for n in fit["nodes"]:
        g = group_of.get(n["id"])
        slots[n["id"]] = sorted(k for k in n["current"] if not g or k not in g["models"])
    for g in fit["groups"]:
        modes[g["id"]] = "linked" if g["linked"] else "unlinked"
        if g["linked"]:
            slots["group:" + g["id"]] = sorted(g["models"])
    return slots, modes


def _node_mode(cfg, node_id, keys):
    """Which configured node mode (e.g. buddha-mode profile) loads exactly these keys."""
    node = next((n for n in cfg["nodes"] if n["id"] == node_id), {})
    for m in node.get("modes") or []:
        if set(m.get("models") or []) == set(keys):
            return {"name": m["name"], "command": m.get("command")}
    return None


# Engines that load models by themselves when called (and unload when idle):
# their presence or absence says nothing about which profile is active.
ON_DEMAND_ENGINES = ("ollama", "comfyui")


def on_demand(cfg):
    return {m["name"] for m in cfg["models"] if m.get("engine") in ON_DEMAND_ENGINES}


def compare(cfg, profile, cur_slots, cur_modes, labels):
    """Per-slot differences between a profile and what is loaded now."""
    skip = on_demand(cfg)
    diffs = []
    for gid, mode in (profile.get("modes") or {}).items():
        if cur_modes.get(gid) and cur_modes[gid] != mode:
            diffs.append({"slot": "group:" + gid, "label": labels.get("group:" + gid, gid),
                          "kind": "link", "want": mode, "now": cur_modes[gid]})
    for slot, want in (profile.get("slots") or {}).items():
        group_mode = None
        if slot.startswith("group:"):
            group_mode = (profile.get("modes") or {}).get(slot[6:], "linked")
            if group_mode != "linked":
                continue
        now = [k for k in cur_slots.get(slot, []) if k not in skip]
        want = [k for k in want if k not in skip]
        if set(want) != set(now):
            d = {"slot": slot, "label": labels.get(slot, slot), "kind": "models",
                 "want": sorted(want), "now": sorted(now),
                 "add": sorted(set(want) - set(now)), "remove": sorted(set(now) - set(want))}
            if not slot.startswith("group:"):
                d["mode"] = _node_mode(cfg, slot, want)
            diffs.append(d)
    return diffs


def build_profiles(cfg, store, fit):
    cur_slots, cur_modes = current_slots(fit)
    labels = {n["id"]: n["label"] for n in fit["nodes"]}
    labels.update({"group:" + g["id"]: g["label"] for g in fit["groups"]})
    out = []
    for p in cfg.get("profiles") or []:
        out.append({"id": "cfg-" + slug(p["name"]), "name": p["name"], "note": p.get("note"),
                    "slots": p.get("slots") or {}, "modes": p.get("modes") or {},
                    "source": "config"})
    for p in store.get_profiles():
        out.append({**p, "source": "saved"})
    for p in out:
        p["diffs"] = compare(cfg, p, cur_slots, cur_modes, labels)
        p["active"] = not p["diffs"]
    out.sort(key=lambda p: (not p["active"], len(p["diffs"]), p["name"].lower()))
    node_modes = {n["id"]: (n.get("profile") or None) for n in fit["nodes"]}
    return {"profiles": out, "current": {"slots": cur_slots, "modes": cur_modes},
            "active": next((p["id"] for p in out if p["active"]), None),
            "labels": labels, "node_modes": node_modes}
