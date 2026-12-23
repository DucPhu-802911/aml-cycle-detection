// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

vi.mock('@/components/layout/header', () => ({ Header: () => null }))
vi.mock('@/components/layout/main', () => ({
  Main: ({ children }: { children: React.ReactNode }) => <main>{children}</main>,
}))
const { Page, WindowSlider } = await import('./shared')

afterEach(cleanup)

const page = (title: React.ReactNode) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Page title={title} actions={<WindowSlider value={24} onChange={() => {}} />}>
        body
      </Page>
    </QueryClientProvider>
  )

it('header actions and the window slider wrap on a narrow screen', () => {
  page('Cycles')
  const slider = document.querySelector('input[type=range]')!.parentElement!.parentElement!
  expect(slider.classList.contains('flex-wrap')).toBe(true)
  expect(slider.parentElement!.classList.contains('flex-wrap')).toBe(true)
})

it('the tab title follows the page heading', () => {
  const { unmount } = page(<span>Cycle <b>C3-00601</b></span>)
  expect(document.title).toBe('Cycle C3-00601 · RoundTrip AML')
  unmount()
  page('Alert queue')
  expect(document.title).toBe('Alert queue · RoundTrip AML')
})
