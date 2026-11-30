import { useEffect, useState } from 'react'
import { list, obj, str } from '@/lib/refinement'
import type { Obj } from '@/lib/refinement'
import { useChatStore } from '@/stores/chatStore'
import { PlotlyChart } from './PlotlyChart'

const objects = (v: unknown): Obj[] => list(v).map(obj).filter((x): x is Obj => !!x)
const value = (v: unknown): string => v == null ? '—' : typeof v === 'number' ? v.toPrecision(7) : typeof v === 'object' ? JSON.stringify(v) : String(v)
const cell = { padding: '7px 9px', borderBottom: '1px solid var(--apexa-border)', textAlign: 'left' as const, verticalAlign: 'top' }
const field = { color: 'var(--apexa-text)', background: 'var(--apexa-surface)', border: '1px solid var(--apexa-border)', padding: 6, borderRadius: 5 }

export function RefinementLedger({ audit: raw, history }: { audit: unknown; history?: unknown }) {
  const audit = obj(raw) ?? {}
  const [filter, setFilter] = useState('all')
  const [search, setSearch] = useState('')
  const rows = objects(audit.parameters).filter(p => (filter === 'all' || (p.status === 'refined') === (filter === 'refined'))
    && `${p.label} ${p.parameter} ${p.group}`.toLowerCase().includes(search.toLowerCase()))
  const stages = objects(history)
  if (!audit.parameters) return <p>Parameter ledger unavailable: {str(audit.reason) || 'This saved result predates parameter tracking.'}</p>
  return <section style={{ marginTop: 16 }}>
    <h3 style={{ fontSize: 14 }}>Parameter ledger · {String(audit.actual_variable_count)} variables in the recorded solve</h3>
    <p style={{ fontSize: 12 }}>Refined means present in the solver’s actual variable list. Held terms can still affect the pattern. Standard uncertainties are conditional on the model.</p>
    <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap', marginBottom: 10 }}>
      <label>Show <select value={filter} onChange={e => setFilter(e.target.value)} style={field}>
        <option value="all">All parameters</option><option value="refined">Refined</option><option value="held">Held</option>
      </select></label>
      <input aria-label="Find a parameter" placeholder="Find cell, Shift, Uiso…" value={search} onChange={e => setSearch(e.target.value)} style={field} />
    </div>
    <div style={{ overflow: 'auto', maxHeight: 470 }}><table style={{ width: '100%', fontSize: 12, borderCollapse: 'collapse' }}>
      <thead style={{ position: 'sticky', top: 0, background: 'var(--apexa-surface)' }}><tr>
        {['Parameter / scope', 'Value', 'Standard uncertainty', 'Recorded state', 'Released at', 'Reason / notes'].map(h => <th style={cell} key={h}>{h}</th>)}
      </tr></thead><tbody>{rows.map(p => {
        const released = stages.findIndex(s => s.rolled_back !== true && list(s.refined).includes(p.parameter))
        return <tr key={str(p.parameter)}>
          <td style={cell}>{str(p.label)}<div style={{ opacity: .65 }}>{str(p.group)} · {str(p.parameter)}</div></td>
          <td style={cell}>{value(p.value)}<div style={{ opacity: .65 }}>{str(p.units)}</div></td>
          <td style={cell}>{value(p.standard_uncertainty)}</td>
          <td style={cell}>{str(p.status)}<div style={{ opacity: .65 }}>Next-solve flag: {value(p.next_solve_flag)}</div></td>
          <td style={cell}>{released < 0 ? 'See baseline / stage history' : `Trial ${released + 1}`}</td>
          <td style={cell}>{str(p.eligibility_now) || str(p.notes) || 'See recorded selection and checks.'}</td>
        </tr>
      })}</tbody></table></div>
    <details style={{ marginTop: 10 }} open><summary>Physical unit cell (derived from reciprocal metric)</summary>
      <table style={{ fontSize: 12, borderCollapse: 'collapse' }}><thead><tr>{['Phase', 'Parameter', 'Value', 'Uncertainty', 'State'].map(t => <th style={cell} key={t}>{t}</th>)}</tr></thead>
        <tbody>{objects(audit.cells).map((p, i) => <tr key={i}>{[p.phase, p.parameter, `${value(p.value)} ${str(p.units)}`, value(p.standard_uncertainty), p.status].map((v,j) => <td key={j} style={cell}>{String(v)}</td>)}</tr>)}</tbody></table>
    </details>
    <details style={{ marginTop: 10 }}><summary>Included model terms, metadata and constraints</summary>
      <pre style={{ fontSize: 11, whiteSpace: 'pre-wrap' }}>{JSON.stringify({ domains: audit.histograms, metadata: audit.metadata, model: audit.model_components, constraints: audit.constraints, restraints: audit.restraints }, null, 2)}</pre>
    </details>
  </section>
}

