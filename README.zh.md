<div align="center">
  <img src="docs/assets/logo-mark.svg" width="112" height="112" alt="Lydite 记忆核徽标" />
  <h1>Lydite</h1>
  <p><strong>AI Agent 记忆试金石 —— 代码锚点验真 · 防记忆洗白 · 本地优先</strong></p>

  <p>
    <a href="https://pypi.org/project/lydite/"><img src="https://img.shields.io/pypi/v/lydite?color=d97706&label=PyPI" alt="PyPI version" /></a>
    <a href="https://github.com/foxsplendid/Lydite/actions/workflows/ci.yml"><img src="https://github.com/foxsplendid/Lydite/actions/workflows/ci.yml/badge.svg" alt="CI status" /></a>
    <img src="https://img.shields.io/badge/python-3.11%2B%20%7C%20%E9%9B%B6%E4%BE%9D%E8%B5%96-0d9488" alt="Python 3.11+ | 零第三方依赖" />
    <img src="https://img.shields.io/badge/protocol-MCP%20stdio-2563eb" alt="MCP Stdio" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-238636" alt="MIT License" /></a>
  </p>

  <p>
    <a href="README.md">English</a> ·
    <a href="README.zh.md"><strong>简体中文</strong></a> ·
    <a href="docs/USER_GUIDE.md">使用指南</a> ·
    <a href="docs/OVERVIEW.md">架构概览</a> ·
    <a href="browser-capture/README.md">浏览器捕获扩展</a> ·
    <a href="docs/PRIVACY.md">隐私与安全</a>
  </p>
</div>

---

**Lydite**（源自地质学与冶金史中的黑色硅质**试金石** *Lydian stone*——古希腊与近代金匠将待测金属在石面上划出条痕，一眼识破真金与掺假“愚人金”）是一个面向 **Claude Code**、**Codex CLI**、**Antigravity**、**Cursor** 及任意 MCP 宿主的本地优先记忆验证内核。

## 开发分支使用说明

