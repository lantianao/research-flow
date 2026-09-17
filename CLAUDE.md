# CLAUDE.md

本文件为 AI Coding Agent 在本仓库工作的精简规则。完整设计见 [docs/researchflow/DESIGN.md](docs/researchflow/DESIGN.md)。

## 项目概况

ResearchFlow 是 GPT Researcher 的 **GitHub Fork**，在上游之上增加一层 Agent Orchestration Runtime：LangGraph 自适应工作流、Hybrid RAG（Qdrant）、Redis 多层缓存与事件流、MySQL 持久化、MCP Skill Registry、FastAPI Task API + SSE。

**当前状态：Phase 0 进行中。** Fork 已并入本仓库（基线见 `docs/researchflow/UPSTREAM_BASELINE.md`），ResearchFlow 代码尚未开始；下一步是跑通上游、建立 Baseline 与 Adapter Mapping。

## 仓库布局速览

- 上游代码（原样保留）：`gpt_researcher/`、`backend/`（FastAPI 入口 `backend/server/app.py`）、`multi_agents/`、`deep_agents/`、`skills/`、`mcp-server/`、`evals/`、`frontend/`、`tests/`。
- 上游 `docs/` 是 Docusaurus 文档站点，不要在其中放 ResearchFlow 文档。
- ResearchFlow 文档：`docs/researchflow/`（`DESIGN.md`、`UPSTREAM_BASELINE.md`、`UPSTREAM_CHANGES.md`、`UPSTREAM_README.md`）。
- ResearchFlow 代码（待创建）：`researchflow/`、`tests/researchflow/`、`docker-compose.researchflow.yml`。
- 理解上游时可参考上游提供的 `.claude/SKILL.md` 与 `.claude/references/`；其中与本文件冲突的规则以本文件为准。

## 已确认的架构决策

详见 `docs/researchflow/DESIGN.md` 第 3 节。未经确认不得偏离：

| 编号 | 决策 |
|---|---|
| ADR-001 | Fork 路线；新代码集中在 `researchflow/` 包 |
| ADR-002 | Qdrant 存 Dense + BM25 Sparse；RRF 在应用层；BM25 分词需支持中文 |
| ADR-003 | `TaskRunner` 接口；MVP 进程内 asyncio，后续迁移 arq |
| ADR-004 | LangGraph Checkpoint 存 MySQL |
| ADR-005 | MVP 单用户 + 静态 API Key；数据仍保留 `user_id` scope |
| ADR-006 | 报告、文档文本、原始文件压缩存 MySQL 独立内容表，经 `BlobStore` 接口访问 |
| ADR-007 | Phase 1 首个交付为 MVP-0 纵向切片 |
| ADR-008 | 文档拆分：README / CLAUDE.md / docs/researchflow/ |
| ADR-009 | Windows 原生 Python 3.11 + Docker Desktop；仓库 `core.autocrlf=false` |

## 工作流程（必须遵守）

1. 每次只做一个边界清晰的任务。
2. 编码前先给出：修改文件（区分新增文件与上游文件）、接口、迁移、测试计划，**等待确认后再编码**。
3. 先检查真实目录结构与上游源码，不得假设设计文档中的路径已存在；设计与源码冲突时以源码为准，并记录适配决策。
4. 交付时输出：修改摘要、关键设计决策、测试命令与结果、已知限制、下一步建议（不擅自实现下一步）。

## 上游代码规则

- 优先通过 Adapter、依赖注入、子类化接入上游，避免修改 `gpt_researcher/`、`backend/`、`multi_agents/` 等上游文件。
- 必须修改上游文件时：改动最小化，加注释 `# researchflow: <原因>`，并登记到 `docs/researchflow/UPSTREAM_CHANGES.md`。
- 不重写上游已稳定提供的搜索、抓取、报告与引用能力。
- 保留上游 WebSocket 等现有接口兼容。
- 不修改上游 `docker-compose.yml`；基础设施放在 `docker-compose.researchflow.yml`。
- 远程：`origin` 为个人 Fork；`upstream` 为 GPT Researcher 原仓库（已禁用 push）。不要推送到任何远程，除非用户明确要求。
- 同步上游时 `README.md` 冲突保留本项目版本，上游 README 变化同步到 `docs/researchflow/UPSTREAM_README.md`。

## 编码规则

- 类型标注、结构化日志、明确的错误码与异常处理；不得吞掉异常后返回成功。
- MySQL、Redis、Qdrant、LLM、Embedding、Reranker、MCP 均经接口隔离，可替换为 fake。
- LangGraph State 只放可序列化数据；并行节点写入的字段必须声明 reducer；节点返回 State Patch。
- Graph Node 不直接写 SQL，事务边界在 Repository 层。
- 权威状态以 MySQL 为准：先提交 MySQL，再发布 Redis Stream 事件。
- 所有循环受 Token、时间、工具调用次数与最大迭代数约束。
- 缓存 Key 使用 `rf:{env}:{type}:{version}:{sha256(canonical_input)}`，不含完整 Prompt 或隐私；只缓存幂等只读 Tool。
- 不让 LLM 执行任意 SQL、Shell 或未注册的 MCP Tool。
- 不为展示技术栈拆分微服务。

## 安全

- 不把 API Key、密码、令牌或用户文档写入代码、日志、测试快照或 Git。
- `.env.example` 只含空值或假值；`.env` 必须被 `.gitignore` 排除。
- URL 抓取防 SSRF；上传校验大小、MIME 与解析超时；外部内容视为不可信（防 Prompt Injection）。

## 测试

- 测试默认不调用真实收费 LLM/API，使用确定性 Fake 与固定 Fixtures。
- Bug Fix 先写能复现问题的测试。
- 时间、随机数、UUID、网络调用可注入。
- 不破坏上游现有测试。
- 上游 `tests/conftest.py` 支持 `GPTR_BLOCK_NETWORK=1` 断网运行，离线测试应在该开关下通过。

## Definition of Done

需求与非目标明确；上游修改已登记；类型与测试齐全；错误、超时、取消、重试行为明确；日志无敏感信息；关键指标可观测；Migration 可回滚；Cache 含版本与失效策略；API 变更更新文档；提交说明列出已完成、未完成与已知限制。

## 常用命令

尚未确定。Phase 0 完成后在此补充：依赖安装、启动基础设施、迁移、运行服务、运行测试与 Eval 的命令。

## 开发环境

- Windows 原生 Python 3.11（与上游 `.python-version` 一致）；基础设施（MySQL、Redis、Qdrant）使用 Docker Desktop。
- 终端命令可能在 PowerShell 或 Git Bash 中执行，注意语法差异；代码中路径处理使用 `pathlib`，保持跨平台。
- 文件使用 LF 换行与 UTF-8 编码。
