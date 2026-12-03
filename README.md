# oído

- 2026-12-02 16:49 PST **已切生产** · 运行包 `oido-releases/lifecycle-20261202-bfb91c8`（基于 `8ff8ffb` / 代码 `bfb91c8`，PID `65559`），`oido.sqlite3` 由 v6 升至 **v7**（`PRAGMA quick_check: ok`）。`/health/ready` 200（`db: true`、`ingest: true`、`offline_analysis: true`、`environment_analysis: true`）。切前一致备份位于 `~/Backups/joint-cutover-20261202-1646/`。

- 2026-12-02（本地开发基线，未发布）· `bfb91c8` 配套 Siren `e7e5908`：未建单的取消事实进入既有 idempotency_records 作业身份账本，创建/取消同一写事务裁决；同键迟到和重试返回终态，其他作用域及共享资产保持原合同。未增加迁移；双连接并发、持久重开及真实 HTTP 通过。

- 2026-12-02（本地开发基线，未发布）· `5f7a4b6` 与 Siren `9d5198a`：短期引用入库前的取消事实持久化，并在资产提交事务内裁决；按作业键取消后仅在无其他活跃作业时回收共享临时资产，整资产删除原合同保持。`temporary_audio_state` 及环境摘要按正本实际清理终态给证据；待清理原键重试、真实 HTTP 在途接收及共享作业均隔离通过。迁移 v7 仅隔离验证；现役 PID、v6 库和运行包未改动。

- 2026-12-02 05:25 PST 生产配置已启用 `environment_analysis`。运行包 `joint-20261129-cf9eb63` 以独立 Siren 身份接收通话环境窗口；就绪接口实测开关为 true。Siren 经正式接口用合成输入完成 `yamnet-onnx-v1` 分析，临时原音已清理，26 个既有标准音频资产的记录键已核对。切前备份和回执在 `~/Backups/call-audio-20261202-d67141c1-36aac21/`。

- 2026-12-02（本地开发基线，待发布）· `e01c6ff` 使环境分析取消与已删除音频重放成为终态（`src/oido/api/http.py`、`src/oido/service/ingest.py` 及单测 `tests/unit/test_environment_cancel_terminal.py`）。现役生产进程（PID `68206`，端口 `8791`）仍运行 `joint-20261129-cf9eb63`（库 v6）。

- 2026-11-29（**已部署并重启**，太平洋时间 19:13 验收，代码 `cf9eb63`，发布目录 `~/Projects/oido-releases/joint-20261129-cf9eb63`，库 v6）：上线 `POST /v1/speakers/verify?range_evidence=1` 逐段采样归属与过期环境摘要清扫（C10）。LaunchAgent `com.charstarearth.oido` 运行于 `127.0.0.1:8791`，`/health/ready` 返回 `ready`（`db: true`、`ingest: true`、`offline_analysis: true`、`environment_analysis: false`）；`audio_assets` 25 行、`speaker_voiceprints` 0 行（本人声纹模板待录入，独立只读 `OIDO_SIREN_AUTH_TOKEN` 待建库后与 Siren 配套接通）。切前备份 `~/Backups/joint-voice-20261129-1910/`。

- 2026-11-30（上海，本地候选）通话声纹核验支持 `POST /v1/speakers/verify?range_evidence=1`。提交最长 3 秒的 16 kHz 单声道切片，返回相对本次请求起点的连续半开采样区间、采样总数及右侧需保留的采样数。区间可为 `matched`、`bystander`、`unknown` 或 `quiet`。短音与模糊边界保留不确定性。请求使用现有本地模板和 WeSpeaker，不写模板。普通核验沿用原回应格式。

