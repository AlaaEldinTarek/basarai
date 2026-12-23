'use client'

import Link from 'next/link'
import { useParams } from 'next/navigation'
import { useChargeConfirmation } from '@/hooks/use-charge-confirmations'
import { ChargeConfirmationCard } from '@/components/account/charge-confirmation-card'
import { Button } from '@/components/ui/button'

const outcome: Record<string, string> = {
  approved: 'Approved. The agent can now send the request again with the same idempotency key.',
  consumed: 'Approved and used.',
  declined: 'Declined. Nothing was charged.',
  expired: 'This confirmation expired. Nothing was charged.',
}

export default function ChargeConfirmationPage() {
  const { confirmationId } = useParams<{ confirmationId: string }>()
  const { confirmation, error, saving, decide } = useChargeConfirmation(confirmationId)
  return (
    <div className="mx-auto max-w-[620px]">
      <h1 className="mb-6 text-[30px] font-semibold leading-[1.16] tracking-tight">Confirm a paid attempt</h1>
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      {!confirmation && !error && <p role="status">Loading…</p>}
      {confirmation && (
        <ChargeConfirmationCard confirmation={confirmation}>
          {confirmation.state === 'pending' ? (
            <>
              <Button className="mr-2" disabled={saving} onClick={() => decide(true)}>
                {saving ? 'Saving…' : 'Approve paid attempt'}
              </Button>
              <Button variant="outline" disabled={saving} onClick={() => decide(false)}>Decline</Button>
            </>
          ) : (
            <p role="status">{outcome[confirmation.state]}</p>
          )}
        </ChargeConfirmationCard>
      )}
      <p className="mt-6 text-sm"><Link className="underline" href="/account">Back to account</Link></p>
    </div>
  )
}
