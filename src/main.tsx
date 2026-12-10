import { useEffect, useMemo, useState } from 'react'
import { createRoot } from 'react-dom/client'
import {
  AlertTriangle, ArrowDownRight, ArrowRight, Cable, Check, ChevronLeft, ChevronRight,
  CircleHelp, FileText, Focus, GitBranch, LoaderCircle, MousePointer2, ScanLine, Search, Upload, X,
} from 'lucide-react'
import DrawingView from './DrawingView'
import { request, type Box, type Connector, type Evidence, type Pair, type Point, type Recipe } from './types'
import './styles.css'

const keyOf = (text: string) => text.toUpperCase().replace(/\s/g, '')

function FilePicker({ label, extension, file, onChange }: {
  label: string; extension: string; file: File | null; onChange: (file: File | null) => void
}) {
  return <label className="file-field">
    <span className="field-title">{label}</span>
    <span className="file-target"><FileText size={19} /><span><b>{file?.name || 'Choose file'}</b><small>{extension.toUpperCase()} file</small></span><Upload size={16}/></span>
    <input type="file" accept={extension} onChange={event => onChange(event.target.files?.[0] ?? null)} />
  </label>
}

function Start({ begin, busy, error }: { begin: (dsi?: File, pdf?: File) => void; busy: boolean; error: string }) {
  const [dsi, setDsi] = useState<File | null>(null)
  const [drawing, setDrawing] = useState<File | null>(null)
  return <main className="start-layout">
    <section className="intro">
      <div className="intro-grid" aria-hidden="true"><GitBranch size={136} strokeWidth={0.7}/></div>
      <h1>Build a connector<br/>recipe</h1>
      <p>Match the harness definition to a final assembly drawing. Review connector placements and verify lengths from printed dimensions.</p>
      <div className="workflow">
        <span><Cable size={18}/> DSI</span><ArrowRight size={14}/>
        <span><FileText size={18}/> FA drawing</span><ArrowRight size={14}/>
        <span><GitBranch size={18}/> Connector recipe</span>
      </div>
    </section>
    <form className="upload-card" onSubmit={event => { event.preventDefault(); if (dsi && drawing) begin(dsi, drawing) }}>
      <h2>Open input files</h2>
      <FilePicker label="Harness definition" extension=".dsi" file={dsi} onChange={setDsi}/>
      <FilePicker label="Final assembly drawing" extension=".pdf" file={drawing} onChange={setDrawing}/>
      {error && <p role="alert" className="error">{error}</p>}
      <button className="primary full" disabled={!dsi || !drawing || busy} type="submit">Build recipe <ArrowRight size={17}/></button>
      <button className="quiet full" type="button" disabled={busy} onClick={() => begin()}>Open workspace sample</button>
    </form>
  </main>
}

function statusClass(status: string) {
  return status === 'Verified' || status === 'Matched' ? 'good' :
    status === 'Conflicting dimensions' || status === 'Ambiguous route' ? 'bad' : 'pending'
}

