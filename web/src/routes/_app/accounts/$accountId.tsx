import { createFileRoute } from '@tanstack/react-router'
import { AccountDetail } from '@/features/accounts/detail'

export const Route = createFileRoute('/_app/accounts/$accountId')({
  component: function AccountRoute() {
    const { accountId } = Route.useParams()
    return <AccountDetail key={accountId} accountId={accountId} />
  },
})
