import { createFileRoute } from '@tanstack/react-router'
import { MonitoringCases } from '@/features/monitoring/cases'

export const Route = createFileRoute('/_app/monitoring/cases/')({
  component: MonitoringCases,
})
