'use client'

import { useRef, useState } from 'react'
import { apiRequest, ApiError } from '@/lib/api'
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

  const uncertainCharge = useRef(false)

  async function generate(body: GenerateRequest) {
    if (uncertainCharge.current && !window.confirm('The previous generation may have been charged. Start a new paid generation?')) return
    uncertainCharge.current = false
    const inputs = JSON.stringify([brandId, body])
    const key =
      pendingRequest.current?.inputs === inputs
        ? pendingRequest.current.key
        : crypto.randomUUID()
    pendingRequest.current = { inputs, key }

    setState({ status: 'submitting' })
    try {
      const result = await apiRequest<GenerationResponse>(
        `/brands/${brandId}/generate`,
        {
          method: 'POST',
          body: JSON.stringify(body),
          headers: { 'Idempotency-Key': key },
        },
      )
      pendingRequest.current = null
      setState({ status: 'success', result })
    } catch (err) {
      if (!isUncertainFailure(err)) pendingRequest.current = null
      const code = err instanceof ApiError ? err.code : 'UNKNOWN'
      uncertainCharge.current = code === 'PROVIDER_OUTCOME_UNKNOWN'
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
