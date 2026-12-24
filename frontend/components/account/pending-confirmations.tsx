'use client'

import { usePendingConfirmations } from '@/hooks/use-charge-confirmations'
import { Button } from '@/components/ui/button'
import { ChargeConfirmationCard } from './charge-confirmation-card'

export function PendingConfirmations() {
  const { confirmations, error, pending, decide } = usePendingConfirmations()
  return (
    <section aria-labelledby="confirmations" className="mt-8 border-t pt-6">
      <h2 id="confirmations" className="text-xl font-semibold">Waiting for your confirmation</h2>
      <p className="mt-2 text-sm text-muted-foreground">
        Paid attempts that may repeat a charge your provider made without Basar receiving the image.
        Nothing runs until you approve it.
      </p>
      {error && <p role="alert" className="mt-3 text-sm text-destructive">{error}</p>}
      {!confirmations && !error && <p role="status">Loading requests…</p>}
      {confirmations?.length === 0 && <p className="mt-4 text-sm">Nothing is waiting.</p>}
      {confirmations?.map(confirmation => (
        <ChargeConfirmationCard key={confirmation.id} confirmation={confirmation}>
          <Button className="mr-2" disabled={!!pending} onClick={() => decide(confirmation, true)}>
            {pending === confirmation.id ? 'Saving…' : 'Approve paid attempt'}
          </Button>
          <Button variant="outline" disabled={!!pending} onClick={() => decide(confirmation, false)}>
            Decline
          </Button>
        </ChargeConfirmationCard>
      ))}
    </section>
  )
}
