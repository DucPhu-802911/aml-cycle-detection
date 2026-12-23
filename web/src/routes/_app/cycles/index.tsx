import { createFileRoute } from '@tanstack/react-router'
import { parseCyclesSearch } from '@/lib/list-search'
import { Cycles } from '@/features/cycles'

export const Route = createFileRoute('/_app/cycles/')({
  validateSearch: parseCyclesSearch,
  component: Cycles,
})
