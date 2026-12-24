import { Outlet } from '@tanstack/react-router'
import { SearchProvider } from '@/context/search-provider'
import { Footer } from '@/components/layout/footer'
import { Header } from '@/components/layout/header'
import { SkipToMain } from '@/components/skip-to-main'

export function AuthenticatedLayout() {
  return (
    <SearchProvider>
      <SkipToMain />
      <div className='flex min-h-svh flex-col'>
        <Header />
        <main id='content' tabIndex={-1} className='wrap grow pt-6 pb-10 outline-none sm:pt-9 sm:pb-14'>
          <Outlet />
        </main>
        <Footer />
      </div>
    </SearchProvider>
  )
}
