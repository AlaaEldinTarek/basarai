'use client'

import { useEffect, useState } from 'react'
import Link from 'next/link'
import { Download, Loader2, Sparkles } from 'lucide-react'
import { useActiveKeys } from '@/hooks/use-active-keys'
import { useGenerate } from '@/hooks/use-generate'
import { LogoModeSelector } from '@/components/generation/logo-mode-selector'
import { PresetSelector } from '@/components/generation/preset-selector'
import { PromptInput } from '@/components/generation/prompt-input'
import { ProviderSelector } from '@/components/generation/provider-selector'
import { CanvasStage } from '@/components/generation/canvas-stage'
import { ErrorMessage } from '@/components/generation/error-message'
import { BasedOnLink } from '@/components/generation/based-on-link'
import { Button } from '@/components/ui/button'
import { Notice } from '@/components/ui/notice'
import { apiRequest } from '@/lib/api'
import { MAX_VARIATION_NOTE } from '@/lib/based-on'
import { downloadImageFile } from '@/lib/download'
import { PLATFORM_PRESETS } from '@/lib/presets'
import { BuildOnActions } from '@/components/generation/build-on-actions'
import type { BasedOnKind, GenerationDetail, LogoMode, PlatformPreset, Provider } from '@/types'

/** A new Generation built on an earlier one of the same Brand (ADR 0006). */
export interface BasedOn {
  kind: BasedOnKind
  generationId: string
}

interface GeneratorFormProps {
  brandId: string
  brandName: string
  brandHasLogo: boolean
  /** Start from an earlier Generation: its inputs become editable defaults. */
  basedOn?: BasedOn
}

type SourceState =
  | { status: 'none' }
  | { status: 'loading' }
  | { status: 'ready'; source: GenerationDetail }
  | { status: 'reuse-only'; source: GenerationDetail }
  | { status: 'unavailable' }

const VERB: Record<BasedOnKind, string> = { reuse: 'reuse', variation: 'vary', edit: 'edit' }

const NOTICE: Record<BasedOnKind, [string, string]> = {
  reuse: ['Reusing', 'Change anything before you generate.'],
  variation: ['Making a variation of', 'Its image is sent with a fixed instruction; add a note if you like.'],
  edit: ['Editing', 'Its image is sent with your instruction.'],
}

