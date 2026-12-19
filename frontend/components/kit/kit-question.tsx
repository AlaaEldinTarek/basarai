import type { ReactNode } from 'react'

export function KitQuestion({
  before,
  emphasis,
  after,
  helper,
}: {
  before?: string
  emphasis: ReactNode
  after?: string
  helper?: ReactNode
}) {
  return (
    <div className="space-y-2">
      <h2 className="max-w-[20ch] font-display text-[31px] leading-[1.12] text-foreground">
        {before}
        <em className="text-brand">{emphasis}</em>
        {after}
      </h2>
      {helper && (
        <p className="max-w-[56ch] text-[14px] text-muted-foreground">{helper}</p>
      )}
    </div>
  )
}
