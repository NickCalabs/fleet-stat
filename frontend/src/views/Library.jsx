import React, { useMemo, useState } from 'react'
import { usePoll } from '../api.js'
import { STATUS, SERIES, INK } from '../theme.js'
import { fmtGB, fmtAgo, fmtNum } from '../format.js'

// Library = every model the fleet has: on disk, running, used, measured, scored.

const TAGS = ['untested', 'testing', 'keep', 'prune']
const TAG_COLOR = { keep: STATUS.good, testing: SERIES[0], prune: STATUS.warning, untested: '#898781' }
const KIND = {
  served: { label: 'served', cls: 'chip-live' },
  disk: { label: 'on disk only', cls: 'chip-muted' },
  routed: { label: 'routed, not answering', cls: 'chip-down' },
  retired: { label: 'retired', cls: 'chip-muted' },
}
const gbMib = (mib) => (mib == null ? '—' : (mib / 1024).toFixed(mib >= 10240 ? 0 : 1) + ' GB')
const SORTS = {
  out_30d: { label: 'output tokens, 30 days', fn: (m) => -((m.usage || {}).out_30d || 0) },
  out_all: { label: 'output tokens, all time', fn: (m) => -((m.usage || {}).out_all || 0) },
  last_used: { label: 'last used', fn: (m) => -((m.usage || {}).last_used || 0) },
  size: { label: 'size on disk', fn: (m) => -(m.disk_bytes || 0) },
  scores: { label: 'most scores', fn: (m) => -(m.evals.length * 100 + m.public.length) },
  name: { label: 'name', fn: (m) => m.name.toLowerCase() },
}
const FILTERS = {
  all: () => true,
  running: (m) => m.running.length > 0,
  served: (m) => m.kind === 'served',
  disk: (m) => m.kind === 'disk',
  past: (m) => m.kind === 'retired' || m.kind === 'routed',
}

function suiteKey(s) {
  return (s || '').toLowerCase().replace(/\(.*?\)/g, '').replace(/[^a-z0-9.]+/g, ' ').trim()
}

function Tag({ d, onTag }) {
  const [editing, setEditing] = useState(false)
  const [notes, setNotes] = useState(d.notes || '')
  const status = d.status || 'untested'
  const cycle = () => onTag(d.node, d.id, TAGS[(TAGS.indexOf(status) + 1) % TAGS.length], d.notes || '')
  const save = () => { setEditing(false); if (notes !== (d.notes || '')) onTag(d.node, d.id, status, notes) }
  return (
    <>
      <td><button className="status-pill" title="click to cycle" onClick={cycle}
        style={{ color: TAG_COLOR[status], borderColor: TAG_COLOR[status] }}>{status}</button></td>
      <td className="lib-notes" onClick={() => !editing && setEditing(true)}>
        {editing
          ? <input autoFocus value={notes} onChange={(e) => setNotes(e.target.value)}
              onBlur={save} onKeyDown={(e) => e.key === 'Enter' && save()} />
          : (d.notes || <span style={{ color: INK.muted }}>add note…</span>)}
      </td>
    </>
  )
}

