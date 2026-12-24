// @vitest-environment jsdom
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, expect, it } from 'vitest'
import { SearchProvider } from '@/context/search-provider'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { cycleId } from './command-menu'

beforeAll(() => {
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  window.HTMLElement.prototype.scrollIntoView ??= () => undefined
  window.scrollTo = () => undefined
})
afterEach(cleanup)

it('reads a cycle number the way people type it', () => {
  expect(['C3-00289', 'c3 289', 'c2-1', 'C4-00001', 'alerts'].map(cycleId)).toEqual([
    'C3-00289', 'C3-00289', 'C2-00001', null, null,
  ])
})

it('opens tools, cycles and accounts from the keyboard', async () => {
  const root = createRootRoute({ component: () => <SearchProvider><Outlet /></SearchProvider> })
  const page = (path: string) => createRoute({ getParentRoute: () => root, path, component: () => null })
  const router = createRouter({
    routeTree: root.addChildren(['/', '/sensitivity', '/accounts', '/cycles/$cycleId'].map(page)),
    history: createMemoryHistory(),
  })
  await router.load()
  render(<RouterProvider router={router as never} />)
  const go = async (text: string) => {
    await userEvent.keyboard('{Control>}k{/Control}')
    await userEvent.type(await screen.findByRole('combobox'), `${text}{Enter}`)
    await waitFor(() => expect(screen.queryByRole('combobox')).toBeNull())
    return router.state.location.href
  }
  expect(await go('window')).toBe('/sensitivity')
  expect(await go('c3 289')).toBe('/cycles/C3-00289')
  expect(await go('811B83280')).toBe('/accounts?q=811B83280')
})

it('a stacked table gives every cell the name of its column', () => {
  render(
    <Table stack>
      <TableHeader><TableRow><TableHead>Cycle</TableHead><TableHead>Duration</TableHead></TableRow></TableHeader>
      <TableBody><TableRow><TableCell>C3</TableCell><TableCell>6 h</TableCell></TableRow></TableBody>
    </Table>
  )
  expect(screen.getAllByRole('cell').map((c) => c.getAttribute('data-label'))).toEqual(['Cycle', 'Duration'])
})
