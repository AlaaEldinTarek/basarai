-- A legacy RATE_LIMITED Generation was written by the provider error mapper.
-- Agent Allowance denials never created a Generation. The legacy mapper did
-- not retain the HTTP response needed to establish whether billing occurred.
-- Preserve the failed Generation, its Dispatch marker, and its reservation.
-- Treat its previous charge as uncertain for subsequent confirmation matching
-- only when the durable Dispatch marker exists. Leave older records without
-- that evidence untouched.
UPDATE public.generations
SET error_code = 'PROVIDER_OUTCOME_UNKNOWN',
    error_message = 'The provider has reported a rate or quota limit. Check your provider account, limits and billing. Basar''s Agent Allowance was not the cause. You may have been charged. Confirm before trying again.'
WHERE status = 'failed' AND error_code = 'RATE_LIMITED' AND dispatched_at IS NOT NULL;
