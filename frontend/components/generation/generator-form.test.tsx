import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { GeneratorForm } from './generator-form'
import { CONFIRM_MESSAGE } from '@/hooks/use-generate'
import { MAX_VARIATION_NOTE } from '@/lib/based-on'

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

// Reuse (ADR 0006): the earlier inputs become editable defaults and the new
// Generation records its Based-On Generation.
describe('Reuse', () => {
  const source = {
    id: 'g1', prompt: 'A cosy coffee shop at dawn', provider: 'openai', model: 'gpt-image-2.6-flare',
    platform_preset: 'instagram_story', width: 1080, height: 1920, logo_mode: 'none', status: 'succeeded',
    provider_request_id: null, image_url: null, preview_url: null, download_filename: null, error_code: null,
    error_message: null, created_at: '2026-12-01T10:00:00Z', completed_at: '2026-12-01T10:00:20Z',
    based_on_generation_id: null, based_on_kind: null,
  }

  function mockReuse(sourceResponse: Response) {
    const bodies: Record<string, unknown>[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url.endsWith('/keys')) return Response.json([{ provider: 'openai', is_active: true }])
      if (url.endsWith('/generations/g1')) return sourceResponse
      if (!url.endsWith('/generate')) throw new Error('Unexpected request ' + url)
      const body = JSON.parse(String(init?.body))
      bodies.push(body)
      return Response.json({ ...source, id: 'g2', prompt: body.prompt, based_on_generation_id: 'g1', based_on_kind: 'reuse' })
    }))
    window.Clerk = { loaded: true, session: { getToken: async () => 'test-session' }, signOut: vi.fn() }
    return bodies
  }

  it('pre-fills the form and sends the Based-On Generation with the edited inputs', async () => {
    const bodies = mockReuse(Response.json(source))
    render(<GeneratorForm brandId="brand" brandName="Test Brand" brandHasLogo={false} basedOn={{ kind: 'reuse', generationId: 'g1' }} />)

    const prompt = screen.getByPlaceholderText<HTMLTextAreaElement>('Describe the image…')
    await waitFor(() => expect(prompt.value).toBe('A cosy coffee shop at dawn'))
    expect(screen.getByText(/Reusing/)).toBeTruthy()
    fireEvent.change(prompt, { target: { value: 'A cosy coffee shop at dusk' } })
    const generate = screen.getByRole<HTMLButtonElement>('button', { name: 'Generate' })
    await waitFor(() => expect(generate.disabled).toBe(false))
    fireEvent.click(generate)

    await waitFor(() => expect(bodies).toHaveLength(1))
    expect(bodies[0]).toMatchObject({
      prompt: 'A cosy coffee shop at dusk',
      platform_preset: 'instagram_story',
      based_on_generation_id: 'g1',
      kind: 'reuse',
    })
    expect((await screen.findByRole('link', { name: 'an earlier generation' })).getAttribute('href')).toBe(
      '/brand/history/g1',
    )
  })

  it('sends no Based-On Generation after Start fresh', async () => {
    const bodies = mockReuse(Response.json(source))
    render(<GeneratorForm brandId="brand" brandName="Test Brand" brandHasLogo={false} basedOn={{ kind: 'reuse', generationId: 'g1' }} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Start fresh' }))
    const generate = screen.getByRole<HTMLButtonElement>('button', { name: 'Generate' })
    await waitFor(() => expect(generate.disabled).toBe(false))
    fireEvent.click(generate)

    await waitFor(() => expect(bodies).toHaveLength(1))
    expect(bodies[0]).not.toHaveProperty('based_on_generation_id')
  })

  it('says when the generation to reuse is gone', async () => {
    mockReuse(Response.json(
      { error: { code: 'GENERATION_NOT_FOUND', message: 'Generation not found', request_id: 't' } },
      { status: 404 },
    ))
    render(<GeneratorForm brandId="brand" brandName="Test Brand" brandHasLogo={false} basedOn={{ kind: 'reuse', generationId: 'g1' }} />)
    expect(await screen.findByText('That generation is no longer available to reuse.')).toBeTruthy()
  })
})

