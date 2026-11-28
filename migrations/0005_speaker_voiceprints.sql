-- 0005: 本地说话人声纹底库（裁定 1：只存本机嵌入向量，绝不上传云端，用于区分本人发言与旁边人声）
CREATE TABLE IF NOT EXISTS speaker_voiceprints (
    speaker_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    model_id TEXT NOT NULL,
    embedding_json TEXT NOT NULL,
    sample_count INTEGER NOT NULL DEFAULT 1,
    source_refs_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
