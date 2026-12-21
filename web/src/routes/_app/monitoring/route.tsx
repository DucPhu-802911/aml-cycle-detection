import { createFileRoute, Outlet } from '@tanstack/react-router'
import { MonitoringProvider } from '@/features/monitoring/context'

export const Route = createFileRoute('/_app/monitoring')({
  component: function MonitoringLayoutRoute() {
    return (
      <MonitoringProvider>
        <Outlet />
      </MonitoringProvider>
    )
  },
})
