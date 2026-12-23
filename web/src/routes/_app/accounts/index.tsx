import { createFileRoute } from '@tanstack/react-router'
import { parseAccountsSearch } from '@/lib/list-search'
import { Accounts } from '@/features/accounts'

export const Route = createFileRoute('/_app/accounts/')({
  validateSearch: parseAccountsSearch,
  component: Accounts,
})
