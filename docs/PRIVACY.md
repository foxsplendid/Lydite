# Lydite 隐私与数据安全说明

> 本地用户数据主权优先于一切便利性设计。

## 1. 核心原则

- **零云端遥测**：`lydite` Python 包不包含任何遥测、统计上报或第三方云服务调用。仅当用户主动运行 `lyd config embed` 配置本地或自有向量端点时，才会向该指定 URL 发送嵌入请求。
- **读写权限隔离**：只读命令（`lyd brief`、`lyd status`、`lyd search`、`lyd show`、`lyd doctor`、`lyd render-note` 及 MCP 读取工具）均以 SQLite `?mode=ro` 打开数据库，不创建写锁或临时状态。
- **宿主配置显式可控**：`lyd setup` 默认干跑展示完整 unified diff；仅在传入 `--run`（或 `lyd init --setup`）时才原子更新宿主配置并自动保留 `*.bak` 备份，且支持 `--uninstall` 无损移除。
- **MCP 最小权限边界**：Agent 通过 MCP 只能读取已授权上下文、提交 `draft` 提议或记录已确认 `procedure` 的执行结果，无法确认、拒绝、覆盖条目或伪造 `user_stated` 来源。

## 2. 脱敏与存储边界

- **前置脱敏（`lydite/redact.py`）**：在计算条目确定性哈希 ID 及写入 `entries.db` / `transcripts.db` 之前，自动擦除常见私钥块、OpenAI/Anthropic/Google/AWS/GitHub/Slack 令牌、JWT、Bearer 凭据、URL 账密、邮箱、IPv4 与用户主目录名。
- **规则局限提示**：正则脱敏属于高置信度安全网，无法保证覆盖所有自定义或新型密钥格式。对外分享 `lyd export`、`lyd render-note` 或 `lyd export-skill` 产物前，请务必人工审阅。
- **`Lydite Capture` 浏览器扩展（`browser-capture/`）**：独立、可选的纯前端导出工具，仅在用户手动点击弹窗导出按钮时通过当前已登录同源页面生成本地 `.zip`，详见 [`browser-capture/PRIVACY.md`](../browser-capture/PRIVACY.md)。

## 3. 公开源码树门禁（`tools/check_public_tree.py`）

仓库内置自动化洁净门禁（在本地与 CI 中强制执行），拒绝任何 `.db`、`.jsonl`、`.zip`、运行队列目录（`queue/`、`archives/`）、私钥凭据文件、本机开发路径及非示例邮箱进入公开代码树。
