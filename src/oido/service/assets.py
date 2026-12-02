"""资产服务：登记、来源、生命周期与 owner 删除（ARCH §5/§12.3）。

审计 F01/F02/F03 修复后的删除语义：
1. **意图先持久化**：事务内置 deletion_requested、取消任务（递增 fence）、写墓碑；
   提交后读取立即被阻断——此后任何 IO 失败都不丢失删除意图。
2. 对象清理（原声/派生/artifact）分阶段执行，单对象失败不回滚意图（可重试）。
3. 派生数据清库：evidence、stages、artifacts 行与对象一并清理。
删除权高于 pin、缓存、派生物。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

from oido.domain.ids import new_id, utc_now_rfc3339
from oido.domain.states import asset_transition
from oido.storage.objects import ObjectStore

# 自愈清扫的宽限：保护"意图已登记、文件已写、元数据事务未提交"的进行中上传
# 不被同 owner 的并发清扫误删（另一连接看不到未提交事务，只能靠时间窗）
UPLOAD_INTENT_GRACE_SECONDS = 300
# R09：短期环境原音物理删除后，去原音结构化证据摘要的默认最长只读保留窗（秒）
ENVIRONMENT_SUMMARY_TTL_SECONDS = 180


class AssetError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class AssetService:
    def __init__(self, conn: sqlite3.Connection, objects: ObjectStore):
        self.conn = conn
        self.objects = objects

    def temporary_ref_cancelled(self, owner: str, origin_kind: str, external_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM temporary_ref_cancellations WHERE owner=? AND origin_kind=? AND external_id=?",
            (owner, origin_kind, external_id),
        ).fetchone() is not None

    def register_upload(
        self,
        *,
        owner: str,
        data: bytes,
        source_kind: str,
        mime: Optional[str] = None,
        retention: str = "standard",
        origin: Optional[dict] = None,
    ) -> dict:
        if source_kind not in ("user_upload", "assistant_tts", "external_import"):
            raise AssetError("invalid_input", f"bad source_kind: {source_kind}")
        # R07/S02：TTS 音色版本绑定（D02）在持久化入口强制；字段必须是真字符串
        # （SQLite 会把 True 存成 "1"——不能用 str(...) 真值判断代替类型验证）
        if source_kind == "assistant_tts":
            vp = origin.get("voice_profile_id") if isinstance(origin, dict) else None
            vv = origin.get("voice_profile_version") if isinstance(origin, dict) else None
            if not (isinstance(vp, str) and vp.strip()
                    and isinstance(vv, str) and vv.strip()):
                raise AssetError(
                    "invalid_input",
                    "assistant_tts requires string origin.voice_profile_id + voice_profile_version (D02)",
                )
        audio_id = new_id("aud")
        key = f"originals/{audio_id}"
        # ── T02 四审残留闭合：写前意图（write-ahead intent）────────────────
        # 登记先于文件产生。数据库不可写（如他连接持写锁）→ 这里直接失败，
        # **不会产生任何无索引字节**；登记成功后无论后续哪一步死，恢复依据都已在库。
        try:
            self.conn.execute(
                """INSERT INTO orphan_objects (object_key, audio_id, owner, created_at)
                   VALUES (?, ?, ?, ?)""",
                (key, audio_id, owner, utc_now_rfc3339()),
            )
            self.conn.commit()
        except sqlite3.Error:
            self.conn.rollback()
            raise
        try:
            sha = self.objects.put_bytes(key, data)
            now = utc_now_rfc3339()
            # 审计 F05：多语句写库全程带回滚
            self.conn.execute("BEGIN IMMEDIATE")
            # The upload intent and file may already exist when a cancellation
            # commits on another connection. Check the reference under the
            # same write transaction that would make the asset readable.
            if retention == "temporary" and origin and origin.get("external_id") and self.temporary_ref_cancelled(
                    owner, origin.get("kind", "direct_upload"), origin["external_id"]):
                raise AssetError("asset_tombstoned", "this temporary audio reference was cancelled")
            self.conn.execute(
                """INSERT INTO audio_assets
                   (audio_id, owner, scope, source_kind, original_object_key, sha256, bytes,
                    media_mime, lifecycle, retention, created_at)
                   VALUES (?, ?, 'private', ?, ?, ?, ?, ?, 'active', ?, ?)""",
                (audio_id, owner, source_kind, key, sha, len(data), mime, retention, now),
            )
            if origin:
                self.conn.execute(
                    """INSERT INTO audio_origins
                       (origin_id, audio_id, origin_kind, external_id,
                        voice_profile_id, voice_profile_version, provider_model_revision)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        new_id("org"), audio_id, origin.get("kind", "direct_upload"),
                        origin.get("external_id"), origin.get("voice_profile_id"),
                        origin.get("voice_profile_version"), origin.get("provider_model_revision"),
                    ),
                )
            # 成功：意图行与资产行**同事务**消除（资产存在 ⟺ 意图消失）
            self.conn.execute(
                "DELETE FROM orphan_objects WHERE object_key = ?", (key,)
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            # S03：补偿删除自己刚写的对象（只删本次 key，不扫目录）。
            try:
                self.objects.delete(key)
                try:
                    self.conn.execute(
                        "DELETE FROM orphan_objects WHERE object_key = ?", (key,)
                    )
                    self.conn.commit()
                except sqlite3.Error:
                    # 文件已删、行未清：留下指向已删文件的陈旧行——
                    # cleanup 会发现文件不存在并标 resolved，有恢复依据，非静默丢失
                    self.conn.rollback()
            except OSError:
                # 文件没删掉：写前登记的意图行**就是**孤儿记录——它在文件产生之前
                # 已持久化，不依赖此刻可能仍不可写的数据库（四审残留的闭合点）
                pass
            raise
        # 自愈：清掉该 owner 此前的陈旧孤儿（带宽限，保护进行中的上传）
        try:
            self.cleanup_orphans(owner, min_age_seconds=UPLOAD_INTENT_GRACE_SECONDS)
        except Exception:
            pass
        return {"audio_id": audio_id, "sha256": sha, "bytes": len(data), "lifecycle": "active"}

    def cleanup_orphans(self, owner: str, *, min_age_seconds: int = 0) -> dict:
        """清扫该 owner 的未解决孤儿对象。

        - 只动**登记过**的键（写前意图行），不扫目录；
        - 引用核对：被 active 资产引用的键视为有效对象，不删最终对象、仅标
          resolved——但其键约束下的崩溃临时残留（RV03）仍回收；
        - 宽限：min_age_seconds 内的登记可能是进行中的上传，跳过（并发清扫保护）。
        RV03（复审 20261106）：最终对象与该意图受键约束的临时对象（<key>.tmp-*，
        fsync 后 rename 前中断的产物）都处理完才 resolved——此前消费者只删最终键，
        随机 .tmp 任何人都认不出，真实入库中断后永久残留。
        删文件成功才标记 resolved；失败保留行供下次重试。
        """
        now = utc_now_rfc3339()
        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=min_age_seconds)
        ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        rows = self.conn.execute(
            """SELECT orphan_id, object_key,
                      EXISTS (SELECT 1 FROM audio_assets aa
                              WHERE aa.original_object_key = orphan_objects.object_key
                                AND aa.lifecycle = 'active') AS referenced
               FROM orphan_objects
               WHERE owner = ? AND resolved_at IS NULL AND created_at <= ?""",
            (owner, cutoff),
        ).fetchall()
        resolved = 0
        for row in rows:
            try:
                if row["referenced"]:
                    self.objects.delete_temp_children(row["object_key"])
                else:
                    self.objects.delete(row["object_key"])
                    self.objects.delete_temp_children(row["object_key"])
            except OSError:
                continue          # 删除失败：保留行，下次重试（不假标 resolved）
            self.conn.execute(
                "UPDATE orphan_objects SET resolved_at = ? WHERE orphan_id = ?",
                (now, row["orphan_id"]),
            )
            # 被 active 资产引用的陈旧意图行未进入删除集，仅标 resolved_at 避免重复扫描，
            # 不计入 resolved（已回收孤儿）数量
            if not row["referenced"]:
                resolved += 1
        self.conn.commit()
        return {"candidates": len(rows), "resolved": resolved}

    def get(self, audio_id: str, *, principal: str) -> dict:
        row = self.conn.execute(
            "SELECT * FROM audio_assets WHERE audio_id = ?", (audio_id,)
        ).fetchone()
        if row is None:
            # 统一口径：不存在与无权同形，不泄露存在性（EXEC §4.1）
            raise AssetError("not_visible", "audio not found")
        if row["owner"] != principal:
            raise AssetError("not_visible", "audio not found")
        if row["lifecycle"] != "active":
            raise AssetError("not_visible", "audio not found")
        return dict(row)

    def request_delete(self, audio_id: str, *, principal: str, only_terminal: bool = False) -> str:
        """owner 删除。按作业/周期回收短期资产时，不取消其他活跃作业。"""
        # ── 第 1 步：意图先持久化（F02：此后任何失败都不回滚删除）──────────
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute("SELECT * FROM audio_assets WHERE audio_id = ?", (audio_id,)).fetchone()
            if row is None:
                self.conn.commit()
                return "already_gone"
            if row["owner"] != principal:
                raise AssetError("forbidden", "not owner")
            if row["lifecycle"] in ("purged", "tombstoned"):
                self.conn.commit()
                return "already_gone"
            if only_terminal and self.conn.execute(
                    "SELECT 1 FROM analysis_runs WHERE audio_id=? AND status IN ('queued','running') LIMIT 1",
                    (audio_id,)).fetchone():
                # AnalysisService.create checks active lifecycle atomically.
                # A competing valid job either committed first (retain) or
                # observes the deletion intent and cannot create a new job.
                self.conn.commit()
                return "retained_in_use"
            if row["lifecycle"] == "active":
                asset_transition("active", "deletion_requested")
            self.conn.execute(
                "UPDATE audio_assets SET lifecycle = 'deletion_requested', deleted_at = ? WHERE audio_id = ?",
                (utc_now_rfc3339(), audio_id),
            )
            # F01：取消任务必须同时递增 fencing_token，否则已删除资产的任务可被 claim 复活
            self.conn.execute(
                """UPDATE analysis_runs
                   SET status = 'cancelled', fencing_token = fencing_token + 1, updated_at = ?
                   WHERE audio_id = ? AND status IN ('queued', 'running')""",
                (utc_now_rfc3339(), audio_id),
            )
            self.conn.execute(
                """INSERT OR REPLACE INTO deletion_tombstones (audio_id, owner, deleted_at)
                   VALUES (?, ?, ?)""",
                (audio_id, principal, utc_now_rfc3339()),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

        # ── 第 2 步：清理对象（单对象失败不回滚意图；下次重入可重试）────────
        # R01：失败对象的**数据库索引必须保留**，否则重试失去枚举目标。
        # variant 行不删（本来就保留）；artifact 行只在文件删除成功后删。
        cleanup_failed = False
        artifact_ids_removed: list[str] = []
        for variant in self.conn.execute(
            "SELECT object_key FROM audio_variants WHERE audio_id = ?", (audio_id,)
        ):
            if variant["object_key"]:
                try:
                    self.objects.delete(variant["object_key"])
                    # RV03：同键约束下的崩溃临时残留一并回收（variant 重写中断产物）
                    self.objects.delete_temp_children(variant["object_key"])
                except OSError:
                    cleanup_failed = True
        artifact_rows = self.conn.execute(
            """SELECT a.artifact_id, a.object_key FROM artifacts a
               JOIN analysis_runs r ON r.analysis_id = a.analysis_id
               WHERE r.audio_id = ?""",
            (audio_id,),
        ).fetchall()
        for artifact in artifact_rows:
            try:
                self.objects.delete(artifact["object_key"])
                self.objects.delete_temp_children(artifact["object_key"])
                artifact_ids_removed.append(artifact["artifact_id"])
            except OSError:
                cleanup_failed = True          # 行保留：重试可再次枚举该对象
        try:
            self.objects.delete(row["original_object_key"])
            self.objects.delete_temp_children(row["original_object_key"])
        except OSError:
            cleanup_failed = True

        # ── 第 3 步：派生数据清库 + 终态（F03/R01；R09 短期环境去原音 TTL 摘要）─────
        try:
            if row["retention"] == "temporary":
                self._preserve_temporary_environment_summaries(audio_id=audio_id, owner=principal)
            self.conn.execute("DELETE FROM audio_transcripts WHERE audio_id = ?", (audio_id,))
            self.conn.execute(
                """DELETE FROM evidence_items WHERE analysis_id IN
                   (SELECT analysis_id FROM analysis_runs WHERE audio_id = ?)""",
                (audio_id,),
            )
            self.conn.execute(
                """DELETE FROM analysis_stages WHERE analysis_id IN
                   (SELECT analysis_id FROM analysis_runs WHERE audio_id = ?)""",
                (audio_id,),
            )
            if artifact_ids_removed:
                marks = ",".join("?" for _ in artifact_ids_removed)
                self.conn.execute(
                    f"DELETE FROM artifacts WHERE artifact_id IN ({marks})",
                    artifact_ids_removed,
                )
            if cleanup_failed:
                # 清理未完成：保持 deletion_requested（可重试），不假装 tombstoned；
                # 读取与任务已被第 1 步阻断
                self.conn.commit()
                return "deletion_requested_pending_cleanup"
            self.conn.execute(
                "UPDATE audio_assets SET lifecycle = 'tombstoned' WHERE audio_id = ?",
                (audio_id,),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return "tombstoned"

    def purge_temporary_assets(
        self,
        *,
        owner: Optional[str] = None,
        audio_ids: Optional[list[str]] = None,
        max_age_seconds: int = 180,
        only_terminal: bool = True,
    ) -> dict:
        """D12：回收短期环境资产（仅限 retention='temporary'，绝不碰正式 standard 资产）。

        复用 request_delete 走完整引用/fence/原声/变体/墓碑生命周期。
        """
        params: list = []
        clauses = ["aa.retention = 'temporary'", "aa.lifecycle IN ('active', 'deletion_requested')"]
        if owner is not None:
            clauses.append("aa.owner = ?")
            params.append(owner)
        if audio_ids is not None:
            if not audio_ids:
                return {"candidates": 0, "purged": 0}
            marks = ",".join("?" for _ in audio_ids)
            clauses.append(f"aa.audio_id IN ({marks})")
            params.extend(audio_ids)
        else:
            cutoff = (
                datetime.now(timezone.utc) - timedelta(seconds=max(0, max_age_seconds))
            ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            clauses.append("aa.created_at <= ?")
            params.append(cutoff)
        if only_terminal:
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM analysis_runs ar "
                "WHERE ar.audio_id = aa.audio_id AND ar.status IN ('queued', 'running'))"
            )
        rows = self.conn.execute(
            f"SELECT aa.audio_id, aa.owner FROM audio_assets aa WHERE {' AND '.join(clauses)}",
            tuple(params),
        ).fetchall()
        purged = 0
        for r in rows:
            try:
                state = self.request_delete(r["audio_id"], principal=r["owner"], only_terminal=only_terminal)
                if state in ("tombstoned", "already_gone"):
                    purged += 1
            except AssetError:
                continue
        # C10：启动与周期清扫临时资产时一并物理清除已过期的去原音环境摘要行
        pruned_summaries = self.prune_expired_environment_summaries() if audio_ids is None else 0
        return {"candidates": len(rows), "purged": purged, "pruned_summaries": pruned_summaries}

    def _has_env_summary_table(self) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='environment_evidence_summaries'"
        ).fetchone()
        return row is not None

    def _preserve_temporary_environment_summaries(
        self,
        *,
        audio_id: str,
        owner: str,
        ttl_seconds: int = ENVIRONMENT_SUMMARY_TTL_SECONDS,
    ) -> int:
        """R09：仅针对 retention='temporary' 且已完成的 environment 分析，在原音删除前
        留存受 TTL 约束的去原音只读证据摘要；取消/失败/正式 standard 资产绝不留存。"""
        if not self._has_env_summary_table():
            return 0
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        expires_iso = (now_dt + timedelta(seconds=max(1, ttl_seconds))).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        # 顺手清理已过期的摘要行
        self.conn.execute(
            "DELETE FROM environment_evidence_summaries WHERE expires_at <= ?",
            (now_iso,),
        )
        runs = self.conn.execute(
            """SELECT r.analysis_id, r.revision, s.detail
               FROM analysis_runs r
               JOIN analysis_stages s ON s.analysis_id = r.analysis_id
               WHERE r.audio_id = ?
                 AND r.profile = 'environment'
                 AND r.status IN ('succeeded', 'partial')
                 AND s.capability = 'environment_facts'""",
            (audio_id,),
        ).fetchall()
        saved = 0
        for run in runs:
            try:
                detail = json.loads(run["detail"]) if run["detail"] else {}
            except (TypeError, ValueError):
                continue
            env_facts = detail.get("environment") if isinstance(detail, dict) else None
            if not isinstance(env_facts, dict):
                continue
            payload = json.dumps({"environment": env_facts}, ensure_ascii=False)
            self.conn.execute(
                """INSERT OR REPLACE INTO environment_evidence_summaries
                   (analysis_id, owner, revision, payload_json, expires_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (run["analysis_id"], owner, int(run["revision"]), payload, expires_iso, now_iso),
            )
            saved += 1
        return saved

    def prune_expired_environment_summaries(self, *, now_iso: Optional[str] = None) -> int:
        if not self._has_env_summary_table():
            return 0
        now = now_iso or utc_now_rfc3339()
        cur = self.conn.execute(
            "DELETE FROM environment_evidence_summaries WHERE expires_at <= ?",
            (now,),
        )
        self.conn.commit()
        return int(cur.rowcount or 0)

    def get_environment_summary(
        self,
        analysis_id: str,
        *,
        principal: str,
        now_iso: Optional[str] = None,
    ) -> Optional[dict]:
        """R09：在原音已删且处于 TTL 窗口内时，按 owner 隔离返回去原音只读环境摘要；过期自动清除并返回 None。"""
        if not self._has_env_summary_table():
            return None
        now = now_iso or utc_now_rfc3339()
        self.conn.execute(
            "DELETE FROM environment_evidence_summaries WHERE expires_at <= ?",
            (now,),
        )
        row = self.conn.execute(
            """SELECT s.analysis_id, s.owner, s.revision, s.payload_json, s.expires_at, aa.lifecycle
               FROM environment_evidence_summaries s
               LEFT JOIN analysis_runs ar ON ar.analysis_id=s.analysis_id
               LEFT JOIN audio_assets aa ON aa.audio_id=ar.audio_id AND aa.owner=s.owner
               WHERE s.analysis_id = ? AND s.owner = ? AND s.expires_at > ?""",
            (analysis_id, principal, now),
        ).fetchone()
        self.conn.commit()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            return None
        env_facts = payload.get("environment") if isinstance(payload, dict) else None
        if not isinstance(env_facts, dict):
            return None
        return {
            "analysis_id": row["analysis_id"],
            "revision": int(row["revision"]),
            "profile": "environment",
            "state": "ready",
            # The analysis is ready even if its physical deletion is still
            # pending. Only the canonical asset terminal state proves purge.
            "raw_audio_purged": row["lifecycle"] in ("tombstoned", "purged"),
            "expires_at": row["expires_at"],
            "environment": env_facts,
        }
