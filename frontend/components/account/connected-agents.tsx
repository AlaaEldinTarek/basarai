'use client'

import { useAgentConnections } from '@/hooks/use-agent-connections'
import { Button } from '@/components/ui/button'

export function ConnectedAgents() {
  const { agents, error, pending, disconnect, toggleSpending } = useAgentConnections()
  return (
    <section aria-labelledby="agents" className="mt-8 border-t pt-6">
      <h2 id="agents" className="text-xl font-semibold">Connected agents</h2>
      <p className="mt-2 text-sm text-muted-foreground">
        Agents can only access brands where you enabled Agent Access.
      </p>
      {error && <p role="alert" className="mt-3 text-sm text-destructive">{error}</p>}
      {!agents && !error && <p role="status">Loading connections…</p>}
      {agents?.length === 0 && <p className="mt-4 text-sm">No agents connected.</p>}
      {agents?.map(agent => (
        <article className="mt-4 space-y-2 rounded-lg border p-4 text-sm" key={agent.id}>
          <h3 className="break-all font-semibold">{agent.client_name || agent.client_id}</h3>
          {agent.client_name && agent.client_name !== agent.client_id && (
            <p className="break-all text-muted-foreground">Client ID · {agent.client_id}</p>
          )}
          <p>Last granted permissions · {agent.scopes.join(', ')}</p>
          <p>First used · {new Date(agent.first_used_at).toLocaleString()}</p>
          <p>Last used · {new Date(agent.last_used_at).toLocaleString()}</p>
          {agent.revoked_at ? (
            <p role="status">Blocked on all devices since {new Date(agent.revoked_at).toLocaleString()}. Signing in again cannot restore access for this client ID.</p>
          ) : <>
          {(agent.spending_approved || (agent.scopes.includes('generations:write') && agent.scopes.includes('generations:read'))) && (
            <Button className="mr-2" disabled={!!pending} onClick={() => toggleSpending(agent)}>
              {pending === 'spending:' + agent.id ? 'Saving…' : agent.spending_approved ? 'Disable spending' : 'Allow paid generation'}
            </Button>
          )}
          <Button variant="outline" disabled={!!pending} onClick={() => disconnect(agent)}>
            {pending === 'disconnect:' + agent.id ? 'Disconnecting…' : 'Disconnect'}
          </Button>
          </>}
        </article>
      ))}
    </section>
  )
}
