import { useId } from 'react'
import { useNavigate } from '@tanstack/react-router'
import { type Step } from '@/lib/api'
import { fmtAmount, fmtHours } from '@/lib/format'
import { cn } from '@/lib/utils'

type Pt = [number, number]
type Leg = { from: Pt; bend: Pt; to: Pt; text: Pt }
type Shape = { w: number; h: number; r: number; font: number; center: Pt; nodes: Pt[]; legs: Leg[] }

/** Two drawings of the same ring: a phone gets its own, so the words stay readable. */
const SHAPES: Record<'wide' | 'phone', Record<2 | 3, Shape>> = {
  wide: {
    3: {
      w: 600, h: 381, r: 28, font: 18, center: [300, 180],
      nodes: [[300, 65], [476, 255], [124, 255]],
      legs: [
        { from: [335, 66], bend: [450, 78], to: [472, 214], text: [507, 114] },
        { from: [451, 282], bend: [300, 342], to: [152, 283], text: [300, 336] },
        { from: [126, 220], bend: [142, 92], to: [262, 67], text: [88, 114] },
      ],
    },
    2: {
      w: 600, h: 381, r: 28, font: 18, center: [300, 180],
      nodes: [[112, 190], [488, 190]],
      legs: [
        { from: [132, 158], bend: [300, 34], to: [466, 155], text: [300, 60] },
        { from: [468, 222], bend: [300, 346], to: [134, 225], text: [300, 312] },
      ],
    },
  },
  phone: {
    3: {
      w: 342, h: 232, r: 17, font: 12.5, center: [171, 101],
      nodes: [[171, 30], [280, 147], [62, 147]],
      legs: [
        { from: [193, 31], bend: [264, 40], to: [277, 122], text: [299, 61] },
        { from: [264, 164], bend: [171, 200], to: [79, 164], text: [171, 198] },
        { from: [64, 125], bend: [74, 46], to: [147, 31], text: [43, 61] },
      ],
    },
    2: {
      w: 342, h: 232, r: 17, font: 12.5, center: [171, 110],
      nodes: [[48, 116], [294, 116]],
      legs: [
        { from: [60, 96], bend: [171, 20], to: [280, 94], text: [171, 32] },
        { from: [282, 136], bend: [171, 212], to: [62, 138], text: [171, 196] },
      ],
    },
  },
}

const LETTERS = ['A', 'B', 'C']

/** The money flow of one cycle, for the dark band. A click on an account opens its profile. */
export function Ring({ steps, hours, className }: { steps: Step[]; hours: number; className?: string }) {
  return (
    <div className={className}>
      <Drawing shape='wide' steps={steps} hours={hours} className='hidden sm:block' />
      <Drawing shape='phone' steps={steps} hours={hours} className='sm:hidden' />
    </div>
  )
}

function Drawing({ shape, steps, hours, className }: { shape: 'wide' | 'phone'; steps: Step[]; hours: number; className: string }) {
  const navigate = useNavigate()
  const id = useId()
  const s = SHAPES[shape][steps.length === 2 ? 2 : 3]
  const small = s.font * (shape === 'wide' ? 0.83 : 0.88)
  const open = (account: string) => void navigate({ to: '/accounts/$accountId', params: { accountId: account } })
  return (
    <svg viewBox={`0 0 ${s.w} ${s.h}`} className={cn('w-full tabular-nums', className)} role='group' aria-label='Money flow'>
      <defs>
        <marker id={id} viewBox='0 0 10 10' refX='5' refY='5' markerWidth='6' markerHeight='6' orient='auto-start-reverse'>
          <path d='M0 0 10 5 0 10z' fill='#79f0d9' />
        </marker>
      </defs>
      {s.legs.map((l, i) => {
        const step = steps[i]
        const amount = fmtAmount(step.amount_paid, step.currency_paid)
        return (
          <g key={step.tx_id}>
            <path
              d={`M${l.from} Q${l.bend} ${l.to}`}
              fill='none'
              stroke='#79f0d9'
              strokeWidth={shape === 'wide' ? 2.6 : 1.7}
              markerEnd={`url(#${id})`}
            />
            <text x={l.text[0]} y={l.text[1]} textAnchor='middle' fill='#fff' fontSize={amount.length > 15 ? s.font * 0.82 : s.font} fontWeight={600}>
              {amount}
              <tspan x={l.text[0]} dy={s.font * 1.18} fill='#b6cdf8' fontSize={small} fontWeight={400}>
                {step.ts.slice(11, 16)}
              </tspan>
            </text>
          </g>
        )
      })}
      <text x={s.center[0]} y={s.center[1] + s.font * 0.7} textAnchor='middle' fill='#fff' fontSize={s.font * 2} fontWeight={700}>
        {fmtHours(hours)}
        <tspan x={s.center[0]} dy={s.font * 1.7} fill='#b6cdf8' fontSize={small} fontWeight={400}>
          Return time
        </tspan>
      </text>
      {s.nodes.map(([x, y], i) => (
        <g
          key={LETTERS[i]}
          role='link'
          tabIndex={0}
          aria-label={`Account ${LETTERS[i]}, ${steps[i].src}`}
          className='group cursor-pointer outline-none'
          onClick={() => open(steps[i].src)}
          onKeyDown={(e) => e.key === 'Enter' && open(steps[i].src)}
        >
          <title>{`${steps[i].src} · ${steps[i].src_entity}`}</title>
          <circle
            cx={x}
            cy={y}
            r={s.r * 1.34}
            className='fill-white/13 transition-[fill] group-hover:fill-white/30 group-focus-visible:fill-white/45'
          />
          <circle cx={x} cy={y} r={s.r} fill={i ? '#eaf2ff' : '#79f0d9'} />
          <text x={x} y={y + s.r * 0.26} textAnchor='middle' fontSize={s.r * 0.75} fontWeight={700} fill='#10244a'>
            {LETTERS[i]}
          </text>
        </g>
      ))}
    </svg>
  )
}
