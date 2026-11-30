import { createFileRoute } from '@tanstack/react-router'
import { Alerts } from '@/features/alerts'

export const Route = createFileRoute('/_app/alerts')({
  component: Alerts,
})