function ReviewEditor({ review }: { review: Obj }) {
  const send = useChatStore(s => s.sendMessage)
  const original = obj(review.plan) ?? {}
  const [plan, setPlan] = useState<Obj>(structuredClone(original))
  const [tab, setTab] = useState('plan')
  const [reviewer, setReviewer] = useState('')
  const [note, setNote] = useState('')
  const [sent, setSent] = useState(false)
  useEffect(() => { setSent(false) }, [review])
  const dirty = JSON.stringify(plan) !== JSON.stringify(original)
  const editable = review.stage === 'review_le_bail_plan'
  const canAdvance = editable || review.stage === 'review_rietveld_handoff'
  const context = { review_dir: review.review_dir, expected_revision: review.revision, expected_plan_sha256: review.plan_sha256 }
  const editHistogram = (index: number, patch: Obj) => setPlan(p => ({ ...p, histograms: objects(p.histograms).map((h,i) => i === index ? { ...h, ...patch } : h) }))
  const toggle = (h: Obj, index: number, key: string, name: string) => {
    const terms = list(h[key])
    editHistogram(index, { [key]: terms.includes(name) ? terms.filter(v => v !== name) : [...terms, name] })
  }
  return <div>
    <p style={{ fontSize: 12 }}>Stage: <b>{str(review.stage).replaceAll('_', ' ')}</b> · revision {String(review.revision)}</p>
    <div role="tablist" aria-label="Refinement workspace" style={{ display: 'flex', gap: 8 }}>
      {['plan', 'parameters', 'history'].map(t => <button role="tab" aria-selected={tab === t} className="apexa-gallery-button" key={t} onClick={() => setTab(t)}>{t === 'plan' ? 'Fit and review' : t === 'parameters' ? 'Parameter ledger' : 'Decisions'}</button>)}
    </div>
    {tab === 'parameters' && <RefinementLedger audit={review.parameter_audit} history={obj(review.result)?.history} />}
    {tab === 'history' && <div style={{ marginTop: 12 }}>{objects(review.history).length ? objects(review.history).map((h,i) => <p key={i}>
      Revision {String(h.revision)}: {str(h.action)} · {str(h.reviewer)} · {str(h.note)}
    </p>) : <p>No stage has been approved or run.</p>}</div>}
    {tab === 'plan' && <>
      {objects(review.observed_patterns).map((p,i) => <PlotlyChart key={i} data={{ data: [{ x: p.x, y: p.observed, type: 'scatter', mode: 'lines', name: 'Observed' }], layout: { title: { text: str(p.name) }, xaxis: { title: { text: str(objects(obj(review.parameter_audit)?.histograms)[i]?.axis) || 'Measured axis' } }, yaxis: { title: { text: 'Observed intensity' } }, height: 270 } }} />)}
      {objects(review.panels).map((p,i) => <figure key={i}><figcaption>{str(p.title) || str(p.id)}</figcaption><img style={{ maxWidth: '100%' }} src={`/local/api/science/image?path=${encodeURIComponent(str(p.image_path))}`} alt={str(p.title) || 'Stage fit evidence'} /></figure>)}
      <p>{str(plan.instruction)}</p>
      {editable && <div style={{ display: 'grid', gap: 12 }}>
        <label>Background terms <input type="number" min={1} max={36} value={Number(plan.background_terms)} style={field} onChange={e => setPlan(p => ({ ...p, background_terms: Number(e.target.value) }))} /></label>
        <label><input type="checkbox" checked={plan.refine_cell === true} onChange={e => setPlan(p => ({ ...p, refine_cell: e.target.checked }))} /> Refine symmetry-allowed cell parameters during Le Bail</label>
        {objects(plan.histograms).map((h,i) => <fieldset key={i} style={{ border: '1px solid var(--apexa-border)', padding: 12 }}>
          <legend>{str(h.name)}</legend>
          <div style={{ display: 'flex', gap: 12 }}>
            {['Lower fit limit', 'Upper fit limit'].map((label,j) => <label key={label}>{label} <input style={{ ...field, width: 100 }} type="number" step="any" value={Number(list(h.limits)[j])} onChange={e => { const limits = [...list(h.limits)]; limits[j] = Number(e.target.value); editHistogram(i, { limits }) }} /></label>)}
          </div>
          <p style={{ fontSize: 12 }}>Observed-signal suggestion: {value(obj(h.range_advice)?.suggested)}. Review weak peaks and tails; this suggestion is not applied automatically.</p>
          <div>Profile terms: {list(h.profile_options).map(String).map(name => <label key={name} style={{ marginRight: 12 }}><input type="checkbox" checked={list(h.profile_terms).includes(name)} onChange={() => toggle(h,i,'profile_terms',name)} />{name}</label>)}</div>
          <div>Sample displacement: {list(h.displacement_options).length ? list(h.displacement_options).map(String).map(name => <label key={name}><input type="checkbox" checked={list(h.displacement_terms).includes(name)} onChange={() => toggle(h,i,'displacement_terms',name)} />{name}</label>) : 'No eligible term established.'}</div>
          <ul style={{ fontSize: 12 }}>{objects(h.withheld).map((w,j) => <li key={j}>{str(w.parameter)}: {str(w.reason)}</li>)}</ul>
        </fieldset>)}
        <button disabled={!dirty || sent} className="apexa-gallery-button" onClick={() => { setSent(true); send(`Save this proposed refinement plan with powder_review_control, without running it: ${JSON.stringify({ ...context, action: 'revise', plan })}. Show the updated review in the existing canvas workspace.`) }}>Save proposed edits</button>
      </div>}
      {canAdvance && <fieldset style={{ marginTop: 16, border: '1px solid var(--apexa-border)', padding: 12 }}>
        <legend>Scientist’s review</legend>
        <label>Reviewed by <input style={field} value={reviewer} onChange={e => setReviewer(e.target.value)} /></label>
        <label style={{ display: 'block', marginTop: 10 }}>Decision and rationale <textarea style={{ ...field, display: 'block', width: '100%' }} value={note} onChange={e => setNote(e.target.value)} /></label>
        <button disabled={dirty || sent || !reviewer.trim() || !note.trim()} className="apexa-gallery-button" style={{ marginTop: 10 }} onClick={() => { setSent(true); send(`I approve this displayed stage. Execute exactly one stage with powder_review_control: ${JSON.stringify({ ...context, action: 'advance', reviewer, review_note: note })}. Stop at the next review checkpoint and update this workspace.`) }}>{editable ? 'Approve and run Le Bail' : 'Approve and run Rietveld baseline'}</button>
        {dirty && <p>Save the revised plan and inspect it before approving execution.</p>}
        {sent && <p>Request sent. Refresh this review if the operation reports an error.</p>}
      </fieldset>}
      {!canAdvance && <p>Review the Rietveld result before starting further parameter trials. Further changes require explicit adoption.</p>}
      <button className="apexa-gallery-button" style={{ marginTop: 10 }} onClick={() => send(`Refresh this review using powder_review_control: ${JSON.stringify({ review_dir: review.review_dir, action: 'status' })}. Keep it in the same workspace.`)}>Refresh review</button>
    </>}
  </div>
}

export function RefinementReviewWorkspace({ data }: { data: Obj }) {
  const reviews = data.reviews ? objects(data.reviews) : [data]
  const [selected, setSelected] = useState('')
  const review = reviews.find(r => r.review_dir === selected) ?? reviews[0]
  if (!review) return null
  return <section style={{ marginTop: 16 }}>
    <label>Dataset <select style={field} value={str(review.review_dir)} onChange={e => setSelected(e.target.value)}>
      {reviews.map(r => <option key={str(r.review_dir)} value={str(r.review_dir)}>{objects(obj(r.parameter_audit)?.histograms).map(h => str(h.name)).join(' + ') || str(r.review_dir)}</option>)}
    </select></label>
    <ReviewEditor key={`${review.review_dir}:${review.revision}`} review={review} />
  </section>
}
