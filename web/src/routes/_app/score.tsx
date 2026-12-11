import { createFileRoute } from '@tanstack/react-router'
import { ScoreData } from '@/features/score'

export const Route = createFileRoute('/_app/score')({
  component: ScoreData,
})
