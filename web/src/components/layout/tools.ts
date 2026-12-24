import {
  Clock,
  Database,
  FolderOpen,
  Inbox,
  Info,
  Layers,
  type LucideIcon,
  RefreshCw,
  ShieldCheck,
  SlidersHorizontal,
  Upload,
  UserSearch,
} from 'lucide-react'

export type Tool = {
  title: string
  to: string
  hash?: string
  icon: LucideIcon
  /** other words people look for */
  words?: string
}

/** Every tool of the site, in the order of the work. The search panel is the only menu. */
export const TOOLS: Tool[] = [
  { title: 'Cycle alerts', to: '/alerts', icon: Inbox, words: 'queue ranked cases review' },
  { title: 'Cycle explorer', to: '/cycles', icon: RefreshCw, words: 'round trips filter list csv' },
  { title: 'Account lookup', to: '/accounts', icon: UserSearch, words: 'bank entity customer' },
  { title: 'Score my data', to: '/score', icon: Upload, words: 'upload csv model lightgbm' },
  { title: 'Window sensitivity', to: '/sensitivity', icon: Clock, words: 'hours precision recall baseline results charts' },
  { title: 'Multi-typology', to: '/typologies', icon: Layers, words: 'fan-out pass-through rules combined' },
  { title: 'Risk simulator', to: '/alerts', hash: 'simulator', icon: SlidersHorizontal, words: 'what-if weights capacity' },
  { title: 'Bank alerts', to: '/monitoring/alerts', icon: ShieldCheck, words: 'monitoring demo bank sign in' },
  { title: 'Investigation cases', to: '/monitoring/cases', icon: FolderOpen, words: 'monitoring str sar analyst reviewer' },
  { title: 'Data pipeline', to: '/pipeline', icon: Database, words: 'spark cleaning quality checks dbt' },
  { title: 'About', to: '/about', icon: Info, words: 'method model evaluation limits source code' },
]

/** The page a detail page belongs to, for the path above its title. */
export const toolOf = (pathname: string) => TOOLS.find((t) => !t.hash && pathname.startsWith(`${t.to}/`))

/** The case the home page opens with, until the live queue answers. */
export const FEATURED_CYCLE = 'C3-00289'