- 2026-11-28（**已部署并重启**，太平洋时间 02:55 验收，代码 `c40e3dc` / 提交 `b23dd07`，发布目录 `~/Projects/oido-releases/joint-20261128-b23dd07`，库 v5）：配套 Siren `joint-20261128-3d097e9` 与 estómago `joint-20261128-c98b8c74` 首位切服。发布包附带经 `MANIFEST.json` SHA-256 核验的 `yamnet.onnx`/`wespeaker.onnx` 与既有 `.venv` 软链；LaunchAgent `com.charstarearth.oido` 启动于 `127.0.0.1:8791`，`/health/live` 与 `/health/ready` 200（`environment_analysis: false`，沿用既有令牌与数据根），库自 v4 迁至 v5（`audio_assets` 24 行不变、`speaker_voiceprints` 0 行）。切前备份 `~/Backups/joint-siren-calendar-20261128-021135`。

- 2026-11-28（**本地验证，未部署**，代码 `c40e3dc`，配套 Siren `9617a5d` 与 estómago `8c20387b`）：完成 2026-11-28 独立三仓联合复审全部 O 侧缺陷（D11/D12/D17）修复——`sound_classifier.py` 废弃硬编码下标，改为启动时按稳定 AudioSet `mid` 从 `models/yamnet_class_map.csv` 精确解析类组（剔除 `Animal`/`Children playing`/`Alarm`/`Telephone`/`Scary music`/`Waterfall`/`Chant`/`Tap` 等错配）并标明 `raw_yamnet_frame_score`；`0005_speaker_voiceprints.sql` 与 `speaker_verify.py`/`http.py` 补齐有效语音帧截取（静音不计入时长）、纯音/非人声质检门禁（拒绝 160Hz 正弦波 422 `NON_SPEECH_AUDIO`）、`est` 主体写门禁（`siren` 写返 403）、带 `cosine_similarity` 与有效时长的丰富 `verify` 证据，以及 `asyncio.to_thread` 非阻塞可取消核验；`ingest.py`/`analyses.py`/`assets.py`/`executor.py` 为 `siren:env_*` 强制 `retention="temporary"`、按 `(requested_by, scope_key)` 作用域合并排队任务避免双路通话互杀、新增 `POST /v1/analyses:cancel-by-key` 支持分析 ID 未知前取消并清理临时音频与变体，并在启动围栏与执行器周期清扫中只回收临时资产（绝不动 `standard` 正式录音）。验证：pytest 全套 **307 通过 / 0 失败**（跳过预存无关用例 `tests/security/test_fourth_reaudit_regressions.py`）；未切生产，现役库仍为 v4，真人声纹登记与猫叫标定待切服后进行。

- 2026-11-27（**本地验证，未部署**，代码 `dc3d4cb`，叠加 `9c6b220`，配套 Siren `4560504` 与 estómago 裁定 1）：升级本地声纹库与本地环境音分类（纯 CPU ONNX，不争抢 GPU/MLX、绝不上传云端）。新增迁移 `0005_speaker_voiceprints.sql`（库升至 v5）；接入 WeSpeaker ResNet34-LM ONNX（25 MB，Apache-2.0，256 维本地声纹）并提供 `GET /v1/speakers`、`POST /v1/speakers/{speaker_id}/enroll`（支持音频字节或 `audio_ref`、增量追加平均）、`DELETE /v1/speakers/{speaker_id}`、`POST /v1/speakers/verify`；接入 YAMNet ONNX（15 MB，Apache-2.0，AudioSet 521 类）合并输出 `cat_meow`/`dog_bark`/`traffic`/`rain`/`music`/`laughter`/`cough_sneeze`/`keyboard_typing`/`door_knock` 与旁人说话 `nearby_speech`（命中 `speech` 窗先经本地 `owner` 声纹过滤，本人说话不记为背景音，旁人说话标为 `nearby_speech`，无模型时优雅降回 DSP 信号级）；`.onnx` 权重已 gitignore，仓库仅追踪 `models/MANIFEST.json` 与 `models/yamnet_class_map.csv`。验证：真实 M6 CPU 实测 YAMNet 4.3ms/3s、WeSpeaker 55–72ms/段；pytest 全套 305 通过 / 0 失败（跳过既有预存不相关测试文件 `tests/security/test_fourth_reaudit_regressions.py`）；真实用户录音建声纹与真实猫叫标定待切服后执行；未切生产。

