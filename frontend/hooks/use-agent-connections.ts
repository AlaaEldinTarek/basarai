'use client'

import { useEffect, useState } from 'react'
import { apiRequest } from '@/lib/api'

type Agent = {
  id: string
  revoked_at: string | null
  client_id: string
  scopes: string[]
  first_used_at: string
  last_used_at: string
  spending_approved: boolean
}

const endpoint = '/me/agent-connections'

export function useAgentConnections() {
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
    setPending('spending:' + agent.id)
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
    if (!window.confirm('Disconnect this agent on all devices? Access cannot be restored by signing in again. Generations already dispatched may still incur charges.')) return
    setPending('disconnect:' + agent.id)
    setError('')
    try {
      await apiRequest(endpoint + '/' + agent.id, { method: 'DELETE' })
      setAgents(current => current?.map(row => row.id === agent.id ? { ...row, revoked_at: new Date().toISOString(), spending_approved: false } : row) ?? [])
    } catch {
      setError('Could not disconnect this agent. Try again.')
    } finally {
      setPending('')
    }
  }

  return { agents, error, pending, disconnect, toggleSpending }
}
