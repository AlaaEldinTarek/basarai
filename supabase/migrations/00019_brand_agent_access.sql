-- ========================================
-- Agent Access: a per-Brand switch, off by default.
-- Only Brands with it on are visible to or usable by Agent Connections.
-- ========================================

ALTER TABLE brands
  ADD COLUMN IF NOT EXISTS agent_access_enabled BOOLEAN NOT NULL DEFAULT FALSE;

COMMENT ON COLUMN brands.agent_access_enabled IS
  'Agent Access: whether Agent Connections may see and use this brand (off by default)';