- 2026-11-27（**本地验证，未部署**，代码 `9c6b220`，配套 Siren `265b43e` 与 estómago 语音升级 P6）：新增低优先级信号级环境观察 `profile="environment"`。新增 `environment_analysis` 特性开关（默认关闭）与 `OIDO_SIREN_AUTH_TOKEN`（`principal="siren"`，与 `est` 隔离）；实现纯 DSP 信号级检测器 `oido-env-signal-1`（`classifier_status="signal_level_only"`，检测持续背景与短突发精确起止毫秒，不含未验证的猫叫/交通等语义分类）；同主体排队环境任务自动合并，且执行器严格优先消费非环境深听作业，复用既有 claim/fencing/cancel 检查点。验证：`tests/test_environment_analysis.py` 3/3 通过；全套 pytest 307 通过 / 1 既有预存失败（`tests/security/test_fourth_reaudit_regressions.py::TestFourthReauditT02::test_cleanup_never_deletes_live_asset_object`，未触碰区域）；未切生产。

- 2026-11-06~08（四仓复审三批，**已部署** `lifecycle-startup-20261107-621d710`，2026-11-07 G4 切换后由后续部署沿用）：RV03（`f88d6c0`）原子写临时文件受登记键约束（`<key>.tmp-*`），写前意图可枚举并回收自己的 .tmp（真实 fsync 后 SIGKILL 回归）；RV2-03（`85c613a`）执行器启动围栏终结上一进程遗留 queued/running（不重跑到 partial）；R3-V03（`621d710`）围栏在 uvicorn 接纳前同步完成——ready 后最早接纳的任务不再被围栏取消（真实 `python -m oido` 回归）。生产 8791 运行中、数据根/令牌不变。

- 2026-10-27（**已部署并重启**，代码 `8d74ee1`，发布目录 `~/Projects/oido-releases/voice-backend-20261027`）：锁定异步分析/取消及声明开关清理后的四仓联合基线；原 LaunchAgent 已切至此目录，复用原虚拟环境、数据根、令牌与实际功能开关。8791 的 health/ready 为 200，数据库 v4；没有在部署验证中处理真人录音。回退资料：`~/Backups/pre-voice-backend-20261027-160943`。

- 2026-10-24（追加，未部署）：她裁定延伸——快照探针夹具修复（转写排队前插入，断言原样）；全套 291 绿零失败。
- 2026-10-24（隔离分支，未部署）：GLM CallHome 执行轮 B3——RE-13 生命周期（async 等待/取消按 DB 权威/终态非伪 409/wait0 幂等回概览/PCM 后取消不启新段）+RE-14（find 游标真根因=函数内 import 遮蔽、末页无假游标、MCP v2 补 cursor、compare 超预算 422、claim_next 租约函数、转写快照不一致拒执行 transcript_changed）；独立探针 13/14（transcript 快照探针结构性矛盾已记录+补充语义测试 2 绿）；290 绿/1 红（同矛盾项）。
- 2026-10-23（独立审计隔离分支，未部署）：修复模型回执冗余、MCP schema/开关边界、字节幂等、转写删除、派生物迟到复活、范围裁剪、F0时序与帧尾；保留异步调度/取消/真实宿主与真人评测阻塞。见 `docs/AUDIT_20261023.md`，不将离线通过视作生产验收。

- 2026-10-22（二批，已部署生产）：她批「全做完」——view/find/compare 三工具落地，六工具合同全通：view 五种视图全从真实测量值绘制（PIL+STFT/pYIN；artifacts 幂等复用；range 样本级裁剪；MCP 原生 image content）；find=对齐区间文字匹配（精确/fuzzy；默认3最大10；对齐不可用=409 如实）；compare=已存分析可比量差异+无基线明确拒绝「比平时」。管线质量修复：音节内峰簇合并（<120ms）、单字短语不误标 phrase_tone_unresolved。**249 测试绿**（239+10），生产烟测过（PNG/区间/无基线，烟测数据已清）。commit `d2b76da`。
声音证据服务 · Claude 工具组显示名 **“我只听你”** · 总原则：**证据给我，意思我自己听。**

