'use client'

import { useCallback, useEffect, useState } from 'react'
import type { ChargeConfirmation } from '@/types'
import { apiRequest, ApiError } from '@/lib/api'

const endpoint = '/me/charge-confirmations'

export function decideChargeConfirmation(id: string, approve: boolean) {
  return apiRequest<{ id: string; state: ChargeConfirmation['state'] }>(
    `${endpoint}/${id}/${approve ? 'approve' : 'decline'}`,
    { method: 'POST' },
  )
}

function errorMessage(err: unknown) {
  return err instanceof ApiError ? err.message : 'Could not save your decision. Try again.'
}

/** Paid attempts waiting for the user's Charge Confirmation. */
export function usePendingConfirmations() {
  const [confirmations, setConfirmations] = useState<ChargeConfirmation[] | null>(null)
  const [error, setError] = useState('')
  const [pending, setPending] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    apiRequest<ChargeConfirmation[]>(endpoint, { signal: controller.signal })
      .then(setConfirmations)
      .catch(() => {
        if (!controller.signal.aborted) setError('Could not load requests waiting for confirmation.')
      })
    return () => controller.abort()
  }, [])

  async function decide(confirmation: ChargeConfirmation, approve: boolean) {
    setPending(confirmation.id)
    setError('')
    try {
      await decideChargeConfirmation(confirmation.id, approve)
      setConfirmations(current => current?.filter(row => row.id !== confirmation.id) ?? [])
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setPending('')
    }
  }

  return { confirmations, error, pending, decide }
}

/** One Charge Confirmation, for the page an Agent Client links to. */
export function useChargeConfirmation(id: string) {
  const [confirmation, setConfirmation] = useState<ChargeConfirmation | null>(null)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      setConfirmation(await apiRequest<ChargeConfirmation>(`${endpoint}/${id}`, { signal }))
    } catch (err) {
      if (!signal?.aborted) setError(err instanceof ApiError && err.code === 'CONFIRMATION_NOT_FOUND' ? 'This confirmation does not exist.' : 'Could not load this confirmation.')
    }
  }, [id])

  useEffect(() => {
    const controller = new AbortController()
    load(controller.signal)
    return () => controller.abort()
  }, [load])

  async function decide(approve: boolean) {
    setSaving(true)
    setError('')
    try {
      await decideChargeConfirmation(id, approve)
      await load()
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setSaving(false)
    }
  }

  return { confirmation, error, saving, decide }
}
