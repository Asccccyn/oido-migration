"""R6′（2026-10-23，她批 R6P 方案）：分析任务串行执行器。

生产由 __main__ 以独立线程启动（uvicorn 之外、进程内单写者）：
  - 启动围栏（RV2-03，复审 20261106 第二轮）：本进程启动时，上一进程遗留的
    未封版 queued/running 一律终结（cancelled + 递增 fence）——执行器随进程死，
    这些作业没有在途 owner；E 侧按"消息无分析恢复/已封版快照"合同处理，不重算。
    E 的 cancel/fence 对在线取消仍有效；启动后新建的作业照常执行。
  - 领取：BEGIN IMMEDIATE 下取一条 queued（或本进程内租约过期的 running）→ 置
    running+租约；执行：复用 analysis_worker.process_one（阶段间 fence 检查点）。
测试与 MCP stdio 路径不启动线程：HTTP/MCP 同步行为维持（EXECUTOR_ACTIVE=False）。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

EXECUTOR_ACTIVE = False  # __main__ 启动线程时置 True（HTTP wait_ms 据此选轮询/内联）


def _now_rfc3339() -> str:
    return datetime.now(timezone.utc).isoformat()


def terminate_unfenced_leftovers(conn: sqlite3.Connection) -> int:
    """RV2-03：启动围栏——终结上一进程遗留的未封版作业（queued/running）。

    只在执行器线程启动时调用一次：这些行没有活的 owner（执行器随上一进程死亡），
    继续领取只会把旧计算重跑到 partial（复审反例）。递增 fencing_token 使任何
    迟到的旧提交也被拒。已终态（succeeded/partial/failed/cancelled）的行不动——
    它们是已封版事实，读取面照常。
    """
    cur = conn.execute(
        """UPDATE analysis_runs SET status = 'cancelled',
           fencing_token = fencing_token + 1,
           lease_owner = NULL, lease_expires_at = NULL, updated_at = ?
           WHERE status IN ('queued', 'running')""",
        (_now_rfc3339(),),
    )
    conn.commit()
    return cur.rowcount


def run_forever(db_path, poll_interval: float = 0.5) -> None:
    """生产线程体：独立连接（不动 HTTP 连接），单线程串行领任务。"""
    global EXECUTOR_ACTIVE
    from oido.config import OidoConfig
    from oido.storage.db import open_db
    from oido.storage.objects import ObjectStore
    from oido.service.analyses import AnalysisService
    from oido.service.assets import AssetService
    from oido.service.ingest import IngestService
    from oido.service.variants import VariantService
    from oido.workers import analysis_worker

    cfg = OidoConfig.from_env()
    conn = open_db(db_path)
    owner = f"executor-{threading.get_ident()}"
    EXECUTOR_ACTIVE = True
    # RV2-03：先围栏再领任务——上一进程遗留的未封版作业终结，不由本进程重跑
    fence_terminated = terminate_unfenced_leftovers(conn)
    if fence_terminated:
        print(f"[executor] startup fence terminated {fence_terminated} unfenced job(s) from previous process", flush=True)
    objects = ObjectStore(cfg.data_root)
    assets = AssetService(conn, objects)
    # D12 + C10：启动恢复时同步清理上一进程遗留的短期环境资产与已过期环境摘要
    try:
        assets.purge_temporary_assets(max_age_seconds=0, only_terminal=True)
        assets.prune_expired_environment_summaries()
    except Exception:
        pass
    analyses = AnalysisService(conn)
    variants = VariantService(conn, objects)
    ingest = IngestService(conn, assets)
    last_sweep = time.monotonic()
    try:
        while True:
            try:
                # analysis_id=None：process_one 自带领取（queued/租约过期，fence+lease 复用）
                did = analysis_worker.process_one(
                    conn=conn, analyses=analyses, variants=variants, ingest=ingest,
                    objects=objects, worker_name=owner,
                )
            except Exception:
                did = None  # 内部已按 fence 终态化；异常不杀线程
            if time.monotonic() - last_sweep >= 60.0:
                last_sweep = time.monotonic()
                try:
                    assets.purge_temporary_assets(max_age_seconds=180, only_terminal=True)
                    assets.prune_expired_environment_summaries()
                except Exception:
                    pass
            if did is None:
                time.sleep(poll_interval)
    finally:
        EXECUTOR_ACTIVE = False
        conn.close()