`main` 保留稳定版 0.1.0，`develop` 当前版本为 `0.2.0.dev0`。请给开发版单独指定 `LYDITE_HOME`，在仓库根目录运行 `python -m lydite doctor --json` 核对版本和数据目录。全局命令 `lyd` 可能仍指向 0.1.0。[迁移验证](docs/DEVELOPMENT.md#release-checks)期间保留稳定版数据原件。

继续已有任务时，先[恢复该任务已批准的决定](docs/USER_GUIDE.md#resume-a-task-on-develop)，再参考项目背景。新要求待审、原要求已完成或已撤回时，项目简报和默认搜索会暂时隐藏受影响的旧值。

[架构概览](docs/OVERVIEW.md) 介绍结构锚点、任务折叠和技能凭证。[开发与验证](docs/DEVELOPMENT.md) 说明如何重放真实 Git 历史，[EvoCodeMem](benchmarks/evocodemem/README.md) 另测合成任务。下图汇总前身跨系统、跨批次的开发集和留出集评判，以及旧版离线回放。图中数据早于本轮研究改动。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/benchmark-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/benchmark-light.svg" />
    <img alt="Lydite 实证评测对比结果" src="docs/assets/benchmark-light.svg" width="100%" />
  </picture>
</p>

## 30 秒极速上手

通过 [`uv`](https://docs.astral.sh/uv/)（或 `pipx` / `pip`）直接从 PyPI 全局安装 `lyd` 命令：

```bash
uv tool install lydite
```

进入任意 Git 代码仓，一行命令初始化本地库（`$LYDITE_HOME`）、自动挂载宿主配置（修改前自动留存 `*.bak` 备份）并执行健康自检：

```bash
lyd init --setup all
lyd doctor
```

*（可选）* 在内置 SQLite FTS5 `trigram` 词法检索之上挂载本地语义向量混合重排（离线时自动无感降级回 FTS5）：

```bash
lyd config embed --url http://127.0.0.1:11434/api/embed --model bge-m3
```

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/terminal-demo-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/terminal-demo-light.svg" />
    <img alt="Lydite 终端安装与单键交互审阅演示" src="docs/assets/terminal-demo-light.svg" width="100%" />
  </picture>
</p>

## 多 Agent 无缝共享同一记忆底座

Lydite 将所有数据安全保存在用户本地目录（macOS/Linux 默认 `~/.local/share/lydite`，Windows 默认 `%LOCALAPPDATA%\Lydite`），跨工具共享且互不锁死：

<details open>
<summary><strong>Claude Code 与 Codex CLI（一键自动挂载）</strong></summary>

<br />

默认干跑预览精确 diff，加 `--run` 幂等写入（支持 `--uninstall` 无损卸载）：

```bash
lyd setup all          # 干跑预览即将写入宿主配置文件的 unified diff
lyd setup all --run    # 自动合并 MCP 与 SessionStart/SessionEnd Hook（自动备份 *.bak）
```

- **`SessionStart` Hook** 以只读方式提供不超过 6,000 字符的已确认项目背景，不会自行选择当前任务。
- **Stdio MCP（`lyd mcp`）** 支持按需搜索和提议草稿。使用开发版接手已有任务时，调用 `resume_task` 并指定 `view="approved"`。
- **`SessionEnd` Hook**：轻量追加会话结束事件，由 `lyd maintain` 统一脱敏归入 `transcripts.db`。

</details>

<details>
<summary><strong>Antigravity / Cursor / 其他标准 MCP 宿主</strong></summary>

<br />

在宿主的 `mcp_config.json`（例如 Antigravity 的 `~/.gemini/config/mcp_config.json` 或 Cursor 的 `~/.cursor/mcp.json`）中添加：

```json
{
  "mcpServers": {
    "lydite": {
      "command": "lyd",
      "args": ["mcp", "--agent", "antigravity"]
    }
  }
}
```

搭配仓库内置技能文件 [`skills/lydite-memory/SKILL.md`](skills/lydite-memory/SKILL.md)，Agent 会在执行复杂操作前主动检索已验证流程，并在阶段任务收尾时自动提议绑定代码锚点的记忆草稿。

</details>

## 核心原理：如何阻断记忆洗白与代码漂移？

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.svg" />
    <img alt="Lydite 试金石架构对照图" src="docs/assets/architecture-light.svg" width="100%" />
  </picture>
</p>

| 核心支柱 | Lydite 内核机制 |
| --- | --- |
| **1. 认知来源分级钳位** | 将 **6 类结构化记忆**（`state`、`decision`、`fact`、`preference`、`todo`、`procedure`）与 **4 级来源**（`user_stated` > `tool_verified` > `agent_inferred` > `external_doc`）严格绑定。MCP 严禁伪造 `user_stated` 或越权自批；派生条目（`derived_from`）可信度自动向下钳位至最弱父节点。 |
| **2. 草稿审核与永久墓碑** | 写入前先脱敏，再计算确定性 ID。用 `lyd review -i` 审阅草稿。自动通过仅限可精确核对的配置标量。被拒条目的 ID 保留在墓碑中。 |
| **3. 三轴接地失效检测** | 同时校验双时态窗口（`valid_from`、`valid_until`、`event_time`、`--as-of`）、换行归一化仓库文件哈希（`file_blob` / `path_exists`）、AGM 显式撤回（`retracts`）及 `depends_on` 环安全级联。源码一旦重构，旧结论实时停止注入。 |
| **4. 双层按需召回与技能沉淀** | 启动简报上限为 6,000 个字符。深层检索融合 5 列 FTS5 `trigram` + BM25 + 可选本地向量 RRF、1-hop 图与低频标签扩展、意图自适应证据裁剪，并支持 `lyd export-skill` 将高价值流程一键导出为标准 `SKILL.md`。 |

## 日常三步工作流

1. **在 Agent 中正常编码协作** — 开场自动加载已确认上下文；遇到排障结论或架构决策时，Agent 通过 MCP 提议带文件锚点的 `draft`。
2. **审核草稿** — 用 `lyd review -i` 确认、拒绝或复核锚点。用 `lyd review --project <id> --auto-verify` 预览符合条件的配置事实。
3. **周期巡检保鲜（`lyd maintain`）** — 脱敏消费 `SessionEnd` 队列、扫描代码重构导致的过期锚点并同步本地语义向量。

## 网页对话伴侣：Lydite Capture（`browser-capture/`）

当关键方案讨论发生在网页版 **ChatGPT** 或 **Claude** 时，可使用 [`browser-capture/`](browser-capture/README.md) 下零第三方依赖的 Manifest V3 浏览器插件导出本地 `.zip`，再一行命令脱敏入库：

```bash
lyd import-chat ~/Downloads/lydite-chatgpt-20261205T000000Z.zip --project my-repo
```

## CLI 命令与 MCP 工具速查

<details>
<summary><strong>展开完整 <code>lyd</code> CLI 子命令参考表</strong></summary>

<br />

| 分组 | 命令 | 说明 |
| --- | --- | --- |
| **接入与自检** | `lyd init [--setup all]` | 初始化 `$LYDITE_HOME`、注册规范化 Git 仓库根路径（自动识别 worktree），可选一键配置宿主。 |
| | `lyd setup [target] [--run] [--uninstall]` | 预览 diff 或原子写入/卸载 `claude-code`、`codex`、`all` 宿主配置（自动留存 `*.bak`）。 |
| | `lyd doctor [--ping]` | 检查 SQLite FTS5 `trigram`、当前目录仓库映射、宿主挂载状态与向量服务连通性。 |
| | `lyd config embed` | 保存或清除本地/自有 HTTP 向量端点配置（支持 Ollama `/api/embed` 与 OpenAI `/v1/embeddings`）。 |
| **日常闭环** | `lyd status` | 只读查看各状态条目数、队列长度、已捕获会话数与数据库体积。 |
| | `lyd review [-i \| --auto-verify]` | 单键交互审阅、快照批量操作（`--confirm`/`--reject`/`--revalidate`/`--edit`）或精确核对配置值。 |
| | `lyd fold checkpoint` / `lyd fold frame` | 保存进度，在下一次会话读取接续帧并检查哪些失败路径值得重试。 |
| | `lyd fold resume --project NAME --view approved` | 读取[已在本地批准用于当前任务](docs/USER_GUIDE.md#approve-a-reviewed-record-for-one-task)且证据仍有效的记录。省略 `--view` 时读取草稿。 |
| | `lyd fold resume --project NAME --view approved --topic fact:ordering --compact` | [按主题恢复或核验长任务](docs/USER_GUIDE.md#recover-a-single-topic-or-continue-a-long-task)。两个选项可单独使用。压缩只影响本次读取，保留磁盘上的完整历史。 |
| | `lyd verify-skill` / `lyd compile-skill` | 为指定经历执行已声明的验证命令，汇集独立凭证编译技能。 |
| | `lyd maintain` | 消费 `SessionEnd` 队列、执行三轴锚点失效扫描、检测重复项与高频失败流程、同步向量。 |
| **检索与简报** | `lyd search "<query>"` | 词法/向量混合 + 1-hop 检索，支持 `--kind`、`--state`、`--after`、`--before`、`--as-of`、`--auto-evidence`。 |
| | `lyd show <id>` | 查看单条记忆完整血缘、`[contested]` 冲突提示、来源会话、因果边、文件锚点与反馈计数。 |
| | `lyd brief` | 输出无锁（`?mode=ro`）纯已确认 Tier-1 会话启动简报。 |
| **捕获与归档** | `lyd import-chat <file>` | 将 `Lydite Capture` `.zip` 或 `.json`/`.jsonl` 对话脱敏导入 `transcripts.db`。 |
| | `lyd export-skill <id> --out <dir>` | 将已验证 `procedure` 导出为通过防泄漏校验的标准 `SKILL.md`。 |
| | `lyd render-note <project>` | 生成无锁只读的项目 Markdown 进展视图。 |
| | `lyd export` / `lyd import` | 迁移结构化记录、折叠片段与会话隔离标识。任务批准记录、普通会话正文及运行器密钥留在本机。 |
| | `lyd gc [--run]` | 将超期非活跃条目冷归档至 `.jsonl.gz`，并在无待审草稿前提下安全清理旧会话。 |

</details>

<details>
<summary><strong>展开 MCP 工具集（<code>lyd mcp</code>）与本地验证套件</strong></summary>

<br />

**MCP 工具（`stdio` JSON-RPC 2.0）**：
- `get_briefing` — 无锁读取项目已确认 Tier-1 简报。
- `search` — 意图路由混合检索（默认开启 1-hop 扩展、自适应证据预算、低置信度受信任会话回退、时间差计算与跨会话清单聚合）。
- `recall_procedures` — 按历史效用排序并实时校验代码锚点的操作流程召回。
- `get_entry` — 读取单条记忆完整血缘、文件锚点与受控证据片段。
- `propose_entries` — 提交 `draft` 草稿或 AGM `retract` 撤回提议（强制前置脱敏、来源钳位与锚点哈希）。
- `record_outcome` — 记录已确认流程的 `used` / `helped` / `failed` 实战反馈。
- `plan_fold` — [按容量筛选观察结果](docs/USER_GUIDE.md#plan-a-fold)，只读复核旧草稿的证据，逐项说明取舍。
- `fold_context` — 保存检查点、折叠片段、候选草稿和带证据的失败记录。
- `resume_task` — [跨检查点恢复同一任务的记录](docs/USER_GUIDE.md#recover-observations-across-checkpoints)，无需提供记录编号。默认返回待复核草稿，也可显式选择本地已批准用于该任务的记录。
- `get_continuation_frame` — 返回有预算上限的接续正文，另附结构化诊断。

**运行本地全量回归与消融验证**：

```bash
python -m unittest discover -s tests -v
python eval/continuity_eval.py
python eval/ablation_runner.py --include-m4-plus
python eval/history_transfer.py diagnose
(cd benchmarks/evocodemem && python -B -m unittest discover -s tests -v)
python -B browser-capture/tests/test_extension.py
python tools/check_public_tree.py
```

</details>

## 开源协议

MIT License，详见 [LICENSE](LICENSE)。
