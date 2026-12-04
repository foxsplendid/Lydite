# Lydite

[![CI](https://github.com/foxsplendid/Lydite/actions/workflows/ci.yml/badge.svg)](https://github.com/foxsplendid/Lydite/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

[English README](README.md) · [使用指南](docs/USER_GUIDE.md) · [架构概览](docs/OVERVIEW.md) · [隐私与安全](docs/PRIVACY.md)

**Lydite**（源自地质学与冶金史中的黑色硅质**试金石** *Lydian stone*——古人将待测金属在石面上划出条痕，一眼辨别真金与掺假“愚人金”）是一个本地优先、带代码锚点验真的多 Agent 共享记忆内核与 MCP 服务端，面向 Claude Code、Codex CLI 及标准 MCP 宿主设计。

不同于让后台模型把未经核实的猜测或外部提示注入静默合并进长期记忆（“记忆洗白 / Memory Laundering”），Lydite 将 **6 类结构化记忆**（`state`、`decision`、`fact`、`preference`、`todo`、`procedure`）与 **4 级认知来源**（`user_stated`、`tool_verified`、`agent_inferred`、`external_doc`）严格绑定，结合仓库文件锚点与双时态有效期校验，确保注入新会话的永远是已确认、未随代码重构而过期的真实上下文。

![Lydite 试金石记忆闭环](docs/assets/lydite-loop.svg)

## 解决什么核心痛点

跨会话、多 Agent 长期开发时，常规记忆层容易在三个地方失守：

- **记忆洗白（Memory Laundering）**：外部网页/文档片段（`external_doc`）或模型推测摘要被写回记忆库，下一轮对话摇身变成“用户确认过的项目规范”。
- **代码静默漂移（Code Drift）**：源码已经重构或删除，依赖旧实现的配置结论与排障步骤仍留在活跃记忆里误导新会话。
- **启动上下文膨胀**：无差别塞入长对话记录，挤占上下文窗口并拉低推理精度。

Lydite 采用**零第三方 Python 运行时依赖**实现（仅需 Python `>= 3.11` 标准库 + SQLite `>= 3.34` FTS5 `trigram`），所有数据默认存放在本地 `$LYDITE_HOME`（macOS/Linux 为 `~/.local/share/lydite`，Windows 为 `%LOCALAPPDATA%\Lydite`）。

## 核心能力

| 模块 | 核心机制与入口 |
| --- | --- |
| **试金石防洗白准入** | 入库与哈希前先做凭据/PII 脱敏；MCP `propose_entries` 强制进入 `draft`、禁止伪造 `user_stated`、`derived_from` 来源等级自动向下钳位、支持 4 重门禁 `--auto-verify` 校验代码锚点，并永久保留 `rejected` 墓碑防复活。 |
| **三轴接地失效检测** | 双时态与事件时间窗（`valid_from` / `valid_until` / `event_time` + `--as-of`）、纯 Python 换行归一化文件 Blob 锚点、AGM 显式撤回（`retracts`）以及 `depends_on` 环安全级联降级。 |
| **双层无锁召回** | Tier 1 通过 SQLite `?mode=ro` 在 `SessionStart` 秒级注入稳定前缀的已确认简报（`lyd brief`，`<= 6,000` 字符）；Tier 2 通过 `lyd mcp` 按需提供意图路由混合检索 `search`、效用排序 `recall_procedures`、`get_entry`、`propose_entries` 与 `record_outcome`。 |
| **技能沉淀与干净退出** | `lyd export-skill` 将已验证 `procedure` 导出为标准 `SKILL.md`；`lyd import-chat` 一键导入网页端对话压缩包；支持无损 JSONL 导出/导入与带草稿保护的 `.jsonl.gz` 冷归档（`lyd gc`）。 |

## 30 秒快速上手

使用 `uv` 全局安装（或在 Python `>= 3.11` 虚拟环境中 `pip install -e .`）：

```bash
uv tool install .
# 或在虚拟环境内安装：
python3 -m venv .venv && ./.venv/bin/pip install -e .
```

在代码仓根目录一行命令完成初始化与 Claude Code / Codex 自动挂载（默认先预览 diff，写入时自动生成 `*.bak` 备份）：

```bash
lyd setup all          # 干跑预览即将写入宿主配置的 diff
lyd init --setup all   # 初始化记忆库、登记当前仓库并自动挂载 MCP 与 Hook
lyd doctor             # 自检 SQLite trigram、仓库映射、宿主挂载与向量插件状态
```

### 日常三步闭环

1. **正常使用 `claude` 或 `codex`**：会话启动自动注入已确认简报，会话中由 Agent 按需检索并提议带文件锚点的 `draft`。
2. **`lyd review -i`**：单键交互式终端审阅（`y` 确认 / `n` 拒绝 / `v` 重新校验漂移锚点 / `s` 跳过 / `q` 退出），或运行 `lyd review --project <id> --auto-verify --run` 自动放行通过物理锚点校验的客观条目。
3. **`lyd maintain`**：将 `SessionEnd` 队列消费进脱敏 `transcripts.db`、扫描代码锚点漂移并同步可选本地语义向量。

## `lyd` 命令速览

| 分组 | 子命令 |
| --- | --- |
| **接入与自检** | `lyd init`、`lyd setup`、`lyd doctor`、`lyd config embed` |
| **日常工作流** | `lyd status`、`lyd review`（支持 `-i` 单键交互与 `--auto-verify`）、`lyd maintain` |
| **检索与简报** | `lyd search`、`lyd show`、`lyd brief` |
| **会话捕获与网页导入** | `lyd import-chat`、`lyd capture`、`lyd sessions` |
| **技能、视图与归档** | `lyd export-skill`、`lyd render-note`、`lyd gc`、`lyd export`、`lyd import`、`lyd mcp` |

## 可选浏览器对话捕获插件（`browser-capture/`）

当重要方案讨论发生在网页版 ChatGPT 或 Claude 时，可使用 [`browser-capture/`](browser-capture/README.md) 下的零第三方依赖 Manifest V3 浏览器插件（**Lydite Capture**）将对话导出为本地 `.zip`，再一行命令脱敏导入 Lydite 会话兜底库：

```bash
lyd import-chat ~/Downloads/lydite-chatgpt-20261205T000000Z.zip --project my-repo
```

## 本地验证与基准评测

```bash
python -m unittest discover -s tests -v
python eval/continuity_eval.py
python eval/ablation_runner.py --include-m4-plus
python -B browser-capture/tests/test_extension.py
python tools/check_public_tree.py
```

## 开源协议

MIT License，详见 [LICENSE](LICENSE)。
