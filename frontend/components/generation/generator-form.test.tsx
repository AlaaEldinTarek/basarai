import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { GeneratorForm } from './generator-form'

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

  it('shows uncertain billing and requires confirmation before another attempt', async () => {
    const message = providerMessage + ' You may have been charged. Confirm before trying again.'
    const submit = mockProviderFailure('PROVIDER_OUTCOME_UNKNOWN', message)
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const generate = await submitGeneration()
    expect(await screen.findByText(message)).toBeTruthy()
    fireEvent.click(generate)
    expect(confirm).toHaveBeenCalledWith('The previous generation may have been charged. Start a new paid generation?')
    expect(submit).toHaveBeenCalledTimes(1)
  })
})
