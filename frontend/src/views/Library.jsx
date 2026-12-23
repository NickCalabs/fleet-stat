import React, { useMemo, useState } from 'react'
import { usePoll } from '../api.js'
import { STATUS, INK } from '../theme.js'
import { fmtGB, fmtAgo, fmtNum } from '../format.js'

// Library: every model the fleet has, what we use, and how they score.
// Three views: Models (inventory + use), Experiments (our tests), Benchmarks (public).

const TAGS = ['', 'testing', 'keep', 'prune']
const ENGINE = { vllm: 'vLLM', 'llama.cpp': 'llama.cpp', ollama: 'ollama', comfyui: 'ComfyUI', openai: 'OpenAI-compatible server' }
const gbMib = (mib) => (mib == null ? '—' : (mib / 1024).toFixed(mib >= 10240 ? 0 : 1) + ' GB')
const pretty = (s) => (s || '').replace(/[-_]+/g, ' ').replace(/\b(\w)/, (c) => c.toUpperCase())

function dotColor(m) {
  if (m.running.length) return STATUS.good
  if (m.kind === 'routed') return STATUS.critical
  return INK.muted
}

function subline(m) {
  const id = m.identity || {}
  const disk = m.disk[0] || {}
  const parts = [ENGINE[m.engine] || m.engine, id.params || disk.params, id.quant || disk.quant]
  if (m.kind === 'retired') parts.push('no longer served')
  if (m.kind === 'routed') parts.push('LiteLLM routes it, but nothing answers')
  return parts.filter(Boolean).join(' · ')
}

function where(m) {
  if (m.running.length) {
    const mems = m.running.map((n) => m.footprint?.[n])
    const same = mems.every((x) => x && Math.abs(x - mems[0]) < 1024)
    if (m.running.length > 1 && same) return { main: m.running.join(' + '), sub: `${gbMib(mems[0])} GPU memory each` }
    return { main: m.running.join(', '), sub: mems[0] ? `${gbMib(mems[0])} GPU memory` : 'loaded' }
  }
  if (m.disk_nodes.length) return { main: 'not loaded', sub: `on disk: ${m.disk_nodes.join(', ')} · ${fmtGB(m.disk_bytes)}`, muted: true }
  return { main: '—', muted: true }
}

function Section({ title, count, open: initial, children }) {
  const [open, setOpen] = useState(initial)
  return (
    <div className="lb-section">
      <button className="lb-section-head" onClick={() => setOpen(!open)}>
        <span className="md-caret">{open ? '▾' : '▸'}</span>{title}<span className="lb-count">{count}</span>
      </button>
      {open && children}
    </div>
  )
}

function TagSelect({ d, onTag }) {
  const v = d.status && d.status !== 'untested' ? d.status : ''
  return (
    <select className="lb-tag" value={v} title="Your tag for this copy"
      onChange={(e) => onTag(d.node, d.id, e.target.value || 'untested', d.notes || '')}>
      {TAGS.map((t) => <option key={t} value={t}>{t || 'tag…'}</option>)}
    </select>
  )
}

