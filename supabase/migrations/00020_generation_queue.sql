-- ========================================
-- Durable Generation queue (ADR 0002, ADR 0004)
-- ========================================
-- Generations are queued as 'pending' rows. A worker claims one with
-- FOR UPDATE SKIP LOCKED under a fresh lease, commits a dispatch marker
-- before calling the provider, and completes or fails it under that same
-- lease. Recovery requeues expired work that never reached the provider and
-- turns expired work that may have reached it into an Uncertain Outcome.

ALTER TABLE generations
  ADD COLUMN lease_id UUID,
  ADD COLUMN locked_until TIMESTAMPTZ,
  ADD COLUMN claimed_by TEXT,
  ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0,
  ADD COLUMN dispatched_at TIMESTAMPTZ,
  ADD CONSTRAINT chk_generations_attempt_count CHECK (attempt_count >= 0),
  ADD CONSTRAINT chk_generations_claimed_by_length
    CHECK (claimed_by IS NULL OR LENGTH(claimed_by) <= 200);

COMMENT ON COLUMN generations.lease_id IS 'Current worker lease; dispatch and completion require it';
COMMENT ON COLUMN generations.locked_until IS 'Lease expiry, renewed by heartbeat';
COMMENT ON COLUMN generations.claimed_by IS 'Worker (container) holding the lease; per-worker capacity is counted on it';
COMMENT ON COLUMN generations.attempt_count IS 'Number of claims; expired work without a dispatch marker is retried up to 3 times';
COMMENT ON COLUMN generations.dispatched_at IS 'Dispatch marker, committed before the provider call';

CREATE INDEX idx_generations_queue_pending
  ON generations (created_at, id)
  WHERE status = 'pending';

CREATE INDEX idx_generations_queue_processing
  ON generations (claimed_by, locked_until)
  WHERE status = 'processing';

-- Work in flight from the pre-queue pipeline carries no lease and may already
-- have reached the provider. Treat it as dispatched and give the old process a
-- grace period to finish it; after that, recovery reports it as an Uncertain
-- Outcome instead of ever calling the provider again.
UPDATE generations
SET status = 'processing',
    dispatched_at = COALESCE(updated_at, created_at),
    locked_until = NOW() + INTERVAL '15 minutes'
WHERE status IN ('pending', 'processing');

-- ----------------------------------------
-- finish_generation_request: close the Generation Request of a Generation.
-- ----------------------------------------
CREATE FUNCTION public.finish_generation_request(p_generation_id UUID, p_state TEXT)
RETURNS VOID
LANGUAGE sql
SECURITY DEFINER
SET search_path = public
AS $$
  UPDATE generation_requests
  SET state = p_state, finished_at = NOW()
  WHERE generation_id = p_generation_id AND state = 'pending';
$$;

-- ----------------------------------------
-- claim_generation: claim the next job this worker may run, or nothing.
-- Capacity is counted per worker (container): at most p_concurrency live
-- leases, and agent jobs never take the last p_web_reserved_slots. Web jobs
-- are claimed first, except that an agent job waiting longer than
-- p_agent_max_wait_seconds goes first and, while it waits, web jobs keep to
-- the reserved slots, so neither workload can be starved.
-- ----------------------------------------
CREATE FUNCTION public.claim_generation(
  p_worker_id TEXT,
  p_lease_seconds INTEGER,
  p_concurrency INTEGER,
  p_web_reserved_slots INTEGER,
  p_agent_max_wait_seconds INTEGER
)
RETURNS SETOF generations
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  v_total INTEGER;
  v_web INTEGER;
  v_aged_cutoff TIMESTAMPTZ := NOW() - make_interval(secs => p_agent_max_wait_seconds);
  v_agent_waiting_long BOOLEAN;
  v_agent_ok BOOLEAN;
  v_web_ok BOOLEAN;
  v_id UUID;
