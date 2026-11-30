import { createFileRoute } from '@tanstack/react-router'
import { CycleDetail } from '@/features/cycles/detail'

export const Route = createFileRoute('/_app/cycles/$cycleId')({
  component: function CycleRoute() {
    const { cycleId } = Route.useParams()
    return <CycleDetail key={cycleId} cycleId={cycleId} />
  },
})
