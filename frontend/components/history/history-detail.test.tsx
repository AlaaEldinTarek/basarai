import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { HistoryDetail } from './history-detail'
import type { GenerationDetail } from '@/types'

const detail: GenerationDetail = {
  id: 'g2', prompt: 'A cosy coffee shop at dusk', provider: 'openai', model: 'gpt-image-2.6-flare',
  platform_preset: 'instagram_post', width: 1080, height: 1080, logo_mode: 'none', status: 'succeeded',
  provider_request_id: null, image_url: null, download_filename: null, error_code: null, error_message: null,
  created_at: '2026-12-01T10:00:00Z', completed_at: '2026-12-01T10:00:20Z',
  based_on_generation_id: 'g1', based_on_kind: 'reuse', variation_and_edit_available: true,
}

function renderDetail(overrides: Partial<GenerationDetail> = {}) {
  render(
    <HistoryDetail
      detail={{ ...detail, ...overrides }}
      brandId="brand"
      onDelete={vi.fn()}
      onDeleted={vi.fn()}
    />,
  )
}

afterEach(cleanup)

describe('HistoryDetail lineage', () => {
  it('offers Reuse, which opens the generator with this Generation', () => {
    renderDetail()
    expect(screen.getByRole('link', { name: 'Reuse' }).getAttribute('href')).toBe('/brand?reuse=g2')
  })

  it('offers Variation and Edit when its image can be sent', () => {
    renderDetail()
    expect(screen.getByRole('link', { name: 'Variation' }).getAttribute('href')).toBe('/brand?variation=g2')
    expect(screen.getByRole('link', { name: 'Edit' }).getAttribute('href')).toBe('/brand?edit=g2')
  })

  it('offers only Reuse for a reuse-only Generation', () => {
    renderDetail({ variation_and_edit_available: false })
    expect(screen.getByRole('link', { name: 'Reuse' })).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'Variation' })).toBeNull()
    expect(screen.queryByRole('link', { name: 'Edit' })).toBeNull()
  })

  it('links to the Based-On Generation', () => {
    renderDetail()
    expect(screen.getByRole('link', { name: 'an earlier generation' }).getAttribute('href')).toBe(
      '/brand/history/g1',
    )
    expect(screen.getByText(/\(Reuse\)/)).toBeTruthy()
  })

  it('keeps the kind after the Based-On Generation is deleted', () => {
    renderDetail({ based_on_generation_id: null })
    expect(screen.getByText(/Based on a generation that was deleted/)).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'an earlier generation' })).toBeNull()
  })

  it('shows nothing for a Generation that is not based on another', () => {
    renderDetail({ based_on_generation_id: null, based_on_kind: null })
    expect(screen.queryByText(/Based on/)).toBeNull()
  })
})