function ModelDetail({ m, onTag }) {
  const u = m.usage
  const harn = u ? Object.entries(u.harnesses || {}).sort((a, b) => b[1] - a[1]) : []
  const exps = groupBy(m.evals, (e) => e.suite)
  const pubCats = groupBy(m.public, (e) => e.category)
  return (
    <div className="lb-detail">
      <dl className="lb-facts">
        {m.identity?.repo && <><dt>Model</dt><dd>{m.identity.repo}</dd></>}
        {m.hf && <><dt>Hugging Face</dt><dd><a href={m.hf.url} target="_blank" rel="noreferrer">{m.hf.repo}</a>
          {m.hf.base_model && <span className="lb-muted"> · built on {m.hf.base_model}</span>}
          {m.hf.license && <span className="lb-muted"> · {m.hf.license} license</span>}</dd></>}
        <dt>Weights</dt>
        <dd>{m.disk.length === 0 ? <span className="lb-muted">not on any disk FleetStat scans</span> :
          m.disk.map((d) => (
            <div key={d.node + d.id} className="lb-disk">
              <b>{d.node}</b><span className="lb-muted lb-ellipsis" title={d.path}>{d.id}</span>
              <span>{fmtGB(d.size_bytes)}</span><TagSelect d={d} onTag={onTag} />
            </div>))}</dd>
        {Object.keys(m.footprint || {}).length > 0 && <><dt>When loaded</dt>
          <dd>{Object.entries(m.footprint).map(([n, v]) => `${gbMib(v)} of GPU memory on ${n}`).join(' · ')}</dd></>}
        <dt>Tokens out</dt>
        <dd>{!u ? <span className="lb-muted">never called through LiteLLM</span> : <>
          {fmtNum(u.out_24h)} today · {fmtNum(u.out_7d)} this week · {fmtNum(u.out_30d)} this month · <b>{fmtNum(u.out_all)}</b> all time
          <div className="lb-muted">{fmtNum(u.requests_all)} requests since {fmtAgo(u.first_used)}
            {harn.length > 0 && <> · this month mostly from {harn.slice(0, 3).map(([h, n]) => `${h} (${fmtNum(n)})`).join(', ')}</>}</div></>}</dd>
      </dl>
      {Object.keys(exps).length > 0 && (
        <div>
          <h4>Our tests</h4>
          {Object.entries(exps).map(([suite, rows]) => (
            <div key={suite} className="lb-mini">
              <span className="lb-mini-title">{pretty(suite)}</span>
              {rows.map((e) => (
                <span key={e.id} className="lb-kv" title={[e.run_by, e.notes].filter(Boolean).join(' — ')}>
                  {e.metric} <b>{fmtScore(e)}</b></span>))}
            </div>))}
        </div>)}
      {m.public.length > 0 && (
        <div>
          <h4>Published benchmarks{m.public[0].via_base ? ` (from ${m.public[0].via_base})` : ''}</h4>
          {Object.entries(pubCats).map(([cat, rows]) => (
            <div key={cat} className="lb-mini">
              <span className="lb-mini-title">{cat}</span>
              {rows.map((e) => <span key={e.id} className="lb-kv">{e.suite} <b>{e.score}</b></span>)}
            </div>))}
        </div>)}
    </div>
  )
}

function groupBy(xs, fn) {
  const out = {}
  xs.forEach((x) => { const k = fn(x) || 'Other'; (out[k] = out[k] || []).push(x) })
  return out
}

function fmtScore(e) {
  const v = Math.abs(e.score) >= 100 ? Math.round(e.score) : e.score
  return e.unit ? (e.unit === '%' ? `${v}%` : `${v} ${e.unit}`) : `${v}`
}

function ModelsTable({ rows, open, setOpen, onTag, maxOut }) {
  return (
    <table className="lb-table">
      <thead><tr><th>Model</th><th>Running on</th><th className="num">Tokens out, 30 days</th>
        <th className="num">Last used</th><th className="num">Speed</th><th className="num">Results</th></tr></thead>
      <tbody>
        {rows.map((m) => {
          const u = m.usage || {}
          const w = where(m)
          const isOpen = open === m.key
          const results = [m.evals.length && `${new Set(m.evals.map((e) => e.suite)).size} of our tests`,
            m.public.length && `${m.public.length} published`].filter(Boolean)
          return (
            <React.Fragment key={m.key}>
              <tr className={`lb-row ${isOpen ? 'lb-open' : ''}`} onClick={() => setOpen(isOpen ? null : m.key)}>
                <td>
                  <div className="lb-name"><span className="dot" style={{ background: dotColor(m) }} />
                    <span className="lb-ellipsis" title={m.name}>{m.name}</span></div>
                  <div className="lb-sub">{subline(m)}</div>
                </td>
                <td><div className={w.muted ? 'lb-muted' : ''}>{w.main}</div>{w.sub && <div className="lb-sub">{w.sub}</div>}</td>
                <td className="num">
                  {u.out_30d ? <div className="lb-use"><div className="lb-usebar"><span style={{ width: `${(u.out_30d / maxOut) * 100}%` }} /></div>{fmtNum(u.out_30d)}</div>
                    : <span className="lb-muted">—</span>}
                  {u.out_all ? <div className="lb-sub">{fmtNum(u.out_all)} all time</div> : null}
                </td>
                <td className="num">{u.last_used ? fmtAgo(u.last_used) : <span className="lb-muted">—</span>}</td>
                <td className="num">{m.tok_s ? `${Math.round(m.tok_s)} tok/s` : <span className="lb-muted">—</span>}</td>
                <td className="num lb-sub-num">{results.length ? results.join(' · ') : <span className="lb-muted">—</span>}</td>
              </tr>
              {isOpen && <tr><td colSpan={6} className="lb-detail-cell"><ModelDetail m={m} onTag={onTag} /></td></tr>}
            </React.Fragment>)
        })}
      </tbody>
    </table>
  )
}

