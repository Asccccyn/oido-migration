-- An environment capture can be cancelled before its upload commits.
-- This owner/ref fact applies only to temporary ingestion, not standard audio.
CREATE TABLE IF NOT EXISTS temporary_ref_cancellations (
  owner TEXT NOT NULL,
  origin_kind TEXT NOT NULL,
  external_id TEXT NOT NULL,
  cancelled_at TEXT NOT NULL,
  PRIMARY KEY (owner, origin_kind, external_id)
);