function App() {
  const [recipe, setRecipe] = useState<Recipe | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [mode, setMode] = useState<'pairs' | 'connectors'>('pairs')
  const [query, setQuery] = useState('')
  const [status, setStatus] = useState('')
  const [cursor, setCursor] = useState(0)
  const [selected, setSelected] = useState('')
  const [focus, setFocus] = useState<Evidence | null>(null)
  const [picked, setPicked] = useState<Evidence | null>(null)
  const [marking, setMarking] = useState(false)
  const [tracing, setTracing] = useState(false)
  const [trace, setTrace] = useState<Point[]>([])
  const [mark, setMark] = useState<{ page: number; box: Box } | null>(null)
  const [text, setText] = useState('')
  const [unit, setUnit] = useState('mm')
  const [start, setStart] = useState('')
  const [end, setEnd] = useState('')
  const [confirmed, setConfirmed] = useState(false)
  const [notice, setNotice] = useState('')

  useEffect(() => {
    const id = new URLSearchParams(window.location.search).get('recipe')
    if (!id) return
    setBusy(true)
    request(`/api/recipes/${id}`).then(setRecipe).catch(reason => setError(reason.message)).finally(() => setBusy(false))
  }, [])

  useEffect(() => {
    if (recipe?.state !== 'processing') return
    const timer = window.setTimeout(() => request(`/api/recipes/${recipe.id}`)
      .then(setRecipe).catch(reason => { setError(reason.message); setRecipe(null) }), 900)
    return () => window.clearTimeout(timer)
  }, [recipe])

  function resetReview() {
    setPicked(null); setMark(null); setMarking(false); setTracing(false); setTrace([])
    setText(''); setConfirmed(false); setStart(''); setEnd('')
  }

  function open(next: Recipe) {
    setRecipe(next); setSelected(''); setFocus(null); setNotice(''); setCursor(0); resetReview()
    window.history.replaceState(null, '', `?recipe=${next.id}`)
  }

  async function begin(dsi?: File, drawing?: File) {
    setBusy(true); setError('')
    try {
      const form = dsi && drawing ? new FormData() : undefined
      if (form && dsi && drawing) { form.append('dsi', dsi); form.append('drawing', drawing) }
      open(await request(form ? '/api/recipes' : '/api/sample', { method: 'POST', body: form }))
    } catch (reason) { setError((reason as Error).message) }
    finally { setBusy(false) }
  }

  const pairs = recipe?.pairs ?? []
  const connectors = recipe?.connectors ?? []
  const pair = mode === 'pairs' ? pairs.find(item => item.id === selected) : undefined
  const connector = mode === 'connectors' ? connectors.find(item => item.key === selected) : undefined
  const byKey = useMemo(() => new Map(connectors.map(item => [item.key, item])), [connectors])
  const candidates = useMemo(() => {
    const evidence = recipe?.evidence ?? {}
    if (connector) return [...connector.candidates, ...connector.housing_evidence].flatMap(id => evidence[id] ? [evidence[id]] : [])
    if (pair) return [pair.start, pair.end].flatMap(key => (byKey.get(key)?.candidates ?? [])
      .flatMap(id => evidence[id] ? [evidence[id]] : []))
    return []
  }, [recipe, connector, pair, byKey])
  const overlays = useMemo(() => {
    const list = [...candidates, ...(pair?.spans ?? [])]
    if (connector?.placement) list.push(connector.placement)
    for (const key of pair ? [pair.start, pair.end] : []) {
      const placement = byKey.get(key)?.placement
      if (placement) list.push(placement)
    }
    // Nearby numbers remain distinguishable as candidates until a span is
    // confirmed. Limit the overlay to the region currently under review.
    if (pair && focus) {
      const [x, y, r, b] = focus.box
      list.unshift(...Object.values(recipe?.evidence ?? {}).filter(item =>
        item.kind === 'dimension' && item.page === focus.page &&
        item.box[0] >= x - .09 && item.box[2] <= r + .09 && item.box[1] >= y - .09 && item.box[3] <= b + .09))
    }
    return [...new Map(list.map(item => [item.id, item])).values()]
  }, [candidates, pair, connector, recipe, byKey, focus])

  const terms = query.split(/[~,/→]/).map(keyOf).filter(Boolean)
  const filtered = mode === 'pairs' ? pairs.filter(item =>
    (!status || item.status === status) && terms.every(term => item.start.includes(term) || item.end.includes(term))) :
    connectors.filter(item => (!status || [item.label_status, item.placement_status, item.variant_status].includes(status)) && item.key.includes(keyOf(query)))
  const statuses = mode === 'pairs' ? [...new Set(pairs.map(item => item.status))].sort() :
    [...new Set(connectors.flatMap(item => [item.label_status, item.placement_status, item.variant_status]))].sort()
  const verifiedCount = pairs.filter(item => item.length !== null).length
  const matchedCount = connectors.filter(item => item.placement).length
  const automaticCount = connectors.filter(item => item.placement?.verified_by === 'Automatic').length
  const pageCount = Math.max(1, Math.ceil(filtered.length / 15))
  const shown = filtered.slice(cursor * 15, cursor * 15 + 15)

  function choose(item: Pair | Connector) {
    setError(''); resetReview()
    if ('nodes' in item) {
      setSelected(item.id)
      const endpoint = [byKey.get(item.start), byKey.get(item.end)].flatMap(value =>
        value?.placement ? [value.placement] : value?.candidates.flatMap(id => recipe?.evidence?.[id] ? [recipe.evidence[id]] : []) ?? [])
      setFocus(item.spans[0] ?? endpoint[0] ?? null)
    } else {
      setSelected(item.key)
      setFocus(item.placement ?? recipe?.evidence?.[item.candidates[0] ?? item.housing_evidence[0]] ?? null)
    }
  }

  function pick(item: Evidence) {
    setFocus(item); setPicked(item); setMark(null); setMarking(false)
    setTrace(item.endpoint ? [item.endpoint] : item.trace ?? [])
    setTracing(false)
    setText(item.text); setConfirmed(false)
    if (item.unit) setUnit(item.unit === '"' ? 'in' : item.unit)
    if (item.span && pair) {
      const [a, b] = item.span
      const forward = pair.nodes.indexOf(a) < pair.nodes.indexOf(b)
      setStart(forward ? a : b); setEnd(forward ? b : a)
    }
  }

  async function mutate(action: 'connector' | 'dimension' | 'reject' | 'clear') {
    if (!recipe) return
    setBusy(true); setError(''); setNotice('')
    try {
      const changed = await request(`/api/recipes/${recipe.id}/review`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          action, candidate: picked?.id, connector: connector?.key, start, end, text, unit,
          confirmed, trace: action === 'dimension' ? trace : [], endpoint: action === 'connector' ? trace[0] : undefined,
          page: mark?.page, box: mark?.box,
        }),
      })
      setRecipe(changed)
      const affect = (changed.pairs ?? []).filter(item => changed.changed.includes(item.id))
      setNotice(affect.length ? `${affect.length} pair${affect.length === 1 ? '' : 's'} updated` : 'Drawing review saved.')
      resetReview()
    } catch (reason) { setError((reason as Error).message) }
    finally { setBusy(false) }
  }

  const showForm = Boolean(mark || picked)
  const pending = recipe?.state === 'processing'
  return <>
    <header className="topbar">
      <div className="brand"><span><Cable size={19}/></span> Harness Recipe</div>
      {recipe && <button className="quiet" onClick={() => {
        setRecipe(null); setError(''); window.history.replaceState(null, '', window.location.pathname)
      }}><Upload size={15}/> Open files</button>}
    </header>
    {!recipe ? <Start begin={begin} busy={busy} error={error}/> : <main className="workspace">
      <section className="summary">
        <div><p className="part-label">Motherson part</p><h1>{recipe.harness.part} <span>Rev {recipe.harness.revision}</span></h1>
          <div className="customer">Customer part {recipe.harness.customer || '—'}</div></div>
        {recipe.state === 'ready' && <div className="metrics">
          <div><span>Matched connectors</span><b>{matchedCount}<small> / {connectors.length}</small></b><small>{automaticCount} automatic · {matchedCount - automaticCount} reviewed</small></div>
          <div><span>Connector pairs</span><b>{pairs.length}</b></div>
          <div><span>Verified lengths</span><b>{verifiedCount}</b></div>
        </div>}
      </section>
      {pending && <section className="loading" role="status"><LoaderCircle className="spin" size={22}/>
        <div><strong>Indexing the drawing</strong><p>Reading PDF text, vector lettering and visible annotations.</p></div></section>}
      {recipe.state === 'failed' && <p role="alert" className="error">{recipe.error}</p>}
      {recipe.state === 'ready' && <>
        {(recipe.identity?.multiple || !recipe.identity?.found || recipe.notes?.length) ?
          <div className="advisory"><AlertTriangle size={16}/><div>
            {recipe.identity?.multiple ? 'This drawing lists multiple parts. Confirm that each reviewed annotation applies to this revision.' :
             !recipe.identity?.found ? 'The selected part and revision need drawing confirmation.' : recipe.notes?.[0]}
            {(recipe.identity?.markings.length || recipe.notes?.length) ? <details><summary>Drawing details</summary>
              <p>{recipe.identity?.markings.join(' · ')}</p>{recipe.notes?.map(note => <p key={note}>{note}</p>)}</details> : null}
          </div></div> : null}
        <div className="panels">
          <section className="list-panel">
            <div className="tabs" role="group" aria-label="Recipe view">
              {(['pairs', 'connectors'] as const).map(value =>
                <button key={value} className={mode === value ? 'current' : ''} aria-pressed={mode === value} onClick={() => {
                  setMode(value); setSelected(''); setQuery(''); setStatus(''); setCursor(0); setFocus(null); resetReview()
                }}>{value === 'pairs' ? <GitBranch size={16}/> : <Cable size={16}/>} {value === 'pairs' ? 'Connector pairs' : 'Connectors'}</button>)}
            </div>
            <div className="filter">
              <label className="search"><Search size={15}/><input aria-label="Filter by connector" placeholder="Search connector" value={query} onChange={event => { setQuery(event.target.value); setCursor(0) }}/></label>
              <select aria-label="Filter by status" value={status} onChange={event => { setStatus(event.target.value); setCursor(0) }}>
                <option value="">All statuses</option>{statuses.map(value => <option key={value}>{value}</option>)}
              </select>
            </div>
            <div className="table-wrap">
              <table><thead>{mode === 'pairs' ? <tr><th>From</th><th>To</th><th className="right">Length</th><th>Status</th></tr>
                : <tr><th>DSI identifier</th><th>Drawing label</th><th>Placement</th><th>Variant</th></tr>}</thead>
                <tbody>{shown.map(item => 'nodes' in item ?
                  <tr key={item.id} className={selected === item.id ? 'chosen' : ''} onClick={() => choose(item)}>
                    <td><button className="row-button" aria-label={`Inspect ${recipe.names[item.start]} to ${recipe.names[item.end]}`} onClick={event => { event.stopPropagation(); choose(item) }}>{recipe.names[item.start]}</button></td>
                    <td>{recipe.names[item.end]}</td><td className="mono right length">{item.length === null ? '—' : item.length + ' mm'}</td>
                    <td><span className={`pill ${statusClass(item.status)}`}>{item.status}</span>{item.conditions.length > 0 && <small className="condition">{item.conditions.join(', ')}</small>}</td>
                  </tr> :
                  <tr key={item.key} className={selected === item.key ? 'chosen' : ''} onClick={() => choose(item)}>
                    <td><button className="row-button" onClick={event => { event.stopPropagation(); choose(item) }}>{item.name}</button></td>
                    <td>{item.label_status}{item.placement && <small className="condition">{item.placement.text}</small>}</td>
                    <td><span className={`pill ${item.placement ? 'good' : 'pending'}`}>{item.placement_status}</span></td>
                    <td>{item.variant_status}</td>
                  </tr>)}</tbody>
              </table>
              {!shown.length && <p className="empty">No results match these filters.</p>}
            </div>
            <footer className="pager"><span>{filtered.length} {mode === 'pairs' ? 'pairs' : 'connectors'}</span>
              <div><button aria-label="Previous results" disabled={cursor === 0} onClick={() => setCursor(cursor - 1)}><ChevronLeft size={15}/></button>
                <span className="mono">{cursor + 1} / {pageCount}</span>
                <button aria-label="Next results" disabled={cursor + 1 >= pageCount} onClick={() => setCursor(cursor + 1)}><ChevronRight size={15}/></button></div>
            </footer>
          </section>
          <div className="review-panel">
            <DrawingView key={recipe.id} recipe={recipe} overlays={overlays} focus={focus}
              marking={marking} tracing={tracing} locatingEndpoint={Boolean(connector)} trace={trace} mark={mark} onPick={pick}
              onMark={(page, box) => { setMark({ page, box }); setPicked(null); setMarking(false); setText(''); setConfirmed(false) }}
              onTrace={(page, point) => {
                if (page !== (mark?.page ?? picked?.page)) return
                if (connector) { setTrace([point]); setTracing(false); setConfirmed(false) }
                else setTrace(list => [...list.slice(0, 39), point])
              }}/>
            {(pair || connector) && <section className="inspection">
              <div className="inspection-heading"><h2>{pair ? `${recipe.names[pair.start]} → ${recipe.names[pair.end]}` : connector?.name}</h2>
                <button className="secondary" onClick={() => { resetReview(); setMarking(true) }}><ScanLine size={16}/> Mark {pair ? 'dimension' : 'label'}</button></div>
              {pair && <>
                <div className="route-nodes">{pair.nodes.map((node, index) => <span key={node}>{index > 0 && <ArrowRight size={12}/>} {recipe.names[node]}</span>)}</div>
                <div className="evidence-list">{[pair.start, pair.end].map(key => byKey.get(key)).map(endpoint =>
                  endpoint && <button key={endpoint.key} onClick={() => {
                    setMode('connectors'); setQuery(endpoint.key); setStatus(''); setCursor(0); choose(endpoint)
                  }}><Cable size={14}/>{endpoint.name} · {endpoint.placement ? 'View placement' : 'Review placement'}</button>)}</div>
                {pair.conditions.length > 0 && <p className="condition">Build conditions · {pair.conditions.join(', ')}</p>}
                {pair.gaps.length > 0 && <details><summary>{pair.gaps.length} uncovered branch segments</summary>
                  <p>{pair.gaps.map(([a, b]) => `${recipe.names[a]} → ${recipe.names[b]}`).join(' · ')}</p></details>}
                {pair.spans.length > 0 && <div className="evidence-list">{pair.spans.map(item => <button key={item.id} onClick={() => pick(item)}>
                  <Focus size={14}/><b>{item.text}</b><span>{item.verified_by}</span><span>Page {item.page}</span>
                  <span>{item.span?.map(key => recipe.names[key]).join(' → ')}</span></button>)}</div>}
                {!pair.nodes.length && <p>{pair.status}</p>}
              </>}
              {connector && <><p className="muted">DSI line {connector.line}{connector.condition && ` · ${connector.condition}`}</p>
                <div className="evidence-list">{[...new Map([...(connector.placement ? [connector.placement] : []), ...candidates]
                  .reverse().map(item => [item.id, item])).values()].map(item => <button key={item.id} onClick={() => pick(item)}>
                  <Focus size={14}/><b>{item.text}</b><span>{item.kind === 'housing' ? 'Housing part' : item.verified_by ?? item.source}</span><span>Page {item.page}</span>
                  {item.variant_label && <span>{item.variant === 'other' ? 'Other variant' : 'Applies'} · {item.variant_label}</span>}</button>)}</div>
                {picked?.kind === 'housing' && <p className="muted">This housing part supports the DSI component. Locate the printed connector identifier to confirm a placement.</p>}
              </>}
              {showForm && ((connector && (!picked || picked.kind === 'connector')) || (pair?.nodes.length && (!picked || picked.kind === 'dimension'))) ?
                <div className="review-form">
                  <div className="inspection-heading"><h3>{picked ? `${picked.text} · Page ${picked.page}` : `Marked on page ${mark?.page}`}</h3>
                    <button className="icon-button" aria-label="Close review" onClick={resetReview}><X size={17}/></button></div>
                  {!picked && <label>Printed {connector ? 'connector identifier' : 'dimension'}<input value={text} onChange={event => setText(event.target.value)} placeholder={connector ? connector.name : 'e.g. 70 ±2'} /></label>}
                  {pair && <><div className="span-fields">
                    <label>Span start<select value={start} onChange={event => setStart(event.target.value)}>
                      <option value="">Choose node</option>{pair.nodes.slice(0,-1).map(node => <option value={node} key={node}>{recipe.names[node]}</option>)}</select></label>
                    <label>Span end<select value={end} onChange={event => setEnd(event.target.value)}>
                      <option value="">Choose node</option>{pair.nodes.slice(1).map(node => <option value={node} key={node}>{recipe.names[node]}</option>)}</select></label>
                    <label>Drawing unit<select value={unit} onChange={event => setUnit(event.target.value)}>
                      {['mm','cm','m','in'].map(value => <option key={value}>{value}</option>)}</select></label>
                  </div>
                  <button className="quiet" onClick={() => { setTracing(!tracing); if (!tracing) setTrace([]) }}><MousePointer2 size={15}/>{tracing ? 'Finish span trace' : 'Trace span on page'}{trace.length > 0 && ` · ${trace.length} points`}</button></>}
                  {connector && picked?.variant !== 'other' && <button className="quiet" onClick={() => {
                    setTracing(!tracing); setConfirmed(false)
                  }}><MousePointer2 size={15}/>{tracing ? 'Cancel endpoint selection' : trace.length ? 'Change marked endpoint' : 'Mark connector endpoint'}</button>}
                  {picked?.variant === 'other' ? <p className="muted">Drawing marking {picked.variant_label} applies to a different part.</p> :
                    <label className="checkbox"><input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)}/>
                      I checked that this annotation applies to {recipe.harness.part} / {recipe.harness.revision}{pair ? ' and covers these endpoints.' : ' and identifies the marked endpoint.'}
                    </label>}
                  <div className="actions"><button className="primary" disabled={busy || !confirmed || !text || tracing || picked?.variant === 'other' ||
                    (pair ? !start || !end || pair.nodes.indexOf(start) >= pair.nodes.indexOf(end) : !trace.length)}
                    onClick={() => mutate(connector ? 'connector' : 'dimension')}><Check size={16}/> Confirm {connector ? 'placement' : 'span'}</button>
                    {picked && <button className="quiet" disabled={busy} onClick={() => mutate('reject')}>Exclude annotation</button>}
                    {(picked?.verified_by || connector?.placement) && <button className="quiet" disabled={busy} onClick={() => mutate('clear')}>Clear review</button>}
                  </div>
                </div> : null}
              {error && <p role="alert" className="error">{error}</p>}
              {notice && <div className="notice" role="status"><Check size={16}/><div>{notice}
                {recipe.changed.length > 0 && <details><summary>Show affected pairs</summary>
                  <p>{pairs.filter(item => recipe.changed.includes(item.id))
                    .map(item => `${recipe.names[item.start]} → ${recipe.names[item.end]}`).join(' · ')}</p></details>}
              </div></div>}
            </section>}
            {!pair && !connector && <p className="viewer-hint"><CircleHelp size={15}/> Select a connector or pair to review its drawing evidence. <ArrowDownRight size={14}/></p>}
          </div>
        </div>
      </>}
    </main>}
  </>
}

createRoot(document.getElementById('root')!).render(<App/>)
