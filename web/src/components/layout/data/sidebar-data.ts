import {
  BellRing,
  Briefcase,
  FileUp,
  Info,
  LayoutDashboard,
  Layers,
  Network,
  Repeat,
  ShieldAlert,
  SlidersHorizontal,
  UserSearch,
  Workflow,
} from 'lucide-react'
import { type SidebarData } from '../types'

export const sidebarData: SidebarData = {
  navGroups: [
    {
      title: 'Analysis',
      items: [
        { title: 'Overview', url: '/', icon: LayoutDashboard },
        { title: 'Score my data', url: '/score', icon: FileUp },
        { title: 'Alert queue', url: '/alerts', icon: BellRing },
        { title: 'Multi-typology', url: '/typologies', icon: Layers },
        { title: 'Cycle explorer', url: '/cycles', icon: Repeat },
        { title: 'Account lookup', url: '/accounts', icon: UserSearch },
        { title: 'Window sensitivity', url: '/sensitivity', icon: SlidersHorizontal },
      ],
    },
    {
      title: 'Monitoring',
      items: [
        { title: 'Alert queue', url: '/monitoring/alerts', icon: ShieldAlert },
        { title: 'Cases', url: '/monitoring/cases', icon: Briefcase },
      ],
    },
    {
      title: 'Engineering',
      items: [
        { title: 'Data pipeline', url: '/pipeline', icon: Workflow },
        { title: 'About', url: '/about', icon: Info },
      ],
    },
  ],
}

export const brand = { name: 'RoundTrip AML', tagline: 'Cycle detection · 5 M tx', icon: Network }
