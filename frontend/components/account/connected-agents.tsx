'use client'

import { useEffect, useState } from 'react'
import { apiRequest } from '@/lib/api'
import { Button } from '@/components/ui/button'

type Agent = {
  id: string
  client_name: string
  client_id: string
  scopes: string[]
  first_used_at: string
  last_used_at: string
  spending_approved: boolean
}

const endpoint = '/me/agent-connections'

export function ConnectedAgents() {
  const [agents, setAgents] = useState<Agent[] | null>(null)
  const [error, setError] = useState('')
  const [pending, setPending] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    apiRequest<Agent[]>(endpoint, { signal: controller.signal })
      .then(setAgents)
      .catch(() => {
        if (!controller.signal.aborted) setError('Could not load connected agents.')
      })
    return () => controller.abort()
  }, [])

  async function toggleSpending(agent: Agent) {
    const enabled = !agent.spending_approved
    if (enabled && !window.confirm('Allow this client on all devices to charge your OpenAI or Google accounts for brands with Agent Access?')) return
    setPending(agent.id)
    setError('')
    try {
      await apiRequest(endpoint + '/' + agent.id + '/spending?enabled=' + enabled, { method: 'PUT' })
      setAgents(current => current?.map(row => row.id === agent.id ? { ...row, spending_approved: enabled } : row) ?? [])
    } catch {
      setError('Could not update spending. Check that generation is enabled and the agent has read and write access.')
    } finally {
      setPending('')
    }
  }

  async function disconnect(agent: Agent) {
    if (!window.confirm('Disconnect this agent on all devices? Access cannot be restored by signing in again. Already submitted images may still incur charges.')) return
    setPending(agent.id)
    setError('')
    try {
      await apiRequest(endpoint + '/' + agent.id, { method: 'DELETE' })
      setAgents(current => current?.filter(row => row.id !== agent.id) ?? [])
    } catch {
      setError('Could not disconnect this agent. Try again.')
    } finally {
      setPending('')
    }
  }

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
          <h3 className="break-all font-semibold">{agent.client_name}</h3>
          {agent.client_id !== agent.client_name && <p className="break-all">{agent.client_id}</p>}
          <p>Last granted permissions · {agent.scopes.join(', ')}</p>
          <p>First used · {new Date(agent.first_used_at).toLocaleString()}</p>
          <p>Last used · {new Date(agent.last_used_at).toLocaleString()}</p>
          {(agent.spending_approved || (agent.scopes.includes('generations:write') && agent.scopes.includes('generations:read'))) && (
            <Button className="mr-2" disabled={!!pending} onClick={() => toggleSpending(agent)}>
              {agent.spending_approved ? 'Disable spending' : 'Allow paid generation'}
            </Button>
          )}
          <Button variant="outline" disabled={!!pending} onClick={() => disconnect(agent)}>
            {pending === agent.id ? 'Disconnecting…' : 'Disconnect'}
          </Button>
        </article>
      ))}
    </section>
  )
}