function ModelsView({ data, onTag }) {
  const [open, setOpen] = useState(null)
  const byOut = (a, b) => (((b.usage || {}).out_30d || 0) - ((a.usage || {}).out_30d || 0))
    || (b.running.length - a.running.length) || a.name.localeCompare(b.name)
  const served = data.models.filter((m) => m.kind === 'served').sort(byOut)
  const disk = data.models.filter((m) => m.kind === 'disk').sort((a, b) => b.public.length - a.public.length || b.disk_bytes - a.disk_bytes)
  const past = data.models.filter((m) => m.kind === 'retired' || m.kind === 'routed').sort(byOut)
  const maxOut = Math.max(1, ...data.models.map((m) => (m.usage || {}).out_30d || 0))
  const props = { open, setOpen, onTag, maxOut }
  return (
    <>
      <Section title="Served by the fleet" count={served.length} open><ModelsTable rows={served} {...props} /></Section>
      <Section title="On disk, not served" count={disk.length} open={false}><ModelsTable rows={disk} {...props} /></Section>
      {past.length > 0 && <Section title="Retired or not answering" count={past.length} open={false}><ModelsTable rows={past} {...props} /></Section>}
    </>
  )
}

function ExperimentsView({ data }) {
  const [cat, setCat] = useState('All')
  const all = data.models.flatMap((m) => m.evals.map((e) => ({ ...e, _model: m.name })))
  if (!all.length) return <div className="lb-empty">No test results yet. Agents and harnesses post them to <code>POST /api/evals</code>.</div>
  const cats = ['All', ...new Set(all.map((e) => e.category))]
  const shown = all.filter((e) => cat === 'All' || e.category === cat)
  const exps = groupBy(shown, (e) => e.suite)
  return (
    <>
      <div className="seg lb-filter">
        {cats.map((c) => <button key={c} className={`seg-btn ${cat === c ? 'seg-on' : ''}`} onClick={() => setCat(c)}>{c}</button>)}
      </div>
      <div className="lb-cards">
        {Object.entries(exps).sort((a, b) => Math.max(...b[1].map((e) => e.ts)) - Math.max(...a[1].map((e) => e.ts))).map(([suite, rows]) => {
          const metrics = [...new Map(rows.map((e) => [e.metric, e])).values()]
          const models = [...new Set(rows.map((e) => e._model))]
          const cell = (mdl, met) => rows.filter((e) => e._model === mdl && e.metric === met).sort((a, b) => b.ts - a.ts)[0]
          const best = Object.fromEntries(metrics.map((mt) => {
            const vals = models.map((md) => cell(md, mt.metric)?.score).filter((v) => v != null)
            return [mt.metric, vals.length > 1 ? (mt.higher_better === 0 ? Math.min(...vals) : Math.max(...vals)) : null]
          }))
          const by = [...new Set(rows.map((e) => e.run_by).filter(Boolean))]
          return (
            <div key={suite} className={`card lb-exp ${metrics.length >= 3 ? 'lb-wide' : ''}`}>
              <div className="card-head"><span className="card-title">{pretty(suite)}</span>
                <span className="lb-muted lb-small">{rows[0].category}</span></div>
              <div className="lb-sub">{models.length} model{models.length === 1 ? '' : 's'} · last run {fmtAgo(Math.max(...rows.map((e) => e.ts)))}{by.length ? ` · by ${by.join(', ')}` : ''}</div>
              <div className="md-scroll">
                <table className="lb-table lb-matrix">
                  <thead><tr><th></th>{metrics.map((mt) => (
                    <th key={mt.metric} className="num" title={mt.higher_better === 0 ? 'lower is better' : 'higher is better'}>
                      {mt.metric}{mt.higher_better === 0 ? ' ↓' : ''}</th>))}</tr></thead>
                  <tbody>{models.map((md) => (
                    <tr key={md}><td className="lb-ellipsis" title={md}>{md}</td>{metrics.map((mt) => {
                      const e = cell(md, mt.metric)
                      const isBest = e && best[mt.metric] != null && e.score === best[mt.metric]
                      return <td key={mt.metric} className="num" title={e ? [e.n && `n=${e.n}`, e.notes].filter(Boolean).join(' — ') : ''}
                        style={isBest ? { color: STATUS.good, fontWeight: 650 } : null}>{e ? fmtScore(e) : <span className="lb-muted">—</span>}</td>
                    })}</tr>))}</tbody>
                </table>
              </div>
            </div>)
        })}
      </div>
    </>
  )
}

