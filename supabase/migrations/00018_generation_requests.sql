-- ========================================
-- Generation Requests and Generation Source (ADR 0004)
-- ========================================

-- Platform Presets the app offers but 00001 never declared. Idempotent, so
-- harmless where the remote enum was already altered by hand.
ALTER TYPE platform_preset_t ADD VALUE IF NOT EXISTS 'instagram_reel_cover';
ALTER TYPE platform_preset_t ADD VALUE IF NOT EXISTS 'facebook_cover';
ALTER TYPE platform_preset_t ADD VALUE IF NOT EXISTS 'tiktok_video_cover';

-- ----------------------------------------
-- Generation Source on every Generation. Set by the server; the default
-- backfills existing rows to 'unknown'.
-- ----------------------------------------
ALTER TABLE generations
  ADD COLUMN source TEXT NOT NULL DEFAULT 'unknown',
  ADD COLUMN client_name TEXT,
  ADD COLUMN client_version TEXT,
  ADD CONSTRAINT chk_generations_source
    CHECK (source IN ('web', 'mcp', 'api', 'unknown')),
  ADD CONSTRAINT chk_generations_client_name_length
    CHECK (client_name IS NULL OR LENGTH(client_name) <= 200),
  ADD CONSTRAINT chk_generations_client_version_length
    CHECK (client_version IS NULL OR LENGTH(client_version) <= 100);

COMMENT ON COLUMN generations.source IS 'Generation Source: web, mcp, api or unknown (pre-existing rows)';
COMMENT ON COLUMN generations.client_name IS 'Agent Client name from the MCP handshake; NULL for web';
COMMENT ON COLUMN generations.client_version IS 'Agent Client version from the MCP handshake; NULL for web';

-- ----------------------------------------
-- Generation Requests: one per intentional Generation, keyed by
-- (user, idempotency key). Deliberately no foreign key to generations or
-- brands, so the record outlives both and a replay can never recreate work.
-- Only a fingerprint of the inputs is kept, never the prompt.
-- ----------------------------------------
CREATE TABLE generation_requests (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES profiles(user_id) ON DELETE CASCADE,
  idempotency_key TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  brand_id UUID NOT NULL,
  generation_id UUID NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  finished_at TIMESTAMPTZ,
  CONSTRAINT uq_generation_requests_user_key UNIQUE (user_id, idempotency_key),
  CONSTRAINT chk_generation_requests_key_length
    CHECK (LENGTH(idempotency_key) BETWEEN 1 AND 255),
  CONSTRAINT chk_generation_requests_fingerprint
    CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
  CONSTRAINT chk_generation_requests_state
    CHECK (state IN ('pending', 'succeeded', 'failed')),
  CONSTRAINT chk_generation_requests_finished
    CHECK ((state = 'pending') = (finished_at IS NULL))
);

CREATE INDEX idx_generation_requests_finished_at
  ON generation_requests (finished_at)
  WHERE finished_at IS NOT NULL;

CREATE TRIGGER set_generation_requests_updated_at
  BEFORE UPDATE ON generation_requests
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

ALTER TABLE generation_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE generation_requests FORCE ROW LEVEL SECURITY;
GRANT ALL ON generation_requests TO service_role;

COMMENT ON TABLE generation_requests IS
  'Generation Requests (ADR 0004): idempotency records that outlive their Generation and Brand. Final rows are purged 30 days after finished_at; pending rows never.';

-- ----------------------------------------
-- reserve_generation_request: atomically reserve (user, key) and create the
-- pending Generation, or report the existing request.
--   outcome 'reserved' - new request and Generation created
--   outcome 'replay'   - same key and same inputs; nothing created
--   outcome 'conflict' - same key, different inputs; nothing created
-- A final request past the 30-day window no longer holds its key.
-- ----------------------------------------
CREATE FUNCTION public.reserve_generation_request(
  p_user_id UUID,
  p_idempotency_key TEXT,
  p_fingerprint TEXT,
  p_brand_id UUID,
  p_prompt TEXT,
  p_provider TEXT,
  p_model TEXT,
  p_platform_preset TEXT,
  p_width INT,
  p_height INT,
  p_logo_mode TEXT,
  p_source TEXT,
  p_client_name TEXT DEFAULT NULL,
  p_client_version TEXT DEFAULT NULL
)
RETURNS TABLE (outcome TEXT, request_id UUID, generation_id UUID, state TEXT)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  v_generation_id UUID := gen_random_uuid();
  v_request generation_requests%ROWTYPE;
BEGIN
  DELETE FROM generation_requests r
  WHERE r.user_id = p_user_id
    AND r.idempotency_key = p_idempotency_key
    AND r.finished_at < NOW() - INTERVAL '30 days';

  INSERT INTO generation_requests (user_id, idempotency_key, fingerprint, brand_id, generation_id)
  VALUES (p_user_id, p_idempotency_key, p_fingerprint, p_brand_id, v_generation_id)
  ON CONFLICT ON CONSTRAINT uq_generation_requests_user_key DO NOTHING
  RETURNING * INTO v_request;

  IF FOUND THEN
    INSERT INTO generations (
      id, brand_id, prompt, provider, model, platform_preset, width, height,
      logo_mode, status, source, client_name, client_version
    ) VALUES (
      v_generation_id, p_brand_id, p_prompt, p_provider::provider_t, p_model,
      p_platform_preset::platform_preset_t, p_width, p_height,
      p_logo_mode::logo_mode_t, 'pending', p_source, p_client_name, p_client_version
    );
    RETURN QUERY SELECT 'reserved'::TEXT, v_request.id, v_request.generation_id, v_request.state;
    RETURN;
  END IF;

  SELECT * INTO v_request
  FROM generation_requests r
  WHERE r.user_id = p_user_id AND r.idempotency_key = p_idempotency_key;

  RETURN QUERY SELECT
    CASE WHEN v_request.fingerprint = p_fingerprint THEN 'replay' ELSE 'conflict' END,
    v_request.id, v_request.generation_id, v_request.state;
END;
$$;

-- ----------------------------------------
-- purge_generation_requests: delete final requests that finished more than
-- p_retention ago. Pending requests are never purged.
-- ----------------------------------------
CREATE FUNCTION public.purge_generation_requests(p_retention INTERVAL DEFAULT INTERVAL '30 days')
RETURNS INTEGER
LANGUAGE sql
SECURITY DEFINER
SET search_path = public
AS $$
  WITH purged AS (
    DELETE FROM generation_requests
    WHERE finished_at IS NOT NULL
      AND state <> 'pending'
      AND finished_at < NOW() - p_retention
    RETURNING 1
  )
  SELECT COUNT(*)::INTEGER FROM purged;
$$;

REVOKE ALL ON FUNCTION public.reserve_generation_request(UUID, TEXT, TEXT, UUID, TEXT, TEXT, TEXT, TEXT, INT, INT, TEXT, TEXT, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.reserve_generation_request(UUID, TEXT, TEXT, UUID, TEXT, TEXT, TEXT, TEXT, INT, INT, TEXT, TEXT, TEXT, TEXT) TO service_role;
REVOKE ALL ON FUNCTION public.purge_generation_requests(INTERVAL) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.purge_generation_requests(INTERVAL) TO service_role;
