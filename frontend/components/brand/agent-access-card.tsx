'use client'

import { useEffect, useState } from 'react'
import { apiRequest } from '@/lib/api'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { cn } from '@/lib/utils'
import { AgentAccess } from '@/types'

interface AgentAccessCardProps {
  brandId: string
}

export function AgentAccessCard({ brandId }: AgentAccessCardProps) {
  const [enabled, setEnabled] = useState<boolean | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    apiRequest<AgentAccess>(`/brands/${brandId}/agent-access`)
      .then((result) => {
        if (!cancelled) setEnabled(result.agent_access_enabled)
      })
      .catch((err) => {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : 'Failed to load agent access')
        }
      })
    return () => {
      cancelled = true
    }
  }, [brandId])

  const handleToggle = async () => {
    if (enabled === null) return
    setSaving(true)
    setError(null)
    try {
      const result = await apiRequest<AgentAccess>(`/brands/${brandId}/agent-access`, {
        method: 'PUT',
        body: JSON.stringify({ agent_access_enabled: !enabled }),
      })
      setEnabled(result.agent_access_enabled)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to update agent access')
    } finally {
      setSaving(false)
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-[16px]">Agent access</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex items-start justify-between gap-4">
          <div className="space-y-1.5 text-[13px] text-muted-foreground">
            <p>
              Let your connected AI agents (such as Claude or Codex) see this brand, read its
              Brand Kit and history, and start generations for it.
            </p>
            <p>
              Agents with generation permission may start paid generations, which can charge
              your OpenAI or Google account through this brand&apos;s provider keys.
            </p>
            <p>
              Turning this off hides the brand from agents and cancels their queued work for it.
              A generation already sent to the provider may still complete, and image links
              already shared stay valid until they expire.
            </p>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={enabled === true}
            aria-label="Allow agent access"
            onClick={handleToggle}
            disabled={enabled === null || saving}
            className={cn(
              'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors disabled:opacity-50',
              enabled ? 'bg-primary' : 'bg-input'
            )}
          >
            <span
              className={cn(
                'inline-block h-5 w-5 rounded-full bg-background shadow-xs transition-transform',
                enabled ? 'translate-x-5' : 'translate-x-0.5'
              )}
            />
          </button>
        </div>
        {error && <p className="text-[13px] text-destructive">{error}</p>}
      </CardContent>
    </Card>
  )
}
