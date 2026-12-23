// @vitest-environment jsdom
import { type ReactNode } from 'react'
import {
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRouter,
} from '@tanstack/react-router'
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { type TypologyAlertRow } from '@/lib/api'
import { AlertTable } from '@/features/typologies'
import { ErrorBox } from './shared'

afterEach(cleanup)

async function renderInRouter(ui: ReactNode) {
  const router = createRouter({
    routeTree: createRootRoute({ component: () => ui }),
    history: createMemoryHistory(),
  })
  await router.load()
  render(<RouterProvider router={router as never} />)
}

const alert = (account: string, account_published?: boolean) =>
  ({
    alert_id: account,
    typology: 'FAN_OUT',
    account,
    day: '2022-09-01',
    account_published,
  }) as TypologyAlertRow

describe('ErrorBox', () => {
  it('says "not found" on a 404 and never blames the sleeping server', () => {
    const e = Object.assign(new Error('404 '), { status: 404 })
    render(<ErrorBox error={e} notFound='There is no cycle with this ID.' />)
    expect(document.body.textContent).toContain(
      'Not found. There is no cycle with this ID.'
    )
    expect(document.body.textContent).not.toMatch(/waking up/)
  })
  it('still explains the wake-up for other failures', () => {
    render(<ErrorBox error={new Error('Failed to fetch')} />)
    expect(document.body.textContent).toMatch(/waking up/)
  })
})

describe('typology alert accounts', () => {
  it('links only accounts that have a published profile', async () => {
    await renderInRouter(
      <AlertTable alerts={[alert('1_A', true), alert('2_B', false), alert('3_C')]} />
    )
    expect(screen.getAllByRole('link').map((a) => a.textContent)).toEqual(['1_A'])
    expect(screen.getByTitle('2_B · profile not published')).toBeTruthy()
    expect(document.body.textContent).toMatch(/profile not published/)
  })
})
