'use client'

import { useRef, useState } from 'react'
import { apiRequest, ApiError } from '@/lib/api'
import { decideChargeConfirmation } from '@/hooks/use-charge-confirmations'
import type { GenerateRequest, GenerationResponse } from '@/types'

export type GenerateState =
  | { status: 'idle' }
  | { status: 'submitting' }
  | { status: 'success'; result: GenerationResponse }
  | { status: 'error'; code: string; message: string }

interface UseGenerateResult {
  state: GenerateState
  generate: (body: GenerateRequest) => Promise<void>
  reset: () => void
}

// Failures where the server may still have run (or be running) the
// Generation. Resubmitting the same inputs after one of these reuses the
// idempotency key, so the backend returns the original outcome instead of
// charging the provider again.
const UNCERTAIN_CODES = new Set(['GENERATION_PENDING', 'GATEWAY_TIMEOUT', 'BACKEND_UNREACHABLE', 'UNKNOWN'])

export const CONFIRM_MESSAGE =
  'This matches a generation your provider may have charged you for without Basar receiving the image. Start a new paid generation anyway?'

function isUncertainFailure(err: unknown): boolean {
  if (err instanceof ApiError) return UNCERTAIN_CODES.has(err.code)
  // fetch() itself failed (network error): the request may have arrived.
  return true
}

export function useGenerate(brandId: string): UseGenerateResult {
  const [state, setState] = useState<GenerateState>({ status: 'idle' })
  // One idempotency key per intentional Generation; kept only while its
  // outcome is unknown so a retry of the same inputs is deduplicated.
  const pendingRequest = useRef<{ inputs: string; key: string } | null>(null)

  function send(body: GenerateRequest, key: string) {
    return apiRequest<GenerationResponse>(`/brands/${brandId}/generate`, {
      method: 'POST',
      body: JSON.stringify(body),
      headers: { 'Idempotency-Key': key },
    })
  }

  // The server decides when a request may repeat an Uncertain Outcome's
  // charge (ADR 0005). It answers CONFIRMATION_REQUIRED without reserving
  // anything; the user's answer is recorded server-side before a resend.
  async function sendWithConfirmation(body: GenerateRequest, key: string) {
    try {
      return await send(body, key)
    } catch (err) {
      if (!(err instanceof ApiError) || err.code !== 'CONFIRMATION_REQUIRED') throw err
      const confirmationId = String(err.details.confirmation_id)
      const approve = window.confirm(CONFIRM_MESSAGE)
      await decideChargeConfirmation(confirmationId, approve)
      if (!approve) throw new ApiError('Not started. Nothing was charged.', 'CONFIRMATION_DECLINED')
      return send(body, key)
    }
  }

  async function generate(body: GenerateRequest) {
    const inputs = JSON.stringify([brandId, body])
    const key =
      pendingRequest.current?.inputs === inputs
        ? pendingRequest.current.key
        : crypto.randomUUID()
    pendingRequest.current = { inputs, key }

    setState({ status: 'submitting' })
    try {
      const result = await sendWithConfirmation(body, key)
      pendingRequest.current = null
      setState({ status: 'success', result })
    } catch (err) {
      if (!isUncertainFailure(err)) pendingRequest.current = null
      const code = err instanceof ApiError ? err.code : 'UNKNOWN'
      const message =
        err instanceof Error ? err.message : 'Something went wrong. Please try again.'
      setState({ status: 'error', code, message })
    }
  }

  function reset() {
    setState({ status: 'idle' })
  }

  return { state, generate, reset }
}
