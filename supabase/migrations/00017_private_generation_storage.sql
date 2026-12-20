-- ========================================
-- Private Generation storage (ADR 0003)
-- ========================================
-- Generated originals and their previews live in a private bucket and are
-- served only through signed URLs issued by the backend (service role).
-- Logos stay in the public brand-assets bucket.

INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES (
  'brand-generations',
  'brand-generations',
  false,
  20971520, -- 20MB in bytes
  ARRAY['image/png', 'image/jpeg']
) ON CONFLICT (id) DO UPDATE
  SET public = false,
      allowed_mime_types = EXCLUDED.allowed_mime_types;

-- No storage.objects policies for brand-generations on purpose: only the
-- service role (which bypasses RLS) reads or writes it.

-- Preview object, a JPEG next to the original.
ALTER TABLE generations
  ADD COLUMN IF NOT EXISTS preview_path text;

ALTER TABLE generations
  DROP CONSTRAINT IF EXISTS generations_preview_path_format;

ALTER TABLE generations
  ADD CONSTRAINT generations_preview_path_format CHECK (
    preview_path IS NULL
    OR preview_path ~ '^brands/[0-9a-f-]+/generations/[0-9a-f-]+\.preview\.jpg$'
  );

-- A preview only ever accompanies a stored original.
ALTER TABLE generations
  DROP CONSTRAINT IF EXISTS generations_preview_requires_image;

ALTER TABLE generations
  ADD CONSTRAINT generations_preview_requires_image CHECK (
    preview_path IS NULL OR image_path IS NOT NULL
  );