BEGIN
  IF p_concurrency < 1 OR p_web_reserved_slots < 0 OR p_web_reserved_slots >= p_concurrency
     OR p_lease_seconds < 1 OR p_agent_max_wait_seconds < 0 THEN
    RAISE EXCEPTION 'invalid claim capacity: concurrency=%, reserved=%', p_concurrency, p_web_reserved_slots;
  END IF;

  -- Serialize claims of one worker so its slot count cannot be overrun.
  PERFORM pg_advisory_xact_lock(hashtextextended('claim_generation:' || p_worker_id, 0));

  SELECT COUNT(*), COUNT(*) FILTER (WHERE g.source = 'web')
  INTO v_total, v_web
  FROM generations g
  WHERE g.status = 'processing'
    AND g.claimed_by = p_worker_id
    AND g.locked_until > NOW();

  IF v_total >= p_concurrency THEN
    RETURN;
  END IF;

  v_agent_ok := v_total < p_concurrency - p_web_reserved_slots;
  SELECT EXISTS (
    SELECT 1 FROM generations g
    WHERE g.status = 'pending' AND g.source IN ('mcp', 'api') AND g.created_at < v_aged_cutoff
      AND EXISTS (SELECT 1 FROM generation_requests r WHERE r.generation_id = g.id AND r.state = 'pending')
  ) INTO v_agent_waiting_long;
  v_web_ok := NOT v_agent_waiting_long OR v_web < p_web_reserved_slots OR v_agent_ok;

  SELECT g.id INTO v_id
  FROM generations g
  WHERE g.status = 'pending'
    -- Legacy web processes can insert pending rows after the backfill and
    -- dispatch them inline. Only reservations made by the queue are eligible.
    AND EXISTS (SELECT 1 FROM generation_requests r WHERE r.generation_id = g.id AND r.state = 'pending')
    AND ((g.source = 'web' AND v_web_ok) OR (g.source <> 'web' AND v_agent_ok))
  ORDER BY
    CASE
      WHEN g.source <> 'web' AND g.created_at < v_aged_cutoff THEN 0
      WHEN g.source = 'web' THEN 1
      ELSE 2
    END,
    g.created_at,
    g.id
  LIMIT 1
  FOR UPDATE SKIP LOCKED;

  IF v_id IS NULL THEN
    RETURN;
  END IF;

  RETURN QUERY
  UPDATE generations g
  SET status = 'processing',
      lease_id = gen_random_uuid(),
      locked_until = NOW() + make_interval(secs => p_lease_seconds),
      claimed_by = p_worker_id,
      attempt_count = g.attempt_count + 1
  WHERE g.id = v_id
  RETURNING g.*;
END;
$$;

-- ----------------------------------------
-- heartbeat_generation: renew a lease the caller still holds.
-- ----------------------------------------
CREATE FUNCTION public.heartbeat_generation(p_generation_id UUID, p_lease_id UUID, p_lease_seconds INTEGER)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
  UPDATE generations
  SET locked_until = NOW() + make_interval(secs => p_lease_seconds)
  WHERE id = p_generation_id AND lease_id = p_lease_id AND status = 'processing';
  RETURN FOUND;
END;
$$;

-- ----------------------------------------
-- mark_generation_dispatched: commit the dispatch marker. Only the holder of
-- a live lease may dispatch, and only once.
-- ----------------------------------------
CREATE FUNCTION public.mark_generation_dispatched(p_generation_id UUID, p_lease_id UUID)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
  UPDATE generations
  SET dispatched_at = NOW()
  WHERE id = p_generation_id
    AND lease_id = p_lease_id
    AND status = 'processing'
    AND dispatched_at IS NULL
    AND locked_until > NOW();
  RETURN FOUND;
END;
$$;

-- ----------------------------------------
-- complete_generation / fail_generation: final state under the current
-- lease. A Generation that no longer exists (its Brand was deleted) is
-- discarded: the call returns false and its request is closed as failed.
-- ----------------------------------------
CREATE FUNCTION public.complete_generation(
  p_generation_id UUID,
  p_lease_id UUID,
  p_image_path TEXT,
  p_preview_path TEXT,
  p_provider_request_id TEXT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
  UPDATE generations
  SET status = 'succeeded',
      image_path = p_image_path,
      preview_path = p_preview_path,
      provider_request_id = p_provider_request_id,
      completed_at = NOW(),
      lease_id = NULL,
      locked_until = NULL
  WHERE id = p_generation_id AND lease_id = p_lease_id AND status = 'processing';
  IF FOUND THEN
    PERFORM finish_generation_request(p_generation_id, 'succeeded');
    RETURN TRUE;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM generations WHERE id = p_generation_id) THEN
    PERFORM finish_generation_request(p_generation_id, 'failed');
  END IF;
  RETURN FALSE;
END;
$$;

CREATE FUNCTION public.fail_generation(
  p_generation_id UUID,
  p_lease_id UUID,
  p_error_code TEXT,
  p_error_message TEXT,
  p_provider_request_id TEXT DEFAULT NULL
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
  UPDATE generations
  SET status = 'failed',
      error_code = p_error_code,
      provider_request_id = p_provider_request_id,
      error_message = LEFT(COALESCE(p_error_message, ''), 1000),
      completed_at = NOW(),
      lease_id = NULL,
      locked_until = NULL
  WHERE id = p_generation_id AND lease_id = p_lease_id AND status = 'processing';
  IF FOUND THEN
    PERFORM finish_generation_request(p_generation_id, 'failed');
    RETURN TRUE;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM generations WHERE id = p_generation_id) THEN
    PERFORM finish_generation_request(p_generation_id, 'failed');
  END IF;
  RETURN FALSE;
END;
$$;

