import { createFileRoute } from '@tanstack/react-router'
import { Typologies } from '@/features/typologies'

export const Route = createFileRoute('/_app/typologies')({
  component: Typologies,
})
