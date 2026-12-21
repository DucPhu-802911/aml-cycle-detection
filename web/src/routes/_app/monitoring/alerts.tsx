import { createFileRoute } from '@tanstack/react-router'
import { MonitoringAlerts } from '@/features/monitoring/alerts'

export const Route = createFileRoute('/_app/monitoring/alerts')({
  component: MonitoringAlerts,
})
