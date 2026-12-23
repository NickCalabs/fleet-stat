import React, { useEffect, useMemo, useState } from 'react'
import { usePoll } from '../api.js'
import { STATUS, INK, slotMap } from '../theme.js'

const gb = (mib) => (mib == null ? '—' : (mib / 1024).toFixed(mib >= 10240 ? 0 : 1) + ' GB')
const KEY = 'fleetstat-fit-plan'
const MODE_KEY = 'fleetstat-fit-link-mode'
const SOURCE_TEXT = { measured: 'measured', config: 'set in config', estimate: 'estimate from disk' }

function load(key, dflt) {
  try { return JSON.parse(localStorage.getItem(key)) || dflt } catch { return dflt }
}

// Size of an item on one machine.
function onNode(it, nodeId) {
  if (it.cluster_nodes) {   // a split model run whole on one machine
    const vals = it.cluster_nodes.map((n) => it.per_node[n]).filter(Boolean)
    const whole = vals.length === it.cluster_nodes.length
      ? vals.reduce((a, v) => a + v.mem_mib, 0) : (it.default_mem_mib || 0) * it.cluster_nodes.length
    return { mem: whole, text: 'whole model, not split', here: false }
  }
  const here = it.per_node[nodeId]
  if (here) return { mem: here.mem_mib, text: SOURCE_TEXT[here.source], here: true }
  return { mem: it.default_mem_mib, text: it.default_mem_mib == null ? 'size unknown' : 'untested here', here: false }
}

// Size of an item split across a linked group (total over all members).
function onGroup(it, members) {
  const vals = members.map((n) => it.per_node[n]).filter(Boolean)
  if (it.cluster_nodes && vals.length === members.length) {
    const measured = vals.every((v) => v.source === 'measured')
    return { mem: vals.reduce((a, v) => a + v.mem_mib, 0),
             text: measured ? 'measured' : SOURCE_TEXT[vals[0].source], here: true }
  }
  const one = vals[0] || null
  const mem = one ? one.mem_mib : it.default_mem_mib
  return { mem, text: mem == null ? 'size unknown' : 'untested split', here: false }
}

// Dropdown order: what fits in the free space first (tested here, then biggest),
// then what fits only if something is removed, then what is too big anyway.
function groupOptions(options, sizeOf, free, cap) {
  const rows = options.map((it) => ({ it, f: sizeOf(it) }))
  const rank = (r) => [r.f.here ? 0 : 1, -(r.f.mem || 0)]
  const sort = (a, b) => { const x = rank(a), y = rank(b); return x[0] - y[0] || x[1] - y[1] }
  const groups = [
    { label: `Fits in the free space (${gb(Math.max(0, free))})`, items: rows.filter((r) => r.f.mem != null && r.f.mem <= free) },
    { label: 'Fits only if you remove something', items: rows.filter((r) => r.f.mem != null && r.f.mem > free && r.f.mem <= cap) },
    { label: 'Too big for this machine', items: rows.filter((r) => r.f.mem != null && r.f.mem > cap) },
    { label: 'Size unknown', items: rows.filter((r) => r.f.mem == null) },
  ]
  groups.forEach((g) => g.items.sort(sort))
  return groups
}