export function GeneratorForm({ brandId, brandName, brandHasLogo, basedOn }: GeneratorFormProps) {
  const [prompt, setPrompt] = useState('')
  const [provider, setProvider] = useState<Provider>('openai')
  const [preset, setPreset] = useState<PlatformPreset>('instagram_post')
  const [logoMode, setLogoMode] = useState<LogoMode>('none')
  const [providerInitialized, setProviderInitialized] = useState(false)
  const [downloading, setDownloading] = useState(false)
  const [downloadError, setDownloadError] = useState<string | null>(null)

  const [based, setBased] = useState<SourceState>(basedOn ? { status: 'loading' } : { status: 'none' })
  const kind = based.status === 'ready' ? basedOn?.kind : undefined
  const sourceId = basedOn?.generationId
  const sourceKind = basedOn?.kind

  const { activeKeys, loading: keysLoading } = useActiveKeys(brandId)
  const { state, generate, reset } = useGenerate(brandId)

  // The earlier inputs become editable defaults; today's Brand Kit applies
  // when the new Generation runs. Only a Reuse copies the prompt: a Variation
  // or Edit sends the earlier image with its own instruction (ADR 0006).
  useEffect(() => {
    if (!sourceId || !sourceKind) return
    let cancelled = false
    apiRequest<GenerationDetail>(`/brands/${brandId}/generations/${sourceId}`)
      .then((source) => {
        if (cancelled) return
        if (sourceKind !== 'reuse' && !source.variation_and_edit_available) {
          setBased({ status: 'reuse-only', source })
          return
        }
        if (sourceKind === 'reuse') setPrompt(source.prompt)
        setProvider(source.provider)
        setPreset(source.platform_preset)
        setLogoMode(source.logo_mode)
        setProviderInitialized(true)
        setBased({ status: 'ready', source })
      })
      .catch(() => {
        if (!cancelled) setBased({ status: 'unavailable' })
      })
    return () => {
      cancelled = true
    }
  }, [brandId, sourceId, sourceKind])

  useEffect(() => {
    setProviderInitialized(false)
  }, [brandId])

  useEffect(() => {
    if (keysLoading || providerInitialized) return
    if (activeKeys.openaiActive && !activeKeys.geminiActive) {
      setProvider('openai')
    } else if (!activeKeys.openaiActive && activeKeys.geminiActive) {
      setProvider('gemini')
    } else if (activeKeys.openaiActive && activeKeys.geminiActive) {
      setProvider('gemini')
    } else {
      setProvider('openai')
    }
    setProviderInitialized(true)
  }, [keysLoading, activeKeys, providerInitialized])

  const trimmedLen = prompt.trim().length
  const submitting = state.status === 'submitting'
  const hasActiveKey =
    (provider === 'openai' && activeKeys.openaiActive) ||
    (provider === 'gemini' && activeKeys.geminiActive)
  // A Variation's note is optional and shares the limit with its fixed
  // instruction; every other prompt is required.
  const promptMax = kind === 'variation' ? MAX_VARIATION_NOTE : 4000
  const promptMissing = kind === 'variation' ? trimmedLen > 0 && trimmedLen < 3 : trimmedLen < 3
  const generateDisabled =
    submitting ||
    based.status === 'loading' ||
    based.status === 'reuse-only' ||
    promptMissing ||
    trimmedLen > promptMax ||
    !hasActiveKey

  const presetInfo = PLATFORM_PRESETS[preset]
  const canvasStatus =
    state.status === 'submitting' ? 'generating' : state.status === 'success' ? 'done' : 'empty'

  function handlePresetChange(next: PlatformPreset) {
    if (state.status === 'success') reset()
    setPreset(next)
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    if (generateDisabled) return
    setDownloadError(null)
    await generate({
      ...(trimmedLen > 0 ? { prompt: prompt.trim() } : {}),
      provider,
      platform_preset: preset,
      logo_mode: logoMode,
      ...(based.status === 'ready' && kind
        ? { based_on_generation_id: based.source.id, kind }
        : {}),
    })
  }

  async function handleDownload() {
    if (state.status !== 'success') return
    const { result } = state
    if (!result.image_url || !result.download_filename) return
    setDownloading(true)
    setDownloadError(null)
    try {
      await downloadImageFile(result.image_url, result.download_filename)
    } catch (err) {
      setDownloadError(err instanceof Error ? err.message : 'Download failed. Please try again.')
    } finally {
      setDownloading(false)
    }
  }

  const result = state.status === 'success' ? state.result : null
  const canDownload = Boolean(result?.image_url && result?.download_filename)

  return (
    <div className="grid gap-[22px] xl:grid-cols-[minmax(360px,430px)_1fr] xl:items-start">
      <form
        onSubmit={handleSubmit}
        className="flex flex-col gap-[13px] xl:max-h-[calc(100dvh-3rem)]"
      >
        <div className="shrink-0">
          <h1 className="text-[30px] font-semibold leading-[1.16] tracking-tight">Generate</h1>
          <p className="mt-1 text-[14px] text-muted-foreground">
            Describe the image. Basar paints it in <bdi>{brandName}</bdi>&apos;s voice.
          </p>
        </div>
        {based.status === 'ready' && kind && (
          <Notice className="shrink-0">
            <span>
              {NOTICE[kind][0]}{' '}
              <Link href={`/${brandId}/history/${based.source.id}`}>a generation from{' '}
                {new Date(based.source.created_at).toLocaleDateString()}
              </Link>
              . {NOTICE[kind][1]}
            </span>{' '}
            <button
              type="button"
              className="underline"
              onClick={() => {
                if (kind !== 'reuse') setPrompt('')
                setBased({ status: 'none' })
              }}
              disabled={submitting}
            >
              Start fresh
            </button>
          </Notice>
        )}
        {based.status === 'reuse-only' && (
          <Notice variant="danger" className="shrink-0">
            <span>
              That generation&apos;s image can&apos;t be sent again, so it can only be reused.
            </span>{' '}
            <Link href={`/${brandId}?reuse=${based.source.id}`}>Reuse it</Link>
          </Notice>
        )}
        {based.status === 'unavailable' && sourceKind && (
          <Notice variant="danger" className="shrink-0">
            That generation is no longer available to {VERB[sourceKind]}.
          </Notice>
        )}
        <div className="shrink-0">
          <PromptInput
            value={prompt}
            onChange={setPrompt}
            disabled={submitting}
            max={promptMax}
            {...(kind === 'edit'
              ? { label: 'Instruction', placeholder: 'Describe the change…' }
              : kind === 'variation'
                ? { label: 'Note (optional)', placeholder: 'Anything to steer the variation…' }
                : {})}
          />
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto pr-1">
          <PresetSelector value={preset} onChange={handlePresetChange} disabled={submitting} />
        </div>
        <div className="shrink-0 space-y-3 border-t border-border-subtle pt-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <ProviderSelector
              value={provider}
              onChange={setProvider}
              activeKeys={activeKeys}
              brandId={brandId}
              disabled={submitting}
            />
            <LogoModeSelector
              value={logoMode}
              onChange={setLogoMode}
              brandHasLogo={brandHasLogo}
              brandId={brandId}
              disabled={submitting}
            />
          </div>
          <Button type="submit" size="lg" className="w-full" disabled={generateDisabled}>
            {submitting ? (
              <>
                <Loader2 className="h-4 w-4 animate-spin" />
                Painting…
              </>
            ) : (
              <>
                <Sparkles className="h-4 w-4" />
                Generate
              </>
            )}
          </Button>
          {state.status === 'error' && (
            <ErrorMessage code={state.code} message={state.message} brandId={brandId} />
          )}
        </div>
      </form>

      <div className="flex min-w-0 flex-col gap-3">
        <CanvasStage
          status={canvasStatus}
          preset={presetInfo}
          brandName={brandName}
          imageUrl={result?.image_url}
          imageAlt={result?.prompt}
        />
        <div className="flex items-center justify-between gap-3">
          <p className="font-mono text-[12px] text-muted-foreground">
            {presetInfo.width} × {presetInfo.height} · {presetInfo.label} · {result?.provider ?? provider}
          </p>
          <Button
            type="button"
            variant={canDownload ? 'default' : 'secondary'}
            onClick={handleDownload}
            disabled={!canDownload || downloading}
          >
            <Download className="h-4 w-4" />
            {downloading ? 'Downloading…' : 'Download'}
          </Button>
        </div>
        {downloadError && <p className="text-[12px] text-destructive">{downloadError}</p>}
        {result?.based_on_kind && <BasedOnLink brandId={brandId} generation={result} />}
        {result && (
          <div className="flex flex-wrap gap-2">
            <BuildOnActions brandId={brandId} generation={result} />
          </div>
        )}
      </div>
    </div>
  )
}
