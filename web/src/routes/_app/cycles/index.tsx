import { createFileRoute } from '@tanstack/react-router'
import { Cycles } from '@/features/cycles'

export const Route = createFileRoute('/_app/cycles/')({
  component: Cycles,
})