function BenchmarksView({ data }) {
  const [withDisk, setWithDisk] = useState(false)
  const cols = data.models.filter((m) => m.public.length && (m.kind === 'served' || withDisk))
  const byCat = {}
  cols.forEach((m) => m.public.forEach((e) => {
    const key = e.suite.toLowerCase().replace(/\(.*?\)/g, '').replace(/[^a-z0-9.]+/g, ' ').trim()
    const c = (byCat[e.category] = byCat[e.category] || {})
    const r = (c[key] = c[key] || { name: e.suite, scores: {} })
    r.scores[m.name] = r.scores[m.name] || e
  }))
  const order = ['Coding', 'Agents & tool use', 'Reasoning & math', 'Instruction following', 'Knowledge & language', 'Vision & documents', 'Safety & refusals', 'Other']
  return (
    <>
      <div className="lb-bar">
        <span className="lb-muted lb-small">Scores the model makers publish on Hugging Face, grouped by task. Benchmarks several models report come first; best per row in green. ° = taken from the base model (an uncensored or quantized build can differ).</span>
        <label className="lb-small"><input type="checkbox" checked={withDisk} onChange={(e) => setWithDisk(e.target.checked)} /> include models on disk, not served</label>
      </div>
      {order.filter((c) => byCat[c]).map((c) => {
        const rows = Object.values(byCat[c]).sort((a, b) =>
          Object.keys(b.scores).length - Object.keys(a.scores).length || a.name.localeCompare(b.name))
        if (!rows.length) return null
        const used = cols.filter((m) => rows.some((r) => r.scores[m.name]))
        return (
          <div key={c} className="card lb-exp">
            <div className="card-head"><span className="card-title">{c}</span><span className="lb-muted lb-small">{rows.length} benchmark{rows.length === 1 ? '' : 's'}</span></div>
            <div className="md-scroll">
              <table className="lb-table lb-matrix">
                <thead><tr><th></th>{used.map((m) => <th key={m.name} className="num lb-colname" title={m.name}>{m.name}</th>)}</tr></thead>
                <tbody>{rows.map((r) => {
                  const lower = /lower is better/i.test(r.name)
                  const vals = Object.values(r.scores).map((e) => e.score)
                  const best = vals.length < 2 ? null : lower ? Math.min(...vals) : Math.max(...vals)
                  return (
                    <tr key={r.name}><td className="lb-ellipsis" title={r.name}>{r.name}</td>{used.map((m) => {
                      const e = r.scores[m.name]
                      return <td key={m.name} className="num" style={e && e.score === best ? { color: STATUS.good, fontWeight: 650 } : null}>
                        {e ? <>{e.score}{e.via_base ? '°' : ''}</> : <span className="lb-muted">—</span>}</td>
                    })}</tr>)
                })}</tbody>
              </table>
            </div>
          </div>)
      })}
    </>
  )
}

export default function Library() {
  const [bump, setBump] = useState(0)
  const [view, setView] = useState('models')
  const { data, stale } = usePoll(`/api/models?b=${bump}`, 30000)
  const onTag = async (node, model_id, status, notes) => {
    await fetch('/api/library/tag', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ node, model_id, status, notes }) })
    setBump((b) => b + 1)
  }
  if (!data) return <div className="muted-note">{stale ? 'Library unavailable.' : 'loading…'}</div>
  const nTests = new Set(data.models.flatMap((m) => m.evals.map((e) => e.suite))).size
  return (
    <div className={`lb ${stale ? 'stale' : ''}`}>
      <div className="lb-bar">
        <span className="seg">
          {[['models', 'Models'], ['experiments', `Our tests (${nTests})`], ['benchmarks', 'Published benchmarks']].map(([k, l]) => (
            <button key={k} className={`seg-btn ${view === k ? 'seg-on' : ''}`} onClick={() => setView(k)}>{l}</button>))}
        </span>
      </div>
      {view === 'models' && <ModelsView data={data} onTag={onTag} />}
      {view === 'experiments' && <ExperimentsView data={data} />}
      {view === 'benchmarks' && <BenchmarksView data={data} />}
    </div>
  )
}
