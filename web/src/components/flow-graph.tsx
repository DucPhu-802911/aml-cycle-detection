import { useLayoutEffect, useMemo, useRef, useState } from 'react'
import { cn } from '@/lib/utils'

export type GraphNode = {
  id: string
  label: string
  sublabel?: string
  focus?: boolean
  /** false: a click on this node does nothing */
  clickable?: boolean
}

export type GraphEdge = {
  id: string
  source: string
  target: string
  lines?: string[]
  /** emphasised (part of a cycle) */
  highlight?: boolean
  /** ground-truth laundering */
  danger?: boolean
  weight?: number
  title?: string
}

type Props = {
  nodes: GraphNode[]
  edges: GraphEdge[]
  layout?: 'circle' | 'radial'
  height?: number
  width?: number
  /** only show the edge label of the hovered edge (dense graphs) */
  labelsOnHover?: boolean
  onNodeClick?: (id: string) => void
  className?: string
}

const R_NODE = 26
/** Below this width the graph gets its own layout instead of shrinking until nobody can read it. */
const NARROW = 480
/** A dense graph has no readable narrow layout: it keeps its size and scrolls sideways. */
const DENSE_NODES = 10

type Pt = { x: number; y: number }

function positions(
  nodes: GraphNode[],
  layout: 'circle' | 'radial',
  W: number,
  h: number
) {
  const cx = W / 2
  const cy = h / 2
  const pos: Record<string, Pt> = {}
  if (layout === 'radial') {
    const focus = nodes.find((n) => n.focus) ?? nodes[0]
    const others = nodes.filter((n) => n.id !== focus.id)
    pos[focus.id] = { x: cx, y: cy }
    const ringR = cy - 55
    const stretch = Math.min(1.9, (cx - 60) / ringR)
    others.forEach((n, i) => {
      const a = (2 * Math.PI * i) / Math.max(others.length, 1) - Math.PI / 2
      const r = others.length > 14 && i % 2 ? ringR * 0.6 : ringR
      pos[n.id] = { x: cx + r * Math.cos(a) * stretch, y: cy + r * Math.sin(a) }
    })
    return pos
  }
  const n = nodes.length
  if (W < NARROW) {
    // Tall instead of wide, over the full height; two accounts stand above each other.
    const at = nodes.map((_, i) => (2 * Math.PI * i) / n - Math.PI / 2)
    const lowest = Math.max(...at.map(Math.sin), 0)
    nodes.forEach((node, i) => {
      pos[node.id] = {
        x: cx + (cx - 50) * Math.cos(at[i]),
        y: 55 + ((Math.sin(at[i]) + 1) / (lowest + 1)) * (h - 110),
      }
    })
    return pos
  }
  const r = n === 2 ? cx - 110 : Math.min(cy - 55, (cx - 70) / 1.35)
  nodes.forEach((node, i) => {
    const a =
      n === 2 ? (i === 0 ? Math.PI : 0) : (2 * Math.PI * i) / n - Math.PI / 2
    pos[node.id] = {
      x: cx + r * Math.cos(a) * (n === 2 ? 1 : 1.35),
      y: cy + r * Math.sin(a),
    }
  })
  return pos
}

const labelWidth = (lines: string[]) =>
  Math.max(...lines.map((l) => l.length)) * 6.6 + 14

const unit = (dx: number, dy: number) => {
  const l = Math.hypot(dx, dy) || 1
  return { x: dx / l, y: dy / l }
}

