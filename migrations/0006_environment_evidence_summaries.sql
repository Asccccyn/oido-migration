-- 0006: R09 短期环境分析的去原音只读证据摘要（受 TTL 约束；原音/解码变体立即物理删除，窗口有效期内仅保留可复核的结构化声学摘要）
CREATE TABLE IF NOT EXISTS environment_evidence_summaries (
    analysis_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    payload_json TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_env_summaries_expires_at
    ON environment_evidence_summaries(expires_at);
