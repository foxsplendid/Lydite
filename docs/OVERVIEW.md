# Lydite 架构概览

Lydite 是面向 AI 编程与科研协作的本地优先、防洗白记忆验证内核（Python `>= 3.11` 纯标准库 + SQLite WAL/FTS5）。

## 1. 设计哲学：试金石（Touchstone）而非自动做梦（Auto-Dream）

主流 Agent 记忆方案往往依赖后台大模型周期性总结对话并直接覆写长期记忆。这种模式在长周期工程中面临两类结构性失效：

1. **认知污染与记忆洗白（Memory Laundering）**：外部检索文本（`external_doc`）或未经证实的模型推理（`agent_inferred`）被摘要合并后，丢失了原始证据边界，在下一次会话中被当作高可信指令执行。
2. **代码演进导致的静默过期（Silent Drift）**：当代码仓中的配置文件、函数签名或测试被修改甚至删除后，基于旧代码得出的结论若不与物理文件绑定，就会持续污染新会话。

Lydite 用确定性的本地内核机制替代黑盒总结：
- **来源分级不可越权**：严格区分 `user_stated`、`tool_verified`、`agent_inferred`、`external_doc` 四级来源；MCP 接口禁止伪造 `user_stated`，派生条目（`derived_from`）的可信度自动受限于上游最低等级。
- **物理文件锚点与三轴失效**：条目可绑定仓库相对路径与 LF 归一化 Git Blob 哈希（`file_blob` / `path_exists`）、双时态窗口（`valid_from` / `valid_until` / `event_time`）及依赖边（`depends_on`）。一旦文件变更或上游撤回，读取路径实时拦截并在 `lyd maintain` 中自动降级为 `stale`。
- **双层按需召回**：`SessionStart` 仅注入高信噪比、固定前缀可命中 Prompt Cache 的已确认简报（`<= 6,000` 字符）；大段操作流程（`procedure`）与历史证据片段通过 MCP 按查询意图动态召回。

## 2. 存储结构（`$LYDITE_HOME`）

| 文件 / 目录 | 作用 |
| --- | --- |
| `entries.db` | 核心结构化记忆库（SQLite WAL）：包含 `projects`、`entries`、`entry_sources`（含来源级 `taint_mask`）、`entry_links`、`entry_anchors`（含 `grounding_rev` 与版本级 `taint_mask`）、`entry_tags`、`outcome_events`、`fold_checkpoints`、`dead_ends`、`skill_receipts`、`session_quarantine`、`tombstones`、`entries_fts`（5 列 `trigram` 全文索引）及可选派生的 `entry_embeddings`。 |
| `transcripts.db` | 脱敏后的 L2 会话兜底库与不可变折叠片段库（`episodes`）：由 `SessionEnd` 队列、`lyd import-chat` 或 `fold_context` 写入，受信任隔离门禁保护。 |
| `runner_attestation.key` | 本地运行器用于校验技能凭证的密钥。普通 JSONL 导出不包含密钥。 |
| `config.json` | 可选本地向量检索配置（如本地 Ollama `bge-m3` 或兼容 OpenAI `/v1/embeddings` 端点）。 |
| `queue/` | 轻量级 `SessionEnd` 追加队列（`queue.jsonl`）与跨平台内核写锁（`worker.lock`）。 |
| `archives/` | `lyd gc --run` 生成的冷归档压缩包（`entries-YYYY.jsonl.gz`）。 |

## 3. 核心包模块（`lydite/`）

`lydite/` 采用零子包扁平架构，全部由 Python 标准库实现：

