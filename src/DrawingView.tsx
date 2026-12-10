import { useEffect, useRef, useState } from 'react'
import type { PDFDocumentLoadingTask, PDFDocumentProxy } from 'pdfjs-dist'
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'
import { ChevronLeft, ChevronRight, Crosshair, Maximize, Minus, Plus, RotateCw } from 'lucide-react'
import type { Box, Evidence, Point, Recipe } from './types'

function rotate([x, y]: Point, angle: number): Point {
  switch (angle % 360) {
    case 90: return [1 - y, x]
    case 180: return [1 - x, 1 - y]
    case 270: return [y, 1 - x]
    default: return [x, y]
  }
}

function ordered(a: Point, b: Point): Box {
  return [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[0], b[0]), Math.max(a[1], b[1])]
}

interface Props {
  recipe: Recipe
  overlays: Evidence[]
  focus: Evidence | null
  marking: boolean
  tracing: boolean
  locatingEndpoint: boolean
  trace: Point[]
  mark: { page: number; box: Box } | null
  onMark: (page: number, box: Box) => void
  onTrace: (page: number, point: Point) => void
  onPick: (item: Evidence) => void
}

export default function DrawingView(props: Props) {
  const { recipe, overlays, focus, marking, tracing, locatingEndpoint, trace, mark, onMark, onTrace, onPick } = props
  const [doc, setDoc] = useState<PDFDocumentProxy | null>(null)
  const [error, setError] = useState('')
  const [page, setPage] = useState(1)
  const [turn, setTurn] = useState(0)
  const [zoom, setZoom] = useState(1)
  const [width, setWidth] = useState(600)
  const [draft, setDraft] = useState<Box | null>(null)
  const canvas = useRef<HTMLCanvasElement>(null)
  const scroll = useRef<HTMLDivElement>(null)
  const origin = useRef<Point | null>(null)

  useEffect(() => {
    let task: PDFDocumentLoadingTask | undefined
    let alive = true
    import('pdfjs-dist').then(({ getDocument, GlobalWorkerOptions }) => {
      if (!alive) return
      GlobalWorkerOptions.workerSrc = workerUrl
      task = getDocument({ url: `/api/recipes/${recipe.id}/drawing`, enableXfa: false })
      return task.promise
    }).then(value => { if (alive && value) setDoc(value) })
      .catch(() => { if (alive) setError('The PDF preview could not be loaded.') })
    return () => { alive = false; void task?.destroy() }
  }, [recipe.id])

  useEffect(() => {
    if (!scroll.current) return
    const observer = new ResizeObserver(([entry]) => setWidth(Math.max(250, entry.contentRect.width - 32)))
    observer.observe(scroll.current)
    return () => observer.disconnect()
  }, [])

  useEffect(() => {
    if (!focus) return
    setPage(focus.page)
    setZoom(3.5)
  }, [focus])

  const sheet = recipe.pages?.[page - 1]
  const angle = ((sheet?.rotation || 0) + turn) % 360
  const baseWidth = angle % 180 ? sheet?.height : sheet?.width
  const baseHeight = angle % 180 ? sheet?.width : sheet?.height
  const ratio = baseWidth && baseHeight ? baseHeight / baseWidth : 0.71
  const displayWidth = width * zoom
  const displayHeight = displayWidth * ratio

  useEffect(() => {
    const surface = canvas.current
    if (!doc || !surface || !baseWidth) return
    let active = true
    let renderTask: ReturnType<Awaited<ReturnType<PDFDocumentProxy['getPage']>>['render']> | undefined
    doc.getPage(page).then(value => {
      if (!active) return
      const pixelRatio = Math.min(window.devicePixelRatio || 1, 1.75, 7000 / Math.max(displayWidth, displayHeight))
      const viewport = value.getViewport({ scale: displayWidth * pixelRatio / baseWidth, rotation: angle })
      surface.width = Math.ceil(viewport.width)
      surface.height = Math.ceil(viewport.height)
      renderTask = value.render({ canvas: surface, viewport })
      return renderTask.promise
    }).catch((reason: Error) => {
      if (active && reason.name !== 'RenderingCancelledException') setError('This PDF page could not be rendered.')
    })
    return () => { active = false; renderTask?.cancel() }
  }, [doc, page, angle, baseWidth, displayWidth, displayHeight])

  useEffect(() => {
    if (!focus || !scroll.current || page !== focus.page) return
    const [x, y] = rotate([(focus.box[0] + focus.box[2]) / 2, (focus.box[1] + focus.box[3]) / 2], angle)
    scroll.current.scrollTo({
      left: x * displayWidth + 16 - scroll.current.clientWidth / 2,
      top: y * displayHeight + 16 - scroll.current.clientHeight / 2,
    })
  }, [focus, page, angle, displayWidth, displayHeight])

  const pointer = (event: React.PointerEvent<SVGSVGElement>): Point => {
    const bounds = event.currentTarget.getBoundingClientRect()
    const limit = (v: number) => Math.max(0, Math.min(1, v))
    return rotate([limit((event.clientX - bounds.left) / bounds.width),
                   limit((event.clientY - bounds.top) / bounds.height)], (360 - angle) % 360)
  }
  const screen = (p: Point) => rotate(p, angle).map((v, axis) => v * (axis ? displayHeight : displayWidth))
  const drawBox = (box: Box, key: string, cls: string, item?: Evidence) => {
    const [x, y, r, b] = ordered(rotate([box[0], box[1]], angle), rotate([box[2], box[3]], angle))
    return <rect key={key} className={cls} x={x * displayWidth} y={y * displayHeight}
      width={Math.max(3, (r - x) * displayWidth)} height={Math.max(3, (b - y) * displayHeight)}
      tabIndex={item ? 0 : undefined} role={item ? 'button' : undefined} aria-label={item?.text}
      onKeyDown={item ? e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onPick(item) } } : undefined}
      onClick={item && !marking && !tracing ? () => onPick(item) : undefined}>
      {item && <title>{item.text} · {item.verified_by || item.source}</title>}
    </rect>
  }

  return <section className="drawing" aria-label="FA drawing">
    <div className="drawing-bar">
      <div><strong>FA drawing</strong><span className="drawing-name">{recipe.files.drawing}</span></div>
      <div className="tools">
        <button aria-label="Previous page" disabled={page <= 1} onClick={() => setPage(page - 1)}><ChevronLeft size={15}/></button>
        <span className="mono">{page} / {recipe.pages?.length ?? 1}</span>
        <button aria-label="Next page" disabled={page >= (recipe.pages?.length ?? 1)} onClick={() => setPage(page + 1)}><ChevronRight size={15}/></button>
        <i/>
        <button aria-label="Zoom out" disabled={zoom <= 1} onClick={() => setZoom(Math.max(1, zoom / 1.5))}><Minus size={15}/></button>
        <span className="mono zoom">{Math.round(zoom * 100)}%</span>
        <button aria-label="Zoom in" disabled={zoom >= 12} onClick={() => setZoom(Math.min(12, zoom * 1.5))}><Plus size={15}/></button>
        <button aria-label="Fit page" onClick={() => setZoom(1)}><Maximize size={15}/></button>
        <button aria-label="Rotate page" onClick={() => setTurn((turn + 90) % 360)}><RotateCw size={15}/></button>
      </div>
    </div>
    <div className="drawing-scroll" ref={scroll}>
      {error ? <p role="alert" className="error">{error}</p> :
      <div className="sheet" style={{ width: displayWidth, height: displayHeight }}>
        <canvas ref={canvas} style={{ width: displayWidth, height: displayHeight }} />
        <svg viewBox={`0 0 ${displayWidth} ${displayHeight}`} className={marking || tracing ? 'marking' : ''}
          onPointerDown={event => {
            if (event.button !== 0) return
            if (tracing) { onTrace(page, pointer(event)); return }
            if (!marking) return
            event.currentTarget.setPointerCapture(event.pointerId)
            origin.current = pointer(event)
          }}
          onPointerMove={event => { if (origin.current) setDraft(ordered(origin.current, pointer(event))) }}
          onPointerCancel={() => { origin.current = null; setDraft(null) }}
          onPointerUp={event => {
            if (!origin.current) return
            const box = ordered(origin.current, pointer(event))
            origin.current = null
            setDraft(null)
            if (box[2] - box[0] > .0005 && box[3] - box[1] > .0005) onMark(page, box)
          }}>
          {overlays.filter(item => item.page === page).map(item =>
            item.trace && item.trace.length >= 2 ?
              <polyline key={item.id + '-route'} className="route-line" points={item.trace.map(p => screen(p).join(',')).join(' ')} /> : null)}
          {overlays.filter(item => item.page === page).map(item =>
            drawBox(item.box, item.id, `evidence-box ${item.kind} ${item.verified_by ? 'confirmed' : ''} ${item.variant === 'other' ? 'other-variant' : ''} ${focus?.id === item.id ? 'active' : ''}`, item))}
          {focus?.page === page && focus.variant_box && drawBox(focus.variant_box, 'variant', 'variant-box')}
          {focus?.page === page && focus.housing_box && drawBox(focus.housing_box, 'housing', 'housing-box')}
          {overlays.filter(item => item.page === page && item.endpoint).map(item => {
            const [x, y] = screen(item.endpoint!)
            return <circle key={item.id + '-endpoint'} cx={x} cy={y} r={5} className="trace-point"/>
          })}
          {trace.length > 0 && page === (mark?.page ?? focus?.page ?? page) &&
            <g><polyline className="route-line" points={trace.map(p => screen(p).join(',')).join(' ')} />
              {trace.map((p, i) => <circle key={i} cx={screen(p)[0]} cy={screen(p)[1]} r={4} className="trace-point"/>)}</g>}
          {(draft || (mark?.page === page && mark.box)) && drawBox(draft || mark!.box, 'draft', 'draft-box')}
        </svg>
      </div>}
    </div>
    <div className="drawing-foot"><Crosshair size={14} />
      {marking ? 'Drag a box around the printed annotation.' : tracing ? (
        locatingEndpoint ? 'Click where the connector joins its branch on the same page.' : 'Click the route endpoints and any bends, in order.'
      ) :
      'Select an annotation or connector to locate its evidence.'}</div>
  </section>
}
