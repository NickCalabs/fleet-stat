import React from 'react'
import { usePoll } from '../api.js'
import { STATUS, INK, slotMap } from '../theme.js'

const gb = (mib) => (mib == null ? '—' : (mib / 1024).toFixed(mib >= 10240 ? 0 : 1) + ' GB')

function jobText(j) {
  const s = j.status || {}
  const parts = []
  if (s.name) parts.push(s.name)
  if (s.course != null && s.of != null) parts.push(`${s.course}/${s.of}`)
  if (s.batch) parts.push(`batch ${s.batch}`)
  return parts.join(' · ')
}

function Bar({ dev, colors }) {
  const total = dev.mem_total_mib || dev.mem_used_mib || 1
  const sumBlocks = dev.blocks.reduce((a, b) => a + b.mem_mib, 0)
  const other = Math.max(0, (dev.mem_used_mib || 0) - sumBlocks)
  const free = Math.max(0, total - (dev.mem_used_mib || 0))
  return (
    <div className="lo-bar" role="img"
      aria-label={dev.blocks.map((b) => `${b.label} ${gb(b.mem_mib)}`).join(', ') + `, free ${gb(free)}`}>
      {dev.blocks.map((b) => (
        <div key={b.label} className={`lo-seg ${b.up === false ? 'lo-seg-down' : ''}`}
          style={{ flexGrow: b.mem_mib, background: colors[b.model || b.label] || INK.muted }}
          title={`${b.label}: ${gb(b.mem_mib)}`}>
          {b.mem_mib / total > 0.12 && <span>{b.label} · {gb(b.mem_mib)}</span>}
        </div>
      ))}
      {other / total > 0.01 && (
        <div className="lo-seg lo-seg-other" style={{ flexGrow: other }} title={`other: ${gb(other)}`} />
      )}
      {dev.mem_total_mib && (
        <div className="lo-seg lo-seg-free" style={{ flexGrow: free }}
          title={`free: ${gb(free)}`}>
          {free / total > 0.1 && <span>free {gb(free)}</span>}
        </div>
      )}
    </div>
  )
}

function Block({ b, color }) {
  const busy = (b.running || 0) > 0
  const aliases = b.aliases.filter((a) => a !== b.label)
  const st = b.kind !== 'model' ? null
    : b.up === false ? { c: STATUS.critical, t: 'down' }
    : busy ? { c: STATUS.good, t: `generating (${b.running})` } : { c: STATUS.good, t: 'idle' }
  return (
    <div className="lo-block">
      <span className="lo-swatch" style={{ background: color || INK.muted }} />
      <span className="lo-name">{b.label}</span>
      <span className="kv-val">{gb(b.mem_mib)}</span>
      {st && <span className="status"><span className="dot dot-sm" style={{ background: st.c }} />{st.t}</span>}
      {b.gen_tps > 0.5 && <span className="kv-val">{Math.round(b.gen_tps)} tok/s</span>}
      {b.ct && b.ct !== b.label && <span className="chip chip-muted">{b.ct}</span>}
      {aliases.length > 0 && (
        <span className="lo-aliases">
          {aliases.map((a) => <span key={a} className={`chip ${b.up === false ? 'chip-down' : 'chip-muted'}`}>{a}</span>)}
        </span>
      )}
    </div>
  )
}

function NodeRow({ n, colors }) {
  return (
    <div className={`card ${n.stale ? 'card-down' : ''}`}>
      <div className="card-head">
        <span className="card-title">{n.label}</span>
        <span className="chips">
          {n.profile && <span className="chip chip-live" title="buddha-mode profile">profile: {n.profile.name}</span>}
          {n.profile?.auto_return && <span className="chip chip-muted">auto-return {n.profile.auto_return}</span>}
          {n.link && (n.link.linked
            ? <span className="chip chip-live" title="One model split across these machines (tensor parallel)">linked with {n.link.peers.join(', ')} · {n.link.models.join(', ')}</span>
            : <span className="chip chip-muted">not linked (can pair with {n.link.peers.join(', ')})</span>)}
          {n.stale && <span className="chip chip-down">no fresh report</span>}
        </span>
      </div>
      <div className="card-sub">{n.hw}</div>
      {n.devices.map((d, i) => (
        <div key={i} className="lo-dev">
          <div className="lo-dev-head">
            <span>{d.name}{d.unified && !/unified/i.test(d.device || d.name || '') ? ' · unified memory' : ''}</span>
            <span className="kv-val">
              {gb(d.mem_used_mib)} / {gb(d.mem_total_mib)}
              {d.util_pct != null && ` · ${Math.round(d.util_pct)}% busy`}
              {d.temp_c != null && ` · ${Math.round(d.temp_c)}°C`}
              {d.power_w != null && ` · ${Math.round(d.power_w)} W`}
            </span>
          </div>
          <Bar dev={d} colors={colors} />
          {d.blocks.map((b) => <Block key={b.label} b={b} color={colors[b.model || b.label]} />)}
          {d.blocks.length === 0 && <div className="card-sub">nothing loaded</div>}
        </div>
      ))}
      {n.jobs.map((j) => (
        <div key={j.label} className="lo-block">
          <span className="status"><span className="dot dot-sm"
            style={{ background: j.active ? STATUS.good : INK.muted }} />{j.label}</span>
          <span className="card-sub" style={{ margin: 0 }}>{j.active ? jobText(j) || 'running' : 'idle'}</span>
        </div>
      ))}
    </div>
  )
}

export default function Loadout({ config }) {
  const { data, stale } = usePoll('/api/loadout', 10000)
  const { data: prof } = usePoll('/api/profiles', 30000)
  const activeProfile = prof?.profiles.find((p) => p.active)
  if (!data) return <div className="empty">{stale ? 'Loadout unavailable.' : 'Loading…'}</div>
  const names = [...(config?.models || []).map((m) => m.name)]
  data.nodes.forEach((n) => n.devices.forEach((d) => d.blocks.forEach((b) => {
    const k = b.model || b.label
    if (!names.includes(k)) names.push(k)
  })))
  const colors = slotMap(names)
  return (
    <div className="lo">
      {prof && (
        <div className="chips">
          <span className={`chip ${activeProfile ? 'chip-live' : 'chip-muted'}`}
            title="Fleet profiles are listed on the Fit tab">
            fleet profile: {activeProfile ? activeProfile.name : 'custom (no profile matches)'}
          </span>
        </div>
      )}
      {data.collector.stale && (
        <div className="card card-slim"><span className="card-sub" style={{ margin: 0 }}>
          GPU collector has not reported recently. Per-process memory needs
          clients/collector/collect-gpus.py on a cron.</span></div>
      )}
      <div className="lo-nodes">
        {data.nodes.map((n) => <NodeRow key={n.id} n={n} colors={colors} />)}
      </div>
      {data.aliases_down.length > 0 && (
        <div className="card card-slim">
          <div className="card-head"><span className="card-title">Aliases not answering</span></div>
          <div className="chips">
            {data.aliases_down.map((a) => <span key={a} className="chip chip-down">{a}</span>)}
          </div>
          <div className="card-sub" style={{ margin: 0 }}>LiteLLM routes these to a server that is not up right now.</div>
        </div>
      )}
    </div>
  )
}