- `entry_schema.py`：6 类记忆模型、来源约束、正则脱敏前置与确定性内容哈希 ID。
- `store.py`：SQLite WAL 读写锁、混合检索（FTS5 `trigram` + BM25 + RRF 向量重排 + 1-hop 图/标签扩展）、查询意图分类、检索置信度评估、跨会话聚合与时间差计算。
- `anchors.py` & `invalidation.py`：可扩展多粒度结构锚点（Python `ast` 双哈希、`JSON/TOML/严格YAML子集` 键路径、通用多语言符号签名与自定义分析器注册）、`grounding_rev` 证据版本谱系、四值重巩固诊断（`VALID` / `BODY_DRIFT` / `CONTRACT_BROKEN` / `UNKNOWN`）、双时态过期与 `depends_on` 环安全级联。
- `fold_plan.py` 提供只读的 `plan_fold`，在宿主指定的容量内筛选直接观察并复核已选草稿。`folding.py` 负责写入检查点（`fold_context`）、生成有预算上限的接续帧，并将证据变化的失败记录标为待重试（`RETEST_NEEDED`）。
- `compilation.py` 在技能编译前核对来源、证据版本、完整验证命令、签名与会话见证。来自同一会话或正文相同的经历合并计数，签名不能证明两段不同文字在语义上独立。
- `review.py` 支持快照审阅、交互审阅和编辑器修订。`--auto-verify` 仅允许可从一个配置键重建的数值、布尔值或空值事实，任何不同的自由摘录都需人工审核。
- `briefing.py`：无锁 `?mode=ro` 会话启动简报生成器。
- `mcp_server.py`：标准 stdio JSON-RPC 2.0 MCP 服务端（支持多版本协议握手）。
- `transcripts.py` & `session_parsers.py`：Claude Code / Codex 会话捕获与 `Lydite Capture` 网页端聊天压缩包导入。
- `hooks.py`：Claude Code 与 Codex 一键安全配置（`lyd setup`）与环境诊断（`lyd doctor`）。
- `skills_export.py`、`render_note.py`、`gc.py`、`maintain.py`、`cli.py`：技能导出、只读视图、生命周期归档与统一 `lyd` 命令行。

## 4. 从一次失败到下一次会话

1. 宿主决定何时调用 `fold_context`，也负责释放旧上下文。写入前可以调用 [`plan_fold`](USER_GUIDE.md#plan-a-fold)，将选中的新观察送去折叠，另行保留通过复核的旧草稿 ID。折叠先写不可变片段，再写检查点。中断后以原 `fold_key` 和原载荷重试。新一轮观察应换键。相同正文仍可能命中旧条目，复测后应在观察中写明实际测试版本。
2. 启动简报只提供项目背景。接手已有任务时，先按当前用户要求调用 `resume_task` 并指定 `view="approved"`，或运行 `python -m lydite fold resume --project ID --task-id TASK --view approved --json`。只采用实际返回的有效记录。待审替换、完成或撤回会暂时阻止项目简报和默认搜索返回受影响的旧值。任务结束后仍可能恢复项目级显示，长期撤回需另做项目级审阅。用 `get_continuation_frame` 查阅进度和待重试的失败记录时，保留争议标记，摘要不能代替已批准的决定。预算只覆盖正文，宿主还需计入结构化字段。
3. `symbol_ast` 比较 Python 声明和实现，`config_key` 核对具体键值。JS/TS 的 `symbol_sig` 使用第 3 版分析器，旧摘要需重新核验。遇到无法可靠分析的改动，`UNKNOWN` 提示人工复查。[标准库实测](../eval/handoff/README.md#runtime-data-and-stale-failures)中，函数结构未变，Unicode 数据升级后旧的失败记录却可能失效。宿主可运行 [`python -m lydite.runtime_manifest`](USER_GUIDE.md#bind-runtime-dependencies) 取得指定软件包版本和字符类别，再将相关键与函数一起绑定。类别相同也可能改变行为。复核前应刷新清单，依据不足时重跑相关样例。
4. `export-skill` 可打包已确认流程。`verify-skill` 运行流程中声明的检查，`compile-skill` 默认需要来自两个任务的独立凭证。旧凭证需重新验证。重复正文、同一会话、已隔离会话或自动补出的会话 ID 不能提供新的独立证据。操作示例见[使用指南](USER_GUIDE.md)。