function PlanCard({ title, sub, chips, total, parts, perNode, options, sizeOf, colors, onAdd, onRemove, note }) {
  const used = parts.reduce((a, p) => a + (p.mem || 0), 0)
  const cap = total || used || 1
  const over = used - cap
  return (
    <div className="card">
      <div className="card-head">
        <span className="card-title">{title}</span>
        <span className="status" style={{ color: over > 0 ? STATUS.critical : STATUS.good }}>
          <span className="dot dot-sm" style={{ background: over > 0 ? STATUS.critical : STATUS.good }} />
          {over > 0 ? `over by ${gb(over)}` : `fits · ${gb(cap - used)} free`}
        </span>
      </div>
      <div className="card-sub">{sub}</div>
      {chips}
      <div className="lo-bar">
        {parts.map((p) => (
          <div key={p.it.key} className={`lo-seg ${p.here ? '' : 'lo-seg-guess'}`}
            style={{ flexGrow: p.mem || 0, background: colors[p.it.key] || INK.muted }}
            title={`${p.it.label}: ${gb(p.mem)}`}>
            {(p.mem || 0) / Math.max(cap, used) > 0.12 && <span>{p.it.label} · {gb(p.mem)}</span>}
          </div>
        ))}
        {over < 0 && <div className="lo-seg lo-seg-free" style={{ flexGrow: -over }} />}
      </div>
      {perNode && <div className="card-sub" style={{ margin: 0 }}>{perNode(used)}</div>}
      {parts.map((p) => (
        <div key={p.it.key} className="lo-block">
          <span className="lo-swatch" style={{ background: colors[p.it.key] || INK.muted }} />
          <span className="lo-name">{p.it.label}</span>
          <span className="kv-val">{gb(p.mem)}</span>
          <span className="chip chip-muted">{p.text}</span>
          {p.it.tok_s && <span className="kv-val" title={`median, ${p.it.tok_s_source}`}>~{Math.round(p.it.tok_s)} tok/s</span>}
          {p.it.engine === 'vllm' && p.text === 'measured' && (
            <span className="chip chip-muted" title="vLLM reserves this up front (--gpu-memory-utilization): weights plus a KV-cache budget. Lower the setting to share the GPU; less KV cache = fewer parallel requests / shorter contexts.">
              vLLM budget{p.it.weights_mib ? ` · weights ${gb(p.it.weights_mib)}, rest KV cache` : ''}
            </span>)}
          <button className="lo-x" onClick={() => onRemove(p.it)} title="Remove">×</button>
          {p.it.note && <div className="card-sub lo-note">{p.it.note}</div>}
        </div>
      ))}
      {note && <div className="card-sub" style={{ margin: 0 }}>{note}</div>}
      <select className="lo-add" value="" onChange={(e) => e.target.value && onAdd(options.find((o) => o.key === e.target.value))}>
        <option value="">{`+ add a model or job… (${gb(Math.max(0, cap - used))} free)`}</option>
        {groupOptions(options, sizeOf, cap - used, cap).map((g) => g.items.length > 0 && (
          <optgroup key={g.label} label={g.label}>
            {g.items.map(({ it, f }) => (
              <option key={it.key} value={it.key}>
                {it.label} — {gb(f.mem)}{it.tok_s ? ` · ~${Math.round(it.tok_s)} tok/s` : ''}{f.here ? '' : ` (${f.text})`}
              </option>
            ))}
          </optgroup>
        ))}
      </select>
    </div>
  )
}

function Profiles({ data, plan, modes, onShow, onSaved, viewing }) {
  const [busy, setBusy] = useState(false)
  if (!data) return null
  const save = async () => {
    const name = window.prompt('Name for this fleet profile (saves the plan shown below):')
    if (!name) return
    setBusy(true)
    await fetch('/api/profiles', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, slots: plan, modes }) })
    setBusy(false); onSaved()
  }
  const del = async (p) => {
    if (!window.confirm(`Delete profile "${p.name}"?`)) return
    await fetch('/api/profiles/' + encodeURIComponent(p.id), { method: 'DELETE' })
    onSaved()
  }
  const active = data.profiles.find((p) => p.active)
  return (
    <div className="card card-slim">
      <div className="card-head">
        <span className="card-title">Fleet profiles</span>
        <span className="chips">
          <span className={`chip ${active ? 'chip-live' : 'chip-muted'}`}>
            now: {active ? active.name : 'custom (no profile matches)'}
          </span>
          <button className="btn" disabled={busy} onClick={save}>Save plan as profile</button>
        </span>
      </div>
      <div className="card-sub" style={{ margin: 0 }}>
        A profile is one loadout per machine. FleetStat does not switch anything: each profile lists
        what differs from now and the command to run on that machine.
      </div>
      {data.profiles.map((p) => (
        <div key={p.id} className={`pf-row ${viewing === p.id ? 'pf-viewing' : ''}`}>
          <div className="pf-head">
            <span className="status">
              <span className="dot dot-sm" style={{ background: p.active ? STATUS.good : INK.muted }} />
              <span className="lo-name">{p.name}</span>
            </span>
            {p.active && <span className="chip chip-live">active now</span>}
            {p.source === 'config' && <span className="chip chip-muted" title="Defined in config.yaml">config</span>}
            <span className="pf-btns">
              <button className="btn" onClick={() => onShow(p)}>{viewing === p.id ? 'Shown below' : 'Show in planner'}</button>
              {p.source === 'saved' && <button className="btn" onClick={() => del(p)}>Delete</button>}
            </span>
          </div>
          {p.note && <div className="card-sub" style={{ margin: 0 }}>{p.note}</div>}
          {p.diffs.map((d) => (
            <div key={d.slot} className="pf-diff">
              <span className="kv-label">{d.label}</span>
              {d.kind === 'link'
                ? <span>{d.want === 'linked' ? 'link the machines' : 'unlink the machines'} (now {d.now})</span>
                : <span>
                    {d.add.length > 0 && <>load {d.add.join(', ')}</>}
                    {d.add.length > 0 && d.remove.length > 0 && '; '}
                    {d.remove.length > 0 && <>stop {d.remove.join(', ')}</>}
                  </span>}
              {d.mode?.command && <code className="pf-cmd" title={`${d.label} mode: ${d.mode.name}`}>{d.mode.command}</code>}
            </div>
          ))}
        </div>
      ))}
    </div>
  )
}