-- ----------------------------------------
-- recover_expired_generations: handle every expired lease.
--   no dispatch marker, < 3 attempts -> back to pending ('requeued')
--   no dispatch marker, 3 attempts   -> failed WORKER_INTERRUPTED ('failed')
--   dispatch marker                  -> failed PROVIDER_OUTCOME_UNKNOWN ('uncertain'),
--                                       never retried automatically
-- ----------------------------------------
CREATE FUNCTION public.recover_expired_generations(p_max_attempts INTEGER DEFAULT 3)
RETURNS TABLE (generation_id UUID, outcome TEXT)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  v_job RECORD;
BEGIN
  FOR v_job IN
    SELECT g.id, g.dispatched_at, g.attempt_count
    FROM generations g
    WHERE g.status = 'processing' AND g.locked_until < NOW()
    ORDER BY g.locked_until
    FOR UPDATE SKIP LOCKED
  LOOP
    IF v_job.dispatched_at IS NOT NULL THEN
      UPDATE generations g
      SET status = 'failed',
          error_code = 'PROVIDER_OUTCOME_UNKNOWN',
          error_message = 'The provider may have generated and charged for this image, but the result never arrived. Check your provider account before trying again.',
          completed_at = NOW(), lease_id = NULL, locked_until = NULL
      WHERE g.id = v_job.id;
      PERFORM finish_generation_request(v_job.id, 'failed');
      generation_id := v_job.id; outcome := 'uncertain';
    ELSIF v_job.attempt_count >= p_max_attempts THEN
      UPDATE generations g
      SET status = 'failed',
          error_code = 'WORKER_INTERRUPTED',
          error_message = 'The generation was interrupted before it reached the provider. Please try again.',
          completed_at = NOW(), lease_id = NULL, locked_until = NULL
      WHERE g.id = v_job.id;
      PERFORM finish_generation_request(v_job.id, 'failed');
      generation_id := v_job.id; outcome := 'failed';
    ELSE
      UPDATE generations g
      SET status = 'pending', lease_id = NULL, locked_until = NULL, claimed_by = NULL
      WHERE g.id = v_job.id;
      generation_id := v_job.id; outcome := 'requeued';
    END IF;
    RETURN NEXT;
  END LOOP;
END;
$$;

-- ----------------------------------------
-- cancel_brand_generations: cancel a Brand's work that has not been
-- dispatched. Dispatched work runs on; its result is discarded once the
-- Brand row is gone. Returns the number of cancelled Generations.
-- ----------------------------------------
CREATE FUNCTION public.cancel_brand_generations(p_brand_id UUID)
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  v_ids UUID[];
BEGIN
  WITH cancelled AS (
    DELETE FROM generations g
    WHERE g.brand_id = p_brand_id
      AND g.status IN ('pending', 'processing')
      AND g.dispatched_at IS NULL
    RETURNING g.id
  )
  SELECT COALESCE(array_agg(id), '{}') INTO v_ids FROM cancelled;

  UPDATE generation_requests
  SET state = 'failed', finished_at = NOW()
  WHERE generation_id = ANY (v_ids) AND state = 'pending';

  RETURN COALESCE(array_length(v_ids, 1), 0);
END;
$$;

-- ----------------------------------------
-- close_orphaned_generation_requests: close unfinished requests whose
-- Generation no longer exists (cascaded away with its Brand). The request
-- itself is kept, so replays still cannot recreate the work.
-- ----------------------------------------
CREATE FUNCTION public.close_orphaned_generation_requests()
RETURNS INTEGER
LANGUAGE sql
SECURITY DEFINER
SET search_path = public
AS $$
  WITH closed AS (
    UPDATE generation_requests r
    SET state = 'failed', finished_at = NOW()
    WHERE r.state = 'pending'
      AND NOT EXISTS (SELECT 1 FROM generations g WHERE g.id = r.generation_id)
    RETURNING 1
  )
  SELECT COUNT(*)::INTEGER FROM closed;
$$;

REVOKE ALL ON FUNCTION public.finish_generation_request(UUID, TEXT) FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.claim_generation(TEXT, INTEGER, INTEGER, INTEGER, INTEGER) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.heartbeat_generation(UUID, UUID, INTEGER) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.mark_generation_dispatched(UUID, UUID) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.complete_generation(UUID, UUID, TEXT, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.fail_generation(UUID, UUID, TEXT, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.recover_expired_generations(INTEGER) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.cancel_brand_generations(UUID) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.close_orphaned_generation_requests() FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.claim_generation(TEXT, INTEGER, INTEGER, INTEGER, INTEGER) TO service_role;
GRANT EXECUTE ON FUNCTION public.heartbeat_generation(UUID, UUID, INTEGER) TO service_role;
GRANT EXECUTE ON FUNCTION public.mark_generation_dispatched(UUID, UUID) TO service_role;
GRANT EXECUTE ON FUNCTION public.complete_generation(UUID, UUID, TEXT, TEXT, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.fail_generation(UUID, UUID, TEXT, TEXT, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.recover_expired_generations(INTEGER) TO service_role;
GRANT EXECUTE ON FUNCTION public.cancel_brand_generations(UUID) TO service_role;
GRANT EXECUTE ON FUNCTION public.close_orphaned_generation_requests() TO service_role;