/** Directed graph drawn in SVG: curved edges so A->B and B->A never overlap, labels on edges. */
export function FlowGraph({
  nodes,
  edges,
  layout = 'circle',
  height = 420,
  width: fullWidth = 760,
  labelsOnHover = false,
  onNodeClick,
  className,
}: Props) {
  const [hover, setHover] = useState<string | null>(null)
  // One SVG unit = one pixel up to the full width, so the text never gets smaller than it is set.
  const box = useRef<HTMLDivElement>(null)
  const [room, setRoom] = useState(fullWidth)
  useLayoutEffect(() => {
    const el = box.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const measure = () => {
      if (el.clientWidth) setRoom(el.clientWidth)
    }
    measure()
    const ro = new ResizeObserver(measure)
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  const scrolls = nodes.length > DENSE_NODES && room < fullWidth
  const W = scrolls ? fullWidth : Math.min(fullWidth, Math.max(280, Math.floor(room)))
  const narrow = W < NARROW
  useLayoutEffect(() => {
    const el = box.current
    if (el && scrolls) el.scrollLeft = (el.scrollWidth - el.clientWidth) / 2
  }, [scrolls])
  const pos = useMemo(
    () => positions(nodes, layout, W, height),
    [nodes, layout, W, height]
  )

  const paths = useMemo(() => {
    const pairCount: Record<string, number> = {}
    return edges.map((e) => {
      const s = pos[e.source]
      const t = pos[e.target]
      if (!s || !t) return null
      const key = [e.source, e.target].sort().join('|')
      const k = (pairCount[key] = (pairCount[key] ?? 0) + 1)
      const d = unit(t.x - s.x, t.y - s.y)
      const nrm = { x: -d.y, y: d.x }
      const dist = Math.hypot(t.x - s.x, t.y - s.y)
      // Narrow: arrows bow outwards and leave the middle to the one between two accounts side by side.
      const level = Math.abs(t.y - s.y) < 10
      const bend =
        narrow && layout === 'circle' && nodes.length > 2
          ? level
            ? 60
            : -45
          : Math.min(dist * 0.18, 60) * (1 + (k - 1) * 0.7)
      const mid = { x: (s.x + t.x) / 2, y: (s.y + t.y) / 2 }
      const c = { x: mid.x + nrm.x * bend, y: mid.y + nrm.y * bend }
      const u1 = unit(c.x - s.x, c.y - s.y)
      const u2 = unit(c.x - t.x, c.y - t.y)
      const p1 = { x: s.x + u1.x * (R_NODE + 2), y: s.y + u1.y * (R_NODE + 2) }
      const p2 = { x: t.x + u2.x * (R_NODE + 7), y: t.y + u2.y * (R_NODE + 7) }
      const lbl = {
        x: 0.25 * p1.x + 0.5 * c.x + 0.25 * p2.x,
        y: 0.25 * p1.y + 0.5 * c.y + 0.25 * p2.y,
      }
      // Narrow: "Step 1 · 09-04 12:53" takes two lines. Labels left and right of the middle never touch, or leave the drawing.
      const lines = narrow ? e.lines?.flatMap((l, i) => (i ? l : l.split(' · '))) : e.lines
      const half = lines ? labelWidth(lines) / 2 : 0
      if (layout === 'circle' && !labelsOnHover && Math.abs(lbl.x - W / 2) > 8) {
        const side = Math.sign(lbl.x - W / 2)
        lbl.x = W / 2 + side * Math.max(Math.abs(lbl.x - W / 2), half + 6)
      }
      lbl.x = Math.min(W - half - 1, Math.max(half + 1, lbl.x))
      return { e, lines, d: `M${p1.x},${p1.y} Q${c.x},${c.y} ${p2.x},${p2.y}`, lbl }
    })
  }, [edges, pos, narrow, labelsOnHover, W, layout, nodes.length])

  const color = (e: GraphEdge) =>
    e.danger
      ? 'var(--viz-laundering)'
      : e.highlight
        ? 'var(--viz-method)'
        : 'var(--viz-axis)'

  return (
    <div ref={box} className={cn('w-full', scrolls && 'overflow-x-auto', className)}>
    <svg
      viewBox={`0 0 ${W} ${height}`}
      className='h-auto w-full select-none'
      style={scrolls ? { width: fullWidth, maxWidth: 'none' } : undefined}
      role='img'
      aria-label='Money-flow graph'
    >
      <defs>
        {['method', 'laundering', 'axis'].map((m) => (
          <marker
            key={m}
            id={`arrow-${m}`}
            viewBox='0 0 10 10'
            refX='5'
            refY='5'
            markerWidth='6'
            markerHeight='6'
            orient='auto-start-reverse'
          >
            <path d='M0,0 L10,5 L0,10 z' fill={`var(--viz-${m})`} />
          </marker>
        ))}
      </defs>

      {paths.map((p) => {
        if (!p) return null
        const { e } = p
        const m = e.danger ? 'laundering' : e.highlight ? 'method' : 'axis'
        const active = hover === e.id
        return (
          <g
            key={e.id}
            onMouseEnter={() => setHover(e.id)}
            onMouseLeave={() => setHover(null)}
            onClick={() => setHover(e.id)}
          >
            <path d={p.d} stroke='transparent' strokeWidth={18} fill='none' />
            <path
              d={p.d}
              fill='none'
              stroke={color(e)}
              strokeWidth={(e.highlight || e.danger ? 2.5 : 1.5) + (active ? 1.5 : 0)}
              strokeDasharray={e.danger ? '6 4' : undefined}
              markerEnd={`url(#arrow-${m})`}
              opacity={hover && !active ? 0.35 : 1}
            >
              {e.title && <title>{e.title}</title>}
            </path>
            {p.lines && !labelsOnHover && (
              <EdgeLabel x={p.lbl.x} y={p.lbl.y} lines={p.lines} dim={!!hover && !active} />
            )}
          </g>
        )
      })}

      {labelsOnHover &&
        paths.map((p) =>
          p && p.lines && hover === p.e.id ? (
            <EdgeLabel key={`l-${p.e.id}`} x={p.lbl.x} y={p.lbl.y} lines={p.lines} dim={false} />
          ) : null
        )}

      {nodes.map((n) => {
        const p = pos[n.id]
        if (!p) return null
        const above = p.y < height / 2 - 10
        return (
          <g
            key={n.id}
            transform={`translate(${p.x},${p.y})`}
            className={cn(onNodeClick && n.clickable !== false && 'cursor-pointer')}
            onClick={() => n.clickable !== false && onNodeClick?.(n.id)}
          >
            <circle
              r={R_NODE}
              className={cn(
                'stroke-2',
                n.focus
                  ? 'fill-primary stroke-primary'
                  : 'fill-card stroke-foreground/40 hover:stroke-foreground'
              )}
            />
            <text
              textAnchor='middle'
              dy='0.35em'
              className={cn(
                'text-[11px] font-semibold',
                n.focus ? 'fill-primary-foreground' : 'fill-foreground'
              )}
            >
              {n.label}
            </text>
            {n.sublabel && (
              <text
                textAnchor='middle'
                y={above ? -R_NODE - 8 : R_NODE + 16}
                // a halo in the card colour keeps the text readable where an arrow passes behind it
                className='fill-muted-foreground stroke-card font-mono text-[11px] [paint-order:stroke]'
                strokeWidth={4}
                strokeLinejoin='round'
              >
                {n.sublabel}
              </text>
            )}
            <title>{n.id}</title>
          </g>
        )
      })}
    </svg>
    </div>
  )
}

function EdgeLabel({
  x,
  y,
  lines,
  dim,
}: {
  x: number
  y: number
  lines: string[]
  dim: boolean
}) {
  const w = labelWidth(lines)
  const h = lines.length * 15 + 8
  return (
    <g transform={`translate(${x},${y})`} opacity={dim ? 0.35 : 1}>
      <rect
        x={-w / 2}
        y={-h / 2}
        width={w}
        height={h}
        rx={6}
        className='fill-background stroke-border'
      />
      {lines.map((l, i) => (
        <text
          key={i}
          textAnchor='middle'
          y={-h / 2 + 16 + i * 15}
          className={cn(
            'text-[11px] tabular-nums',
            i === 0 ? 'fill-foreground font-semibold' : 'fill-muted-foreground'
          )}
        >
          {l}
        </text>
      ))}
    </g>
  )
}
