import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { GeneratorForm } from './generator-form'
import { CONFIRM_MESSAGE } from '@/hooks/use-generate'

const providerMessage = "The provider has reported a rate or quota limit. Check your provider account, limits and billing. Basar's Agent Allowance was not the cause."

function mockProviderFailure(code: string, message: string) {
  const submit = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    if (String(input).endsWith('/keys')) {
      return Response.json([{ provider: 'openai', is_active: true }])
    }
    if (!String(input).endsWith('/generate')) throw new Error('Unexpected request')
    submit()
    return Response.json({ error: { code, message, request_id: 'test' } }, { status: 502 })
  }))
  window.Clerk = {
    loaded: true,
    session: { getToken: async () => 'test-session' },
    signOut: vi.fn(),
  }
  return submit
}

async function submitGeneration() {
  render(<GeneratorForm brandId="brand" brandName="Test Brand" brandHasLogo={false} />)
  fireEvent.change(screen.getByPlaceholderText('Describe the image…'), {
    target: { value: 'A red gift box' },
  })
  const generate = screen.getByRole<HTMLButtonElement>('button', { name: 'Generate' })
  await waitFor(() => expect(generate.disabled).toBe(false))
  fireEvent.click(generate)
  return generate
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  delete window.Clerk
})

describe('provider rate-limit errors', () => {
  it('shows the provider account guidance from a confirmed rejection', async () => {
    const submit = mockProviderFailure('PROVIDER_RATE_LIMITED', providerMessage)
    await submitGeneration()
    expect(await screen.findByText(providerMessage)).toBeTruthy()
    expect(submit).toHaveBeenCalledTimes(1)
  })

  it('shows uncertain billing from an OpenAI limit', async () => {
    const message = providerMessage + ' You may have been charged. Confirm before trying again.'
    const submit = mockProviderFailure('PROVIDER_OUTCOME_UNKNOWN', message)
    await submitGeneration()
    expect(await screen.findByText(message)).toBeTruthy()
    expect(submit).toHaveBeenCalledTimes(1)
  })
})

// The server answers CONFIRMATION_REQUIRED when a request may repeat an
// Uncertain Outcome's charge (ADR 0005); the decision is recorded server-side.
function mockConfirmationGate(result: Response) {
  const calls: string[] = []
  let generateCalls = 0
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    calls.push(`${init?.method ?? 'GET'} ${url.replace(/^.*\/api/, '')}`)
    if (url.endsWith('/keys')) return Response.json([{ provider: 'openai', is_active: true }])
    if (url.endsWith('/approve')) return Response.json({ id: 'c1', state: 'approved' })
    if (url.endsWith('/decline')) return Response.json({ id: 'c1', state: 'declined' })
    if (!url.endsWith('/generate')) throw new Error('Unexpected request ' + url)
    generateCalls += 1
    if (generateCalls === 1) {
      return Response.json(
        { error: { code: 'CONFIRMATION_REQUIRED', message: 'Approve first', request_id: 't', confirmation_id: 'c1' } },
        { status: 409 },
      )
    }
    return result
  }))
  window.Clerk = { loaded: true, session: { getToken: async () => 'test-session' }, signOut: vi.fn() }
  return calls
}

describe('Charge Confirmation', () => {
  it('records approval on the server, then resends with the same key', async () => {
    const calls = mockConfirmationGate(Response.json({ error: { code: 'GENERATION_FAILED', message: 'Resent', request_id: 't' } }, { status: 502 }))
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    await submitGeneration()
    expect(await screen.findByText('Resent')).toBeTruthy()
    expect(confirm).toHaveBeenCalledWith(CONFIRM_MESSAGE)
    expect(calls.filter(c => !c.endsWith('/keys'))).toEqual([
      'POST /brands/brand/generate',
      'POST /me/charge-confirmations/c1/approve',
      'POST /brands/brand/generate',
    ])
    const keys = vi.mocked(fetch).mock.calls
      .filter(([url]) => String(url).endsWith('/generate'))
      .map(([, init]) => new Headers(init?.headers).get('Idempotency-Key'))
    expect(keys[0]).toBe(keys[1])
  })

  it('records a decline and does not resend', async () => {
    const calls = mockConfirmationGate(Response.json({}))
    vi.spyOn(window, 'confirm').mockReturnValue(false)
    await submitGeneration()
    expect(await screen.findByText('Not started. Nothing was charged.')).toBeTruthy()
    expect(calls.filter(c => !c.endsWith('/keys'))).toEqual([
      'POST /brands/brand/generate',
      'POST /me/charge-confirmations/c1/decline',
    ])
  })
})
