import { createFileRoute } from '@tanstack/react-router'
import { MonitoringCaseDetail } from '@/features/monitoring/case-detail'

export const Route = createFileRoute('/_app/monitoring/cases/$caseId')({
  component: function MonitoringCaseDetailRoute() {
    const { caseId } = Route.useParams()
    return <MonitoringCaseDetail key={caseId} caseId={caseId} />
  },
})