export default function Fit() {
  const { data, stale } = usePoll('/api/fit', 60000)
  const [edits, setEdits] = useState(() => load(KEY, {}))
  const [modes, setModes] = useState(() => load(MODE_KEY, {}))
  const [bump, setBump] = useState(0)
  const [viewing, setViewing] = useState(null)
  const { data: profiles } = usePoll(`/api/profiles?b=${bump}`, 30000)
  useEffect(() => { localStorage.setItem(KEY, JSON.stringify(edits)) }, [edits])
  useEffect(() => { localStorage.setItem(MODE_KEY, JSON.stringify(modes)) }, [modes])
  const nodeCurrent = useMemo(() => data
    ? Object.fromEntries(data.nodes.map((n) => [n.id, n.current])) : {}, [data])
  if (!data) return <div className="empty">{stale ? 'Fit data unavailable.' : 'Loading…'}</div>

  const items = Object.fromEntries(data.items.map((i) => [i.key, i]))
  const byId = Object.fromEntries(data.nodes.map((n) => [n.id, n]))
  const groupOf = {}
  data.groups.forEach((g) => g.nodes.forEach((n) => { groupOf[n] = g }))
  const modeOf = (g) => modes[g.id] || (g.linked ? 'linked' : 'unlinked')

  // What is loaded now, per plan slot ("node" or "group:<id>").
  const current = {}
  data.nodes.forEach((n) => {
    const g = groupOf[n.id]
    // Unlinking stops the split model, so a member's own slot starts without it.
    current[n.id] = g ? n.current.filter((k) => !g.models.includes(k)) : n.current
  })
  data.groups.forEach((g) => { current['group:' + g.id] = g.models })
  const plan = { ...current, ...edits }

  const placed = [...new Set(Object.values(plan).flat())].filter((k) => items[k]?.kind === 'model')
  const colors = slotMap([...placed, ...data.items.map((i) => i.key).filter((k) => !placed.includes(k))])
  const add = (slot, it) => setViewing(null) || setEdits((e) => ({ ...e, [slot]: [...new Set([...(plan[slot] || []), it.key])] }))
  const remove = (slot, it) => setViewing(null) || setEdits((e) => ({ ...e, [slot]: (plan[slot] || []).filter((k) => k !== it.key) }))
  const changed = Object.keys(edits).some((s) =>
    JSON.stringify([...edits[s]].sort()) !== JSON.stringify([...(current[s] || [])].sort()))
    || data.groups.some((g) => modes[g.id] && modes[g.id] !== (g.linked ? 'linked' : 'unlinked'))

  const cards = []
  const done = new Set()
  data.nodes.forEach((n) => {
    const g = groupOf[n.id]
    if (g && done.has(g.id)) return
    if (g) {
      done.add(g.id)
      const members = g.nodes.filter((m) => byId[m])
      const mode = modeOf(g)
      const toggle = (
        <div className="chips">
          <span className={`chip ${g.linked ? 'chip-live' : 'chip-muted'}`}>
            now: {g.linked ? `linked · ${g.models.join(', ')}` : 'not linked'}
          </span>
          <span className="seg">
            {['linked', 'unlinked'].map((m) => (
              <button key={m} className={`seg-btn ${mode === m ? 'seg-on' : ''}`}
                onClick={() => setModes((x) => ({ ...x, [g.id]: m }))}>{m === 'linked' ? 'Plan linked' : 'Plan unlinked'}</button>
            ))}
          </span>
        </div>
      )
      if (mode === 'linked') {
        const slot = 'group:' + g.id
        const keys = plan[slot] || []
        const total = members.reduce((a, m) => a + (byId[m].total_mib || 0), 0)
        cards.push(
          <PlanCard key={slot} title={`${g.label} (linked)`} colors={colors}
            sub={`${members.length} × ${byId[members[0]].device} · ${gb(total)} pooled · each model is split across all ${members.length} (tensor parallel)`}
            chips={toggle} total={total}
            parts={keys.map((k) => items[k]).filter(Boolean).map((it) => ({ it, ...onGroup(it, members) }))}
            perNode={(used) => `Each machine: ${gb(used / members.length)} of ${gb(byId[members[0]].total_mib)}`}
            options={data.items.filter((it) => !keys.includes(it.key))}
            sizeOf={(it) => onGroup(it, members)}
            onAdd={(it) => add(slot, it)} onRemove={(it) => remove(slot, it)} />)
      } else {
        members.forEach((m, i) => {
          const node = byId[m]
          const keys = plan[m] || []
          const stops = g.linked ? g.models : []
          cards.push(
            <PlanCard key={m} title={node.label} colors={colors}
              sub={`${node.device}${node.unified && !/unified/i.test(node.device || node.name || '') ? ' · unified memory' : ''} · ${gb(node.total_mib)} · on its own`}
              chips={i === 0 ? toggle : null} total={node.total_mib}
              parts={keys.map((k) => items[k]).filter(Boolean).map((it) => ({ it, ...onNode(it, m) }))}
              note={i === 0 && stops.length ? `Unlinking stops ${stops.join(', ')}; it needs all of ${g.label}.` : null}
              options={data.items.filter((it) => !keys.includes(it.key))}
              sizeOf={(it) => onNode(it, m)}
              onAdd={(it) => add(m, it)} onRemove={(it) => remove(m, it)} />)
        })
      }
      return
    }
    const keys = plan[n.id] || []
    cards.push(
      <PlanCard key={n.id} title={n.label} colors={colors}
        sub={`${n.device}${n.unified && !/unified/i.test(n.device || n.name || '') ? ' · unified memory' : ''} · ${gb(n.total_mib)}`}
        total={n.total_mib}
        parts={keys.map((k) => items[k]).filter(Boolean).map((it) => ({ it, ...onNode(it, n.id) }))}
        options={data.items.filter((it) => !keys.includes(it.key))}
        sizeOf={(it) => onNode(it, n.id)}
        onAdd={(it) => add(n.id, it)} onRemove={(it) => remove(n.id, it)} />)
  })

  const effModes = Object.fromEntries(data.groups.map((g) => [g.id, modeOf(g)]))
  const showProfile = (pr) => { setEdits(pr.slots); setModes(pr.modes || {}); setViewing(pr.id) }
  return (
    <div className="lo">
      <Profiles data={profiles} plan={plan} modes={effModes} viewing={viewing}
        onShow={showProfile} onSaved={() => setBump((b) => b + 1)} />
      <div className="card card-slim">
        <div className="card-head">
          <span className="card-title">Plan a loadout</span>
          <button className="btn" disabled={!changed}
            onClick={() => { setEdits({}); setModes({}); setViewing(null) }}>Reset to what is loaded now</button>
        </div>
        <div className="card-sub" style={{ margin: 0 }}>
          Add or remove models per machine to see what fits. This only plans; nothing is loaded or stopped.
          The list holds every model FleetStat knows: seen running, set in config, or on disk on any machine.
          "measured" = seen loaded on that machine; "estimate from disk" = weights there × 1.2;
          "untested here" = size taken from another machine. None of these prove a model runs on that hardware.
          {changed ? ' Showing your plan (saved in this browser).' : ' Showing what is loaded now.'}
        </div>
      </div>
      <div className="lo-nodes">{cards}</div>
    </div>
  )
}
