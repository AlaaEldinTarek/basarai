'use client'

import { Eyebrow } from '@/components/ui/eyebrow'
import { Textarea } from '@/components/ui/textarea'
import { cn } from '@/lib/utils'

interface PromptInputProps {
  value: string
  onChange: (value: string) => void
  disabled?: boolean
  label?: string
  placeholder?: string
  /** The longest text the server accepts. */
  max?: number
}

const MIN = 3

export function PromptInput({
  value,
  onChange,
  disabled,
  label = 'Prompt',
  placeholder = 'Describe the image…',
  max = 4000,
}: PromptInputProps) {
  const length = value.length
  const trimmed = value.trim().length
  const tooShort = trimmed > 0 && trimmed < MIN
  const tooLong = trimmed > max

  return (
    <div className="flex flex-col gap-2">
      <Eyebrow>{label}</Eyebrow>
      <div className="relative">
        <Textarea
          value={value}
          onChange={(e) => onChange(e.target.value)}
          disabled={disabled}
          aria-label={label}
          placeholder={placeholder}
          className="min-h-[128px] pb-7 text-[15px] leading-[1.5]"
          maxLength={max + 200}
        />
        <span
          className={cn(
            'pointer-events-none absolute bottom-2 right-3 font-mono text-[11px] tabular-nums text-muted-foreground',
            (tooShort || tooLong) && 'text-destructive',
          )}
        >
          {length} / {max}
        </span>
      </div>
      {tooShort && (
        <p className="text-[12px] text-muted-foreground">Minimum {MIN} characters.</p>
      )}
    </div>
  )
}
