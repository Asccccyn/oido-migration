-- 0005: 本地说话人声纹底库（裁定 1 + 复审 D17：只存本机嵌入向量，绑定主体与预处理版本，绝不上传云端）
CREATE TABLE IF NOT EXISTS speaker_voiceprints (
    speaker_id TEXT PRIMARY KEY,
    owner_principal TEXT NOT NULL DEFAULT 'est',
    display_name TEXT NOT NULL,
    model_id TEXT NOT NULL,
    preprocess_version TEXT NOT NULL DEFAULT 'wespeaker-16k-v1',
    embedding_json TEXT NOT NULL,
    sample_count INTEGER NOT NULL DEFAULT 1,
    effective_speech_ms INTEGER NOT NULL DEFAULT 0,
    quality_meta_json TEXT NOT NULL DEFAULT '{}',
    source_refs_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
