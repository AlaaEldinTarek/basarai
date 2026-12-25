import type { ReactNode } from 'react'
import type { ChargeConfirmation } from '@/types'

/** What the user is being asked to approve, and why it may cost them. */
export function ChargeConfirmationCard({ confirmation, children }: { confirmation: ChargeConfirmation; children?: ReactNode }) {
  const requester = confirmation.from_agent ? confirmation.client_name || 'A connected agent' : 'The web app'
  return (
    <article className="mt-4 space-y-2 rounded-lg border p-4 text-sm">
      <h3 className="font-semibold">{confirmation.brand_name ?? 'Deleted brand'}</h3>
      <p>
        {requester} wants to start a paid generation that matches one whose provider charge Basar
        couldn&apos;t confirm. Your provider may charge you again.
      </p>
      {confirmation.prompt && <p className="whitespace-pre-wrap break-words">Prompt · {confirmation.prompt}</p>}
      {confirmation.provider && (
        <p className="text-muted-foreground">
          {confirmation.provider} · {confirmation.platform_preset} · logo {confirmation.logo_mode}
        </p>
      )}
      <p className="text-muted-foreground">Expires · {new Date(confirmation.expires_at).toLocaleString()}</p>
      {children}
    </article>
  )
}
