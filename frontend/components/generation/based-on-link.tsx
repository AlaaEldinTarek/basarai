import Link from 'next/link'
/** "Based on …" for a Generation with a Based-On Generation (ADR 0006). */
export function BasedOnLink({
  brandId,
  generation,
}: {
  brandId: string
  generation: { based_on_generation_id: string | null; based_on_kind: string | null }
}) {
  if (!generation.based_on_kind) return null
  const kind = generation.based_on_kind.replace(/^./, (c) => c.toUpperCase())
  return (
    <p className="text-[13px] text-muted-foreground">
      {generation.based_on_generation_id ? (
        <>
          Based on{' '}
          <Link href={`/${brandId}/history/${generation.based_on_generation_id}`}>an earlier generation</Link>
        </>
      ) : (
        'Based on a generation that was deleted'
      )}{' '}
      ({kind})
    </p>
  )
}
