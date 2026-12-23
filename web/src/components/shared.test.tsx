// @vitest-environment jsdom
import { type ReactNode } from 'react'
import {
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRouter,
} from '@tanstack/react-router'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { type TypologyAlertRow } from '@/lib/api'
import { AlertTable } from '@/features/typologies'
import { ErrorBox } from './shared'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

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

describe('typology alert list', () => {
  const answer = (body: object) => vi.fn(() => Promise.resolve(new Response(JSON.stringify(body))))
  const totals = { FAN_OUT: 3, PASS_THROUGH: 1 }

  it('says how many alerts exist and loads the rest', async () => {
    const fetchMock = answer({ offset: 1, alerts: [alert('2_B', true), alert('3_C', true)] })
    vi.stubGlobal('fetch', fetchMock)
    await renderInRouter(<AlertTable alerts={[alert('1_A', true)]} totals={totals} />)
    expect(document.body.textContent).toContain('showing 1 of 4')
    await userEvent.click(screen.getByRole('button', { name: /^Fan-out/ }))
    expect(document.body.textContent).toContain('showing 1 of 3')
    await userEvent.click(screen.getByRole('button', { name: 'Show 2 more' }))
    expect(String((fetchMock.mock.calls as unknown[][])[0][0])).toContain(
      '/api/typologies?typology=FAN_OUT&limit=150&offset=1'
    )
    expect(document.body.textContent).toContain('showing 3 of 3')
    expect(screen.queryByRole('button', { name: /more$/ })).toBeNull()
  })

  it('does not repeat rows when an older API ignores the offset', async () => {
    vi.stubGlobal('fetch', answer({ alerts: [alert('1_A', true)] }))
    await renderInRouter(<AlertTable alerts={[alert('1_A', true)]} totals={totals} />)
    await userEvent.click(screen.getByRole('button', { name: 'Show 3 more' }))
    expect(screen.getByRole('alert').textContent).toMatch(/could not be loaded/)
    expect(screen.getAllByRole('link')).toHaveLength(1)
  })
})
