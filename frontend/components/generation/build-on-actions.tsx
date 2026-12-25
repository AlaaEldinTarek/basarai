import Link from 'next/link'
import { Button } from '@/components/ui/button'

/** Reuse, and Variation and Edit when its image can be sent (ADR 0006). */
export function BuildOnActions({
  brandId,
  generation,
}: {
  brandId: string
  generation: { id: string; variation_and_edit_available: boolean }
}) {
  const link = (kind: string) => `/${brandId}?${kind}=${generation.id}`
  return (
    <>
      <Button asChild variant="outline">
        <Link href={link('reuse')}>Reuse</Link>
      </Button>
      {generation.variation_and_edit_available && (
        <>
          <Button asChild variant="outline">
            <Link href={link('variation')}>Variation</Link>
          </Button>
          <Button asChild variant="outline">
            <Link href={link('edit')}>Edit</Link>
          </Button>
        </>
      )}
    </>
  )
}