**定位（宿主用户 2026-09-29）：oído 是插件。** 不拥有账号、登录、凭据、人格——身份与认证永远由宿主提供；测试在宿主已登录的环境里跑，永不搬运凭据。

- 实施基线：`docs/pack/Oido_Architecture_owner_v1.1.md` + `docs/pack/Oido_Execution_GLM_v1.1.md`（OIDO-ARCH/EXEC-1.1），决策 `docs/pack/AUDITORY_DECISIONS.md`（D01–D10 锁定）。
- 2026-10-22（分支 `voice-joint-20261022`，未部署）：联合语音批 `JOINT-VOICE-20261022`——最小完整深听落地：bearer 认证+access_audit、ffmpeg 隔离解码（audio_variants 首次生产写入）、韵律主链（F0/停顿/语速/能量-DP 低置信对齐+unaligned 降级/pypinyin 本调/utterance_median 相对半音）、投影层（schema 单源+字节预算 CI+cursor 快照绑定）、HTTP 全路由（ingest/analyses/overview/prosody/delete，ingest/offline_analysis 双 flag）、MCP stdio 六工具 v2 合同（audio_ref 口径；view/find/compare 如实 NOT_IMPLEMENTED）、0004 转写正本迁移。**239 测试绿**（基线 176+新 63）。真人语音/真实模型/真实宿主 NOT_EXECUTED。commit `409fcbe`。
- 当前状态：**WP00 + WP01 + WP03 的 P0 基础层完成**（评审定名，非"首期功能完成"——韵律谱/渲染/MCP/真实语音验收未落地）。Phase 0 四入口测试已武装（`evals/phase0/PROTOCOL.md`）。诚实清单见 `docs/IMPLEMENTATION_REPORT.md` 与 `acceptance.json`。

- 2026-10-23（分支 `audit-fix-joint-voice-20261023` 叠加，未部署）：R6′ 生命周期闭环（她批 R6P 方案）：分析缓存键纳入版本成分（PIPELINE_METHOD_VERSION + 转写内容 hash——同源新版本=新分析，旧错结果不命中；操作幂等键 409 语义不变）；`__main__` 启动进程内串行执行器线程（此前 wait_ms=0 只落 queued 无消费者、正值内联跑完不守期限——现 EXECUTOR_ACTIVE 下 HTTP wait_ms=真实轮询上限，到限返回票据）；`POST /v1/analyses/{id}/cancel`（DB fence；阶段间检查点停推进，在途计算段不可抢占如实声明）；find 截断带 next_cursor（绑定 analysis+revision+query hash）；compare 结果预算门 compare_result=2048B（新键=收紧）；HTTP find/compare 入收取紧（pydantic extra=forbid）。275 绿。
## 快速开始

```bash
.venv/bin/python scripts/supervise_tests.py --self-test     # 监督器自测（先跑这个）
.venv/bin/python scripts/supervise_tests.py --timeout-seconds 180 --rss-limit-mib 1024 \
  -- .venv/bin/python -m pytest -x -q tests/unit/test_timebase.py
```

## 边界（不可被实现便利改写）

- 不生成/存储/注入情绪分类标签；只报可核验声学量与带时间的声音事件。
- 私密原声只在 Mac mini 本地分析；不新增云端音频推理；无 remote fallback。
- 不常驻偷听；正式录音默认保留、owner 随时可删。
- 工具不接受 URL/本机路径；URL 抓取只存在于 Siren 边界（经 SSRF 加固）。
- 普通话字调与句调分字段；不确定就 uncertain。