// Variation and Edit (ADR 0006): the earlier image is sent with an
// instruction, so its prompt is not copied; its other inputs are.
describe('Variation and Edit', () => {
  const source = {
    id: 'g1', prompt: 'A cosy coffee shop at dawn', provider: 'openai', model: 'gpt-image-2.6-flare',
    platform_preset: 'instagram_story', width: 1080, height: 1920, logo_mode: 'none', status: 'succeeded',
    provider_request_id: null, image_url: null, preview_url: null, download_filename: null, error_code: null,
    error_message: null, created_at: '2026-12-01T10:00:00Z', completed_at: '2026-12-01T10:00:20Z',
    based_on_generation_id: null, based_on_kind: null, variation_and_edit_available: true,
  }

  function mockSource(overrides: Record<string, unknown> = {}) {
    const bodies: Record<string, unknown>[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url.endsWith('/keys')) return Response.json([{ provider: 'openai', is_active: true }])
      if (url.endsWith('/generations/g1')) return Response.json({ ...source, ...overrides })
      if (!url.endsWith('/generate')) throw new Error('Unexpected request ' + url)
      const body = JSON.parse(String(init?.body))
      bodies.push(body)
      return Response.json({
        ...source, id: 'g2', prompt: body.prompt ?? 'Fixed instruction', based_on_generation_id: 'g1',
        based_on_kind: body.kind,
      })
    }))
    window.Clerk = { loaded: true, session: { getToken: async () => 'test-session' }, signOut: vi.fn() }
    return bodies
  }

  function renderKind(kind: 'variation' | 'edit') {
    render(<GeneratorForm brandId="brand" brandName="Test Brand" brandHasLogo={false} basedOn={{ kind, generationId: 'g1' }} />)
  }

  it('sends a Variation without a note, keeping the earlier inputs', async () => {
    const bodies = mockSource()
    renderKind('variation')

    const note = await screen.findByLabelText<HTMLTextAreaElement>('Note (optional)')
    expect(note.value).toBe('')
    expect(screen.getByText(/Making a variation of/)).toBeTruthy()
    const generate = screen.getByRole<HTMLButtonElement>('button', { name: 'Generate' })
    await waitFor(() => expect(generate.disabled).toBe(false))
    fireEvent.click(generate)

    await waitFor(() => expect(bodies).toHaveLength(1))
    expect(bodies[0]).toEqual({
      provider: 'openai', platform_preset: 'instagram_story', logo_mode: 'none',
      based_on_generation_id: 'g1', kind: 'variation',
    })
    expect((await screen.findByRole('link', { name: 'an earlier generation' })).getAttribute('href')).toBe(
      '/brand/history/g1',
    )
  })

  it('stops a Variation note at the limit the server accepts', async () => {
    mockSource()
    renderKind('variation')

    const note = await screen.findByLabelText<HTMLTextAreaElement>('Note (optional)')
    const generate = screen.getByRole<HTMLButtonElement>('button', { name: 'Generate' })
    fireEvent.change(note, { target: { value: 'n'.repeat(MAX_VARIATION_NOTE) } })
    await waitFor(() => expect(generate.disabled).toBe(false))
    expect(screen.getByText(`${MAX_VARIATION_NOTE} / ${MAX_VARIATION_NOTE}`)).toBeTruthy()
    fireEvent.change(note, { target: { value: 'n'.repeat(MAX_VARIATION_NOTE + 1) } })
    await waitFor(() => expect(generate.disabled).toBe(true))
  })

  it('needs an instruction for an Edit and sends it', async () => {
    const bodies = mockSource()
    renderKind('edit')

    const instruction = await screen.findByLabelText<HTMLTextAreaElement>('Instruction')
    const generate = screen.getByRole<HTMLButtonElement>('button', { name: 'Generate' })
    await waitFor(() => expect(screen.getByText(/Editing/)).toBeTruthy())
    expect(generate.disabled).toBe(true)
    fireEvent.change(instruction, { target: { value: 'Make it autumn' } })
    await waitFor(() => expect(generate.disabled).toBe(false))
    fireEvent.click(generate)

    await waitFor(() => expect(bodies).toHaveLength(1))
    expect(bodies[0]).toMatchObject({ prompt: 'Make it autumn', based_on_generation_id: 'g1', kind: 'edit' })
  })

  it('offers only Reuse when the earlier image cannot be sent', async () => {
    const bodies = mockSource({ variation_and_edit_available: false })
    renderKind('edit')

    expect(await screen.findByText(/it can only be reused/)).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Reuse it' }).getAttribute('href')).toBe('/brand?reuse=g1')
    expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Generate' }).disabled).toBe(true)
    expect(bodies).toHaveLength(0)
  })
})