function Detail({ m, onTag }) {
  const u = m.usage
  const harn = u ? Object.entries(u.harnesses || {}).sort((a, b) => b[1] - a[1]) : []
  return (
    <div className="md-detail">
      {m.identity && (
        <div className="card-sub" style={{ margin: 0 }}>
          {[m.identity.repo, m.identity.params, m.identity.active, m.identity.quant, m.identity.arch].filter(Boolean).join(' · ')}
        </div>
      )}
      {m.hf && (
        <div className="card-sub" style={{ margin: 0 }}>
          Hugging Face: <a href={m.hf.url} target="_blank" rel="noreferrer">{m.hf.repo}</a>
          {m.hf.base_model && <> · base {m.hf.base_model}</>}
          {m.hf.license && <> · {m.hf.license}</>}
          {m.hf.downloads != null && <> · {fmtNum(m.hf.downloads)} downloads</>}
        </div>
      )}
      <div className="md-stack">
        <section>
          <h4>On disk</h4>
          {m.disk.length === 0 ? <div className="card-sub">Not found on any disk FleetStat scans.</div> : (
            <table className="totals md-table"><tbody>
              {m.disk.map((d) => (
                <tr key={d.node + d.id}>
                  <td>{d.node}</td>
                  <td className="md-path" title={d.path}>{d.id}</td>
                  <td>{fmtGB(d.size_bytes)}</td>
                  <td>{d.quant || ''}</td>
                  <Tag d={d} onTag={onTag} />
                </tr>))}
            </tbody></table>)}
        </section>
        <section>
          <h4>Use</h4>
          {!u ? <div className="card-sub">No requests through LiteLLM yet.</div> : (
            <div className="kv-grid">
              <span className="kv"><span className="kv-label">out 24h</span><span className="kv-val">{fmtNum(u.out_24h)}</span></span>
              <span className="kv"><span className="kv-label">out 7d</span><span className="kv-val">{fmtNum(u.out_7d)}</span></span>
              <span className="kv"><span className="kv-label">out 30d</span><span className="kv-val">{fmtNum(u.out_30d)}</span></span>
              <span className="kv"><span className="kv-label">out all time</span><span className="kv-val">{fmtNum(u.out_all)}</span></span>
              <span className="kv"><span className="kv-label">prompt tokens</span><span className="kv-val">{fmtNum(u.in_all)}</span></span>
              <span className="kv"><span className="kv-label">requests</span><span className="kv-val">{fmtNum(u.requests_all)}</span></span>
              <span className="kv"><span className="kv-label">first used</span><span className="kv-val">{u.first_used ? fmtAgo(u.first_used) : '—'}</span></span>
              {harn.length > 0 && <span className="kv"><span className="kv-label">30d by harness</span>
                <span className="kv-val">{harn.slice(0, 5).map(([h, n]) => `${h} ${fmtNum(n)}`).join(' · ')}</span></span>}
            </div>)}
          {Object.keys(m.footprint || {}).length > 0 && (
            <div className="card-sub" style={{ margin: '6px 0 0' }}>
              GPU memory when loaded: {Object.entries(m.footprint).map(([n, v]) => `${n} ${gbMib(v)}`).join(' · ')}
            </div>)}
        </section>
      </div>
      <section>
        <h4>Our evals</h4>
        {m.evals.length === 0
          ? <div className="card-sub">None yet. Harnesses and agents post results to <code>POST /api/evals</code>.</div>
          : <table className="totals md-table"><thead><tr><th>suite</th><th>metric</th><th>score</th><th>n</th><th>by</th><th>when</th><th>notes</th></tr></thead><tbody>
              {m.evals.map((e) => (
                <tr key={e.id}><td>{e.suite}</td><td>{e.metric}</td><td className="num">{e.score}{e.unit ? ' ' + e.unit : ''}</td>
                  <td>{e.n ?? ''}</td><td>{e.run_by || ''}</td><td>{fmtAgo(e.ts)}</td>
                  <td className="lib-notes">{e.url ? <a href={e.url} target="_blank" rel="noreferrer">{e.notes || 'link'}</a> : e.notes}</td></tr>))}
            </tbody></table>}
      </section>
      <section>
        <h4>Public benchmarks</h4>
        {m.public.length === 0
          ? <div className="card-sub">No scores on its Hugging Face card{m.hf?.base_model ? ' or its base model’s' : ''}.</div>
          : <>
              {m.public[0].via_base && <div className="card-sub" style={{ margin: '0 0 6px' }}>
                From the base model <b>{m.public[0].via_base}</b>; this build (quantized / uncensored) may score differently.</div>}
              <div className="md-scores">
                {m.public.map((e) => (
                  <span key={e.id} className="md-score" title={e.notes || ''}><span>{e.suite}</span><b>{e.score}</b></span>))}
              </div>
            </>}
      </section>
    </div>
  )
}

function Compare({ models }) {
  // Suites where at least two fleet models have a score (ours or public).
  const served = models.filter((m) => m.kind === 'served' && (m.evals.length || m.public.length))
  const table = {}
  served.forEach((m) => {
    ;[...m.public, ...m.evals].forEach((e) => {
      const metric = e.metric && e.metric !== 'score' ? e.metric : ''
      const k = suiteKey(e.suite) + '|' + suiteKey(metric)
      if (!suiteKey(e.suite)) return
      table[k] = table[k] || { name: e.suite + (metric ? ` · ${metric}` : ''),
        unit: e.unit || '', lowerBetter: e.higher_better === 0, scores: {} }
      const prev = table[k].scores[m.name]
      if (!prev || e.source === 'fleet') table[k].scores[m.name] = { v: e.score, ours: e.source === 'fleet', base: e.via_base }
    })
  })
  const rows = Object.values(table).filter((r) => Object.keys(r.scores).length >= 2)
  if (!rows.length) return null
  const cols = served.filter((m) => rows.some((r) => r.scores[m.name]))
  return (
    <div className="panel">
      <div className="panel-head"><h3>How they stack up</h3>
        <span className="filter-right">benchmarks at least two of our models have a score on · ★ = our eval, ° = base model's card</span></div>
      <div className="md-scroll">
        <table className="totals md-table">
          <thead><tr><th>benchmark</th>{cols.map((m) => <th key={m.name} className="num">{m.name}</th>)}</tr></thead>
          <tbody>{rows.map((r) => {
            const vals = Object.values(r.scores).map((s) => s.v)
            const best = r.lowerBetter ? Math.min(...vals) : Math.max(...vals)
            return (
              <tr key={r.name}><td>{r.name}</td>{cols.map((m) => {
                const s = r.scores[m.name]
                return <td key={m.name} className="num" style={s && s.v === best ? { color: STATUS.good, fontWeight: 600 } : null}>
                  {s ? <>{s.v}{r.unit && r.unit !== '%' ? ' ' + r.unit : r.unit}{s.ours ? ' ★' : s.base ? '°' : ''}</> : '—'}</td>
              })}</tr>)
          })}</tbody>
        </table>
      </div>
    </div>
  )
}

