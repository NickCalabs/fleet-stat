import React, { useEffect, useMemo, useState } from 'react'
import { usePoll } from '../api.js'
import { STATUS, INK, slotMap } from '../theme.js'

const gb = (mib) => (mib == null ? '—' : (mib / 1024).toFixed(mib >= 10240 ? 0 : 1) + ' GB')
const KEY = 'fleetstat-fit-plan'
const SOURCE_TEXT = { measured: 'measured', config: 'set in config', estimate: 'estimate from disk' }

function footprint(it, nodeId) {
  const here = it.per_node[nodeId]
  if (here) return { mem: here.mem_mib, source: here.source, here: true }
  return { mem: it.default_mem_mib, source: it.default_source, here: false }
}

function PlanCard({ node, keys, items, colors, onAdd, onRemove }) {
  const chosen = keys.map((k) => items[k]).filter(Boolean)
  const parts = chosen.map((it) => ({ it, ...footprint(it, node.id) }))
  const used = parts.reduce((a, p) => a + (p.mem || 0), 0)
  const total = node.total_mib || used || 1
  const over = used - total
  const unknown = parts.filter((p) => p.mem == null)
  const options = Object.values(items).filter((it) => !keys.includes(it.key))
  return (
    <div className="card">
      <div className="card-head">
        <span className="card-title">{node.label}</span>
        <span className="status" style={{ color: over > 0 ? STATUS.critical : STATUS.good }}>
          <span className="dot dot-sm" style={{ background: over > 0 ? STATUS.critical : STATUS.good }} />
          {over > 0 ? `over by ${gb(over)}` : `fits · ${gb(total - used)} free`}
        </span>
      </div>
      <div className="card-sub">{node.device}{node.unified ? ' · unified memory' : ''} · {gb(node.total_mib)}</div>
      <div className="lo-bar">
        {parts.map((p) => (
          <div key={p.it.key} className={`lo-seg ${p.here ? '' : 'lo-seg-guess'}`}
            style={{ flexGrow: p.mem || 0, background: colors[p.it.key] || INK.muted }}
            title={`${p.it.label}: ${gb(p.mem)}`}>
            {(p.mem || 0) / Math.max(total, used) > 0.12 && <span>{p.it.label} · {gb(p.mem)}</span>}
          </div>
        ))}
        {over < 0 && <div className="lo-seg lo-seg-free" style={{ flexGrow: -over }} />}
      </div>
      {parts.map((p) => (
        <div key={p.it.key} className="lo-block">
          <span className="lo-swatch" style={{ background: colors[p.it.key] || INK.muted }} />
          <span className="lo-name">{p.it.label}</span>
          <span className="kv-val">{gb(p.mem)}</span>
          <span className="chip chip-muted" title={p.here ? '' : 'Footprint taken from another machine'}>
            {p.mem == null ? 'size unknown' : p.here ? SOURCE_TEXT[p.source] : 'untested here'}
          </span>
          {p.it.tok_s && <span className="kv-val">~{Math.round(p.it.tok_s)} tok/s</span>}
          {p.it.cluster_nodes && <span className="chip chip-muted">spans {p.it.cluster_nodes.join(' + ')}</span>}
          {!p.it.on_disk.includes(node.id) && p.it.on_disk.length > 0 && !p.here &&
            <span className="chip chip-muted">not on disk here</span>}
          <button className="lo-x" onClick={() => onRemove(node.id, p.it)} title="Remove">×</button>
          {p.it.note && <div className="card-sub lo-note">{p.it.note}</div>}
        </div>
      ))}
      {unknown.length > 0 && <div className="card-sub">Sizes unknown for {unknown.map((p) => p.it.label).join(', ')}.</div>}
      <select className="lo-add" value="" onChange={(e) => e.target.value && onAdd(node.id, items[e.target.value])}>
        <option value="">+ add a model or job…</option>
        {options.map((it) => {
          const f = footprint(it, node.id)
          return <option key={it.key} value={it.key}>
            {it.label} — {gb(f.mem)}{f.here ? '' : ' (untested here)'}
          </option>
        })}
      </select>
    </div>
  )
}

export default function Fit() {
  const { data, stale } = usePoll('/api/fit', 60000)
  // Only machines you changed are stored; the rest always show what is loaded now.
  const [edits, setEdits] = useState(() => {
    try { return JSON.parse(localStorage.getItem(KEY)) || {} } catch { return {} }
  })
  useEffect(() => { localStorage.setItem(KEY, JSON.stringify(edits)) }, [edits])
  const current = useMemo(() => data
    ? Object.fromEntries(data.nodes.map((n) => [n.id, n.current])) : {}, [data])
  const plan = { ...current, ...edits }
  if (!data) return <div className="empty">{stale ? 'Fit data unavailable.' : 'Loading…'}</div>

  const items = Object.fromEntries(data.items.map((i) => [i.key, i]))
  // Colour slots go to what is placed first, so the bars stay distinct.
  const placed = [...new Set(data.nodes.flatMap((n) => plan[n.id] || []))]
    .filter((k) => items[k]?.kind === 'model')
  const colors = slotMap([...placed, ...data.items.map((i) => i.key).filter((k) => !placed.includes(k))])
  const nodesOf = (nodeId, it) => (it.cluster_nodes && it.cluster_nodes.includes(nodeId)
    ? it.cluster_nodes : [nodeId])
  const add = (nodeId, it) => setEdits((e) => {
    const next = { ...e }
    nodesOf(nodeId, it).forEach((n) => { next[n] = [...new Set([...(plan[n] || []), it.key])] })
    return next
  })
  const remove = (nodeId, it) => setEdits((e) => {
    const next = { ...e }
    nodesOf(nodeId, it).forEach((n) => { next[n] = (plan[n] || []).filter((k) => k !== it.key) })
    return next
  })
  const changed = Object.keys(edits).some((n) =>
    JSON.stringify([...edits[n]].sort()) !== JSON.stringify([...(current[n] || [])].sort()))
  return (
    <div className="lo">
      <div className="card card-slim">
        <div className="card-head">
          <span className="card-title">Plan a loadout</span>
          <button className="btn" disabled={!changed} onClick={() => setEdits({})}>Reset to what is loaded now</button>
        </div>
        <div className="card-sub" style={{ margin: 0 }}>
          Add or remove models per machine to see what fits. This only plans; nothing is loaded or stopped.
          Sizes are measured when FleetStat has seen the model running there, else estimated from the weights on disk.
          {changed ? ' Showing your plan (saved in this browser).' : ' Showing what is loaded now.'}
        </div>
      </div>
      <div className="lo-nodes">
        {data.nodes.map((n) => (
          <PlanCard key={n.id} node={n} keys={plan[n.id] || []} items={items} colors={colors}
            onAdd={add} onRemove={remove} />
        ))}
      </div>
    </div>
  )
}