export default function Library() {
  const [bump, setBump] = useState(0)
  const [open, setOpen] = useState(null)
  const [sort, setSort] = useState('out_30d')
  const [filter, setFilter] = useState('all')
  const { data, stale } = usePoll(`/api/models?b=${bump}`, 30000)
  const onTag = async (node, model_id, status, notes) => {
    await fetch('/api/library/tag', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ node, model_id, status, notes }) })
    setBump((b) => b + 1)
  }
  const rows = useMemo(() => {
    if (!data) return []
    const fn = SORTS[sort].fn
    return data.models.filter(FILTERS[filter]).sort((a, b) => {
      const x = fn(a), y = fn(b)
      return x < y ? -1 : x > y ? 1 : 0
    })
  }, [data, sort, filter])
  if (!data) return <div className="muted-note">{stale ? 'Library unavailable.' : 'loading…'}</div>
  const maxOut = Math.max(1, ...data.models.map((m) => (m.usage || {}).out_30d || 0))
  const counts = {
    all: data.models.length, running: data.models.filter(FILTERS.running).length,
    served: data.models.filter(FILTERS.served).length, disk: data.models.filter(FILTERS.disk).length,
    past: data.models.filter(FILTERS.past).length,
  }
  return (
    <div className={`lo ${stale ? 'stale' : ''}`}>
      <div className="md-bar">
        <span className="seg">
          {[['all', 'All'], ['running', 'Running'], ['served', 'Served'], ['disk', 'On disk only'], ['past', 'Retired / down']].map(([k, l]) => (
            <button key={k} className={`seg-btn ${filter === k ? 'seg-on' : ''}`} onClick={() => setFilter(k)}>{l} {counts[k]}</button>))}
        </span>
        <label className="card-sub md-sort">sort by{' '}
          <select value={sort} onChange={(e) => setSort(e.target.value)}>
            {Object.entries(SORTS).map(([k, v]) => <option key={k} value={k}>{v.label}</option>)}
          </select>
        </label>
      </div>
      <div className="panel">
        <div className="md-scroll">
          <table className="totals md-table md-main">
            <thead><tr>
              <th>model</th><th>where</th><th className="num">output tokens 30d</th><th className="num">all time</th>
              <th>last used</th><th className="num">speed</th><th className="num">scores</th>
            </tr></thead>
            <tbody>
              {rows.map((m) => {
                const u = m.usage || {}
                const k = KIND[m.kind] || KIND.disk
                const isOpen = open === m.key
                return (
                  <React.Fragment key={m.key}>
                    <tr className={`md-row ${isOpen ? 'md-open' : ''}`} onClick={() => setOpen(isOpen ? null : m.key)}>
                      <td><div className="md-name">
                        <span className="md-caret">{isOpen ? '▾' : '▸'}</span>
                        <span className="md-title" title={m.name}>{m.name}</span>
                        <span className={`chip ${k.cls} lib-chip`}>{k.label}</span>
                        {m.engine && <span className="chip chip-muted lib-chip">{m.engine}</span>}
                      </div></td>
                      <td className="md-where">
                        {m.running.map((n) => <span key={n} className="chip chip-live lib-chip" title="loaded now">● {n}{m.footprint?.[n] ? ' ' + gbMib(m.footprint[n]) : ''}</span>)}
                        {m.disk_nodes.filter((n) => !m.running.includes(n)).map((n) => <span key={n} className="chip chip-muted lib-chip" title="weights on disk">{n}</span>)}
                        {m.disk_bytes > 0 && <span className="card-sub md-size">{fmtGB(m.disk_bytes)}</span>}
                      </td>
                      <td className="num">
                        {u.out_30d ? <span className="md-out"><span className="md-outbar" style={{ width: `${(u.out_30d / maxOut) * 100}%` }} />{fmtNum(u.out_30d)}</span> : '—'}
                      </td>
                      <td className="num">{u.out_all ? fmtNum(u.out_all) : '—'}</td>
                      <td>{u.last_used ? fmtAgo(u.last_used) : '—'}</td>
                      <td className="num">{m.tok_s ? `${Math.round(m.tok_s)} tok/s` : '—'}</td>
                      <td className="num">
                        {m.evals.length > 0 && <span className="chip chip-live lib-chip" title="our evals">{m.evals.length} ours</span>}
                        {m.public.length > 0 && <span className="chip chip-muted lib-chip" title={m.public[0].via_base ? 'from base model card' : 'from model card'}>{m.public.length} public{m.public[0].via_base ? '°' : ''}</span>}
                        {!m.evals.length && !m.public.length && '—'}
                      </td>
                    </tr>
                    {isOpen && <tr className="md-detail-row"><td colSpan={7}><Detail m={m} onTag={onTag} /></td></tr>}
                  </React.Fragment>)
              })}
            </tbody>
          </table>
        </div>
      </div>
      <Compare models={data.models} />
    </div>
  )
}
