# ResearchFlow 设计文档：基于 GPT Researcher 的 Agentic Research Platform

> 本文档是面向本地 AI Coding Agent 与开发者的项目设计与实施契约，**不代表功能已经实现**。
>
> 基础项目：[GPT Researcher](https://github.com/assafelovic/gpt-researcher)  
> 设计基线：2026-09-16；上游基线 commit 见 [UPSTREAM_BASELINE.md](UPSTREAM_BASELINE.md)  
> 项目类型：GitHub Fork（[lantianao/research-flow](https://github.com/lantianao/research-flow)）后的增量式二次开发  
> 核心方向：LangGraph 工作流、Agent/LLM Cache、Hybrid RAG、MCP/Skill 编排、MySQL、Redis、Qdrant、FastAPI、SSE
>
> 文档分工：[README.md](../../README.md) 面向人的项目简介；[CLAUDE.md](../../CLAUDE.md) 面向 AI Coding Agent 的精简工作规则；本文件为完整设计。

## 目录

1. 项目定位
2. 给 AI Coding Agent 的首要指令
3. 架构决策记录（ADR）
4. Fork 与上游同步策略
5. 上游能力与新增边界
6. 目标架构
7. 建议目录结构
8. 统一 LangGraph State
9. Adaptive Workflow Router
10. 三类工作流
11. Skill 与 MCP 编排
12. Hybrid RAG
13. Redis 多层缓存
14. MySQL、Redis 与 Qdrant 职责
15. 任务执行模型
16. API 设计
17. 可靠性策略
18. 安全要求
19. Observability 与 Eval
20. 配置示例
21. 本地开发
22. 分阶段实施路线
23. 测试策略
24. Definition of Done
25. AI Coding 单任务模板
26. MVP 范围
27. 项目成功标准
28. 参考资料
29. 可选增强（主要功能完成后）

## 1. 项目定位

ResearchFlow 是基于 GPT Researcher 二次开发的智能研究平台。它保留上游项目的 Web Research、Local Research、报告生成、引用追踪、MCP Client 和多 Agent 能力，并在其上增加一层可路由、可持久化、可观测的 Agent Orchestration Runtime。

本项目不是简单部署 GPT Researcher，也不是重新实现一个通用聊天机器人。项目目标是把 Deep Research 场景改造成一个更接近生产系统的 AI Agent 后端：

- 根据任务复杂度，在 ReAct、Plan-and-Execute、Plan-and-Execute + Reflection 之间自动选择工作流；
- 通过 Hybrid RAG 同时检索 Web 信息与用户本地知识库；
- 通过 MCP 和 Skill Registry 动态发现、筛选并编排工具；
- 使用 Redis 实现多层缓存、运行事件、取消信号与限流；
- 使用 MySQL 保存任务、运行、步骤、工具调用、文档、报告与 LangGraph Checkpoint 等持久数据；
- 使用 Qdrant 保存 Dense 与 Sparse（BM25）索引；
- 使用 FastAPI 提供异步任务 API，并通过 SSE 推送可恢复的执行事件；
- 对延迟、Token、缓存命中率、工具成功率、检索质量和引用完整性进行观测与评估。

## 2. 给 AI Coding Agent 的首要指令

在修改代码前，必须执行以下步骤：

1. 阅读上游 README（已移至 `docs/researchflow/UPSTREAM_README.md`）、上游 Agent 参考资料 `.claude/SKILL.md` 与 `.claude/references/`、依赖文件和现有测试。
2. 检查当前分支的真实目录结构，不得假设本文中的建议路径已经存在。
3. 优先复用上游 `gpt_researcher/` 中的 researcher、retriever、MCP、skills、context、memory 和 report generation 能力。
4. 检查 `multi_agents/` 中现有 LangGraph 实现，提取可复用节点；不要并行维护两套含义相同的状态模型。
5. 检查 `backend/` 中现有 FastAPI、WebSocket 和报告接口；新增 SSE 时保持已有接口兼容。
6. 每次只完成一个边界清晰的任务，先给出修改计划、影响文件和测试方案，**等待确认后**再开始编码。
7. 新功能必须包含类型标注、结构化日志、异常处理和测试；不得只提交 happy-path demo。
8. 数据库、Redis、Qdrant、LLM、Embedding、Reranker 和 MCP Server 必须通过接口隔离，测试时允许替换为 fake/mock。
9. 不得把 API Key、数据库密码、访问令牌或用户原始文档写入代码、日志、测试快照或 Git。
10. 如本文规划与当前上游源码冲突，以当前源码为事实依据，并在提交说明中记录适配决策；影响架构的冲突需更新第 3 节 ADR。
11. 修改上游文件时遵守第 4 节的侵入式修改规则。

### 明确禁止的实现方式

- 不要重写 GPT Researcher 已经稳定提供的搜索、抓取、报告与引用能力。
- 不要把三种工作流写成三个互不相干的 Demo。
- 不要用一个超大函数同时完成路由、规划、检索、工具执行和报告生成。
- 不要把完整自然语言 Prompt 直接作为 Redis Key。
- 不要缓存带副作用的工具调用结果，也不要对所有数据使用同一 TTL。
- 不要用 Redis 代替 MySQL 保存必须长期存在的业务记录。
- 不要让 LLM 直接执行任意 SQL、Shell 或未注册的 MCP Tool。
- 不要吞掉异常后返回“成功”；失败必须有明确状态、错误码和事件。
- 不要为了展示技术栈过早拆分微服务。第一阶段使用模块化单体，只有 Embedding/Rerank 出现独立扩缩容需求时再考虑服务化。
- 不要在未记录的情况下修改上游文件。

## 3. 架构决策记录（ADR）

以下决策已于 2026-09-16 确认。变更任何一项需在此处追加新记录并注明替代的 ADR 编号，不直接删除旧记录。

| 编号 | 决策 | 状态 |
|---|---|---|
| ADR-001 | 采用 GitHub Fork 路线 | 已确认 |
| ADR-002 | Hybrid RAG 索引使用 Qdrant | 已确认 |
| ADR-003 | 任务执行：MVP 进程内执行，后续迁移 arq | 已确认 |
| ADR-004 | LangGraph Checkpoint 存 MySQL | 已确认 |
| ADR-005 | MVP 单用户 + 静态 API Key | 已确认 |
| ADR-006 | 报告与文档大对象压缩存储于 MySQL | 已确认 |
| ADR-007 | 以 MVP-0 纵向切片作为 Phase 1 首个交付 | 已确认 |
| ADR-008 | 文档拆分为 README / CLAUDE.md / docs/researchflow/ | 已确认 |
| ADR-009 | 开发环境：Windows 原生 Python + Docker Desktop | 已确认 |
| ADR-010 | ResearchFlow 入口挂载上游 FastAPI app，不修改上游 app | 已确认 |
| ADR-011 | Docker Desktop 数据盘位于 `E:\docker`，不使用 C 盘 | 已确认 |
| ADR-012 | MVP-0 技术细节与实现简化 | 已确认 |
| ADR-013 | Phase 2 编排：子问题复用上游、社区 MySQL Checkpointer、默认恢复、ReAct 工具集 | 已确认 |
| ADR-014 | Phase 3 Hybrid RAG：OpenAI embedding、自实现 BM25 分词、可选 LLM 重排、Qdrant 索引 | 已确认 |
| ADR-015 | Phase 4 缓存：三类 Cache 共用 Store、版本化 Key、single-flight、无显式失效 | 已确认 |
| ADR-016 | 项目目标与验收口径：简历导向、结构与结果正确；量化对比转为可选 | 已确认 |
| ADR-017 | Phase 5 Skill Registry：远程 GitHub MCP、两阶段选择（复用上游 selector）、只放开只读、按 Skill 审计 | 已确认 |

### ADR-001：Fork 路线

- **决策**：在 GitHub 上 Fork `assafelovic/gpt-researcher`，ResearchFlow 代码与上游代码位于同一仓库。新增代码集中在独立的 `researchflow/` 包中。
- **理由**：可直接调试和必要时修补上游代码；上游 `backend/`、`multi_agents/` 与新包可在同一进程内集成。
- **代价**：上游同步会产生冲突。通过第 4 节的规则将侵入式修改最小化并登记。

### ADR-002：Qdrant 作为检索索引

- **决策**：Dense 向量与 BM25 Sparse 向量均存入 Qdrant；MySQL 只保存文档、版本和 Chunk 元数据；RRF 融合在应用层实现。
- **理由**：Docker 单容器部署轻量，payload 过滤可承载 user scope 与版本过滤；应用层 RRF 可记录各路分数，便于 Eval 与解释。
- **要点**：
  - BM25 使用 Qdrant sparse vector + IDF modifier；分词器必须可配置，中文使用 jieba 等分词，不得直接使用只适用于英文的分词。
  - Collection 命名包含 embedding 模型与维度，模型变化时新建 Collection，而非原地覆盖。
  - Qdrant 不可用时，文档检索降级为不可用并在报告元数据中说明，Web Research 继续。

### ADR-003：任务执行模型

- **决策**：定义 `TaskRunner` 接口。MVP 实现 `InProcessTaskRunner`，在 API 进程内用 asyncio 执行；Phase 7 前可切换为基于 Redis 的 arq Worker，API 与 Graph 代码不需修改。
- **理由**：MVP 阶段降低部署复杂度，同时保留演进路径。
- **约束**：见第 15 节（并发上限、取消信号、孤儿 Run 回收）。MVP 期间只支持单 API 实例。

### ADR-004：MySQL Checkpointer

- **决策**：LangGraph Checkpoint 持久化到 MySQL。Phase 2 开始前先评估社区 `langgraph-checkpoint-mysql` 的成熟度与 async 驱动兼容性；不满足要求则基于 `BaseCheckpointSaver` 自行实现。
- **理由**：Checkpoint 承担失败恢复、人工审核和重放，属于持久数据，不应依赖 Redis TTL。也避免引入 Redis Stack 模块依赖。
- **要点**：Checkpoint 表结构纳入 Alembic 管理；为 `thread_id`（即 `run_id`）建立索引；定义保留策略，终态 Run 的中间 Checkpoint 可按配置清理，最终 Checkpoint 保留。

### ADR-005：单用户 + 静态 API Key

- **决策**：MVP 使用 `Authorization: Bearer <RF_API_KEY>` 认证，固定默认用户 `usr_default`。
- **理由**：多用户 JWT 不是本项目核心价值，MVP 避免分散精力。
- **要点**：
  - 所有表、缓存 Key、Qdrant payload 仍保留 `user_id` 字段，所有查询仍经过 scope 过滤，为多用户留好扩展点。
  - API Key 比较使用常量时间比较；未配置 Key 时拒绝启动（development 环境可显式关闭）。
  - 上游 WebSocket 接口保持原样，默认仅绑定本机地址，部署说明中注明风险。

### ADR-006：大对象存储于 MySQL

- **决策**：报告正文、文档解析文本、原始上传文件均压缩后存储于 MySQL 独立内容表，通过 `BlobStore` 接口访问，后续可替换为 MinIO/S3。
- **理由**：MVP 少一个基础设施组件，事务与备份统一。
- **约束**：
  - 内容表与元数据表分离（如 `report_contents`、`document_blobs`、`document_texts`），列表查询不得 JOIN 或加载内容列；
  - 使用 `LONGBLOB` + 应用层压缩（zstd 或 gzip，记录 `compression` 与 `original_size`）；
  - 上传大小由 `MAX_UPLOAD_BYTES` 限制（默认 20 MB），并与 MySQL `max_allowed_packet` 保持一致；
  - 保存内容 `sha256`，用于去重与完整性校验。

### ADR-007：MVP-0 纵向切片

- **决策**：Phase 1 首个交付为最小端到端链路：

  `POST /api/v1/tasks（MySQL 入库）→ InProcessTaskRunner → GPTResearcher Adapter → Redis Stream 事件 → SSE → GET 查询报告`

- **理由**：尽早得到可演示、可回归的主链路，之后再横向扩展 Graph、RAG、Cache。
- **范围**：不含 Router、Hybrid RAG、Cache、Skill Registry；包含 API Key 认证、Idempotency-Key、取消、错误码与基础测试。

### ADR-008：文档组织

- **决策**：`README.md` 面向人；`CLAUDE.md` 面向 AI Coding Agent（精简规则，自动加载）；ResearchFlow 的设计与上游同步文档集中在 `docs/researchflow/`。
- **位置理由**：上游 `docs/` 是 Docusaurus 文档站点（内容目录为 `docs/docs/`）。`docs/researchflow/` 不在站点内容目录中，不会被发布，也不与上游文件冲突。
- **Fork 冲突处理**：上游 README 移至 `docs/researchflow/UPSTREAM_README.md`（原样保存，其中的相对链接会失效，不做修改，以便同步时直接比对）；同步上游时 `README.md` 冲突一律保留本项目版本，并将上游 README 的变化同步到 `UPSTREAM_README.md`。
- **上游 Agent 资料**：上游没有 `CLAUDE.md`/`AGENTS.md`，但有 `.claude/SKILL.md` 与 `.claude/references/`（架构、流程、配置等参考）、`.cursorrules`。这些保持原样，作为理解上游的参考资料；ResearchFlow 规则以根目录 `CLAUDE.md` 为准。

### ADR-009：开发环境

- **决策**：仓库位于 Windows 目录 `E:\code\ResearchFlow`，Python 3.11（与上游 `.python-version` 一致）安装在 Windows 原生环境；MySQL、Redis、Qdrant 通过 Docker Desktop 运行。
- **Python 环境**：独立 conda 环境 `D:\Anoconda\envs\researchflow`（Python 3.11.16），不与其他项目共用。
- **理由**：与当前 IDE 和 AI Coding 会话保持一致，避免跨文件系统 IO 开销；独立环境避免与其他项目（如依赖 numpy 1.x 的 YOLO 环境）互相破坏。
- **约束**：
  - **任何安装、缓存、数据文件不得写入 C 盘**：conda 包缓存 `D:\Anoconda\pkgs`（安装时设置 `CONDA_PKGS_DIRS`）、pip 缓存 `D:\pip\cache`、临时目录 `D:\softlink\Temp\UserTemp`、Docker 数据见 ADR-011；
  - 安装依赖需要管理员权限（`D:\Anoconda` 对普通用户只读）；
  - 仓库级 `core.autocrlf=false`（系统级 Git 配置为 `true`），保证工作区与上游一致使用 LF；
  - 脚本、路径处理必须跨平台（使用 `pathlib`，不硬编码 `/` 或 `\`）；
  - 依赖若在 Windows 上无可用 wheel（例如部分 MySQL 异步驱动、解析库），在引入前验证，必要时选择替代库并在此记录；
  - 生产与 CI 以 Linux 容器为准，Windows 专有问题不得通过修改业务逻辑绕过。

### ADR-010：挂载上游 FastAPI app

- **决策**：新建 `researchflow/api/app.py` 作为服务入口。先注册 ResearchFlow 的 `/api/v1/*` 与 `/health/*` 路由，再将上游 `backend.server.app:app` 挂载在 `/`；ResearchFlow lifespan 内显式进入上游 app 的 lifespan。启动命令为 `uvicorn researchflow.api.app:app`。
- **理由**：上游 app 没有 `include_router` 扩展点。挂载方式无需修改上游 app 文件，上游前端、`/ws`、`/api/reports` 等接口保持可用。
- **约束**：
  - ResearchFlow 路由必须在挂载前注册，且路径不得与上游路由冲突（上游当前使用 `/`、`/api/reports*`、`/api/chat`、`/api/multi_agents`、`/report/*`、`/files/*`、`/upload/`、`/ws`、`/outputs`、`/site`、`/static`）；
  - 需有测试验证挂载后上游 HTTP 与 WebSocket 路由仍可访问；
  - 上游接口本身无认证，API Key 仅保护 `/api/v1/*`；服务监听地址的默认策略在 MVP-0 技术细节中确认。

### ADR-011：Docker 数据位置

- **决策**：Docker Desktop 的磁盘镜像（Disk image location）设为 `E:\docker`。所有镜像、容器与命名卷均存于该位置。
- **理由**：遵守不使用 C 盘的约束；使用 Docker 命名卷而非 Windows 目录绑定挂载，避免 MySQL 在绑定挂载下的性能与权限问题。
- **操作**：Docker Desktop → Settings → Resources → Advanced → Disk image location 改为 `E:\docker` 并 Apply（由开发者在 GUI 中完成）。迁移前默认位置为 `C:\Users\<user>\AppData\Local\Docker\wsl`。
- **约束**：`docker-compose.researchflow.yml` 只使用命名卷；启动基础设施前确认 Docker 数据盘已位于 `E:\docker`。

### ADR-012：MVP-0 技术细节与实现简化

**技术选择（2026-09-16 确认）**

| 项 | 选择 |
|---|---|
| 监听地址 | 默认 `RF_HOST=127.0.0.1`（上游路由无认证） |
| 凭据 | `RF_API_KEY`、`MYSQL_PASSWORD` 等只在 `.env`；未设置 `RF_API_KEY` 时拒绝启动 |
| 支持的任务 | `report_type=research_report`、`report_source=web`，其余返回 422 |
| 默认参数 | 并发 2、单任务 600 s、幂等保留 24 h、事件保留 24 h / 最多 10000 条、心跳 15 s |
| MySQL 驱动 | `aiomysql` |
| 压缩 | 标准库 `zlib`（`compression` 列记录算法） |
| SSE | `StreamingResponse` 自行实现 |
| ID | `tsk_` / `run_` / `rpt_` / `req_` + uuid4 hex |
| 事件 | 新增 `research.progress`（上游日志，消息截断至 500 字符） |
| 基础设施 | `mysql:8.4`、`redis:7.4`，端口仅绑定 127.0.0.1，命名卷 |
| 依赖 | `requirements-researchflow.txt`；`.env.example` 追加 ResearchFlow 分节 |
| tiktoken | `CUSTOM_TIKTOKEN_CACHE_DIR=D:\cache\tiktoken`（litellm 会在 import 时覆盖 `TIKTOKEN_CACHE_DIR`，只有该变量有效） |
| 测试 | 单元：SQLite + fakeredis + Fake Adapter；集成：`RF_INTEGRATION=1` + Docker MySQL/Redis |

**相对本文其他章节的实现简化（MVP-0 范围内有效，后续阶段再补齐）**

- 取消（§15.3）：仅进程内 `asyncio.Task.cancel()` + MySQL 状态更新，未设置 Redis 取消键（迁移 arq 时补）。
- 幂等（§16.2）：并发重复请求依赖 `(user_id, idempotency_key)` 唯一索引，冲突后回读首个请求，不返回 409。过期 Key 在复用时释放。
- 事件流（§16.4）：SSE 以 0.5 s 间隔非阻塞 `XREAD` 轮询；保留通过 `XADD MAXLEN ~` + 每次写入刷新 Key 过期时间实现（滑动 24 h），未使用 `MINID`；MySQL 状态检查在每个心跳周期进行，Redis 不可用时退化为快照 + 由 MySQL 合成终态事件。
- 数据模型（§14.1）：MVP-0 只建 `tasks`、`agent_runs`、`reports`、`report_contents`；任务状态只存于 `agent_runs.status`（一个任务一次运行）。`run_steps`、`tool_calls` 等在 Phase 1b 之后引入。
- 优雅关闭：取消运行中任务并标记 `failed(SHUTDOWN)`，不等待任务自然完成。

### ADR-013：Phase 2 编排决策

**决策（2026-09-19 确认）**

| 项 | 决定 |
|---|---|
| Plan-and-Execute 执行单元 | 每个子问题一次完整上游研究（`GPTResearcher(report_type="subtopic_report", parent_query=...)`），复用 MVP-0 的 `GPTResearcherAdapter`；默认最多 3 个子问题 |
| Checkpointer | 社区 `langgraph-checkpoint-mysql` 的 `AIOMySQLSaver` |
| 重启恢复 | 默认从 Checkpoint 续跑（`RESUME_ORPHAN_RUNS=true`），每个 run 最多 `MAX_RESUMES=1` 次，其余标记 `ORPHANED` |
| ReAct 工具 | `web_search`（上游 `quick_search`）与 `fetch_page`（上游 `scrape_urls` + `validate_url`），均为只读幂等 |
| 持久化模式 | LangGraph `durability="sync"`：每个任务完成即落盘，避免进程被杀时丢失已完成子问题 |
| 时间精度 | 所有 DateTime 列在 MySQL 上为 `DATETIME(6)`（迁移 0003）。MySQL 默认的秒级精度会截断时间戳并打乱同秒内步骤的排序 |
| 排序规则 | MySQL 必须使用 `utf8mb4_0900_ai_ci`（compose 显式声明）。Checkpointer 的 SQL 把 `json_extract()` 的结果与字符列比较，而 JSON 函数固定返回该排序规则，其他值会触发错误 1267 |
| 集成测试隔离 | 集成测试每次自建一次性数据库并删除，排序规则从 compose 文件解析，确保测试环境与部署环境一致 |

**状态模型**：新建 `researchflow/orchestration/state.py:ResearchState`，不复用 `multi_agents/memory/research.py:ResearchState`——后者面向报告排版（title/headers/introduction），与编排语义不同，并存会违反"不维护两套同义模型"的规则。并行写入字段（`step_results`、`tool_results`、`source_urls`、`errors`、`tool_call_count`）均声明 reducer。

**偏离与限制**

- **偏离 ADR-004**：Checkpoint 表由库的 `setup()` 创建，不纳入 Alembic。Alembic 只管理 ResearchFlow 自身的表；重建环境时 `setup()` 幂等执行。
- **恢复是 at-least-once**：进程在一个超步中途被杀时，该超步内已完成但未落盘的子问题可能重跑；已完成的超步（如 planner）不会重跑。因此工具与子问题研究必须保持只读幂等。
- **Replanner 最多触发一次**，且仅在"全部子问题失败且无任何成功证据"时触发。
- **全部子问题失败视为运行失败**（`RESEARCH_FAILED`），不返回空报告；部分失败则输出 partial 报告。

### ADR-014：Phase 3 Hybrid RAG 决策

**决策（2026-10-16 确认）**

| 项 | 决定 |
|---|---|
| Embedding | `openai:text-embedding-3-small`（1536 维），复用上游 `gpt_researcher/memory/embeddings.py:Memory` 的 provider 体系 |
| BM25 稀疏向量 | 自实现分词（latin 正则 + jieba）与 TF，IDF 由 Qdrant 的 `modifier=idf` 计算；`TOKENIZER_VERSION` 写入每个文档版本 |
| Reranker | 默认 `none`（RRF 顺序）；`RERANKER=llm` 启用 LLM 批量打分，模型失败即降级为 RRF 顺序 |
| 向量库 | Qdrant，compose 镜像与 `qdrant-client` 版本必须同步（客户端拒绝次版本差 >1） |
| Collection 命名 | `rf_{env}_{model}_{dim}`：换模型或维度自然得到新索引，不污染旧数据 |
| 接入方式 | 上游 `report_source="langchain_vectorstore"`（仅本地）或 `"hybrid"`（本地+Web），`vector_store` 传 `HybridVectorStore`；上游负责子查询、压缩与引用 |
| ReAct 工具 | 增加 `local_search`，与 `web_search`、`fetch_page` 共用守卫与 `tool_calls` 审计（修订 ADR-013 的"两工具"表述） |
| 文本解析 | txt/md/markdown 在进程内解码；pdf/docx/csv/html 走上游 loader |

**偏离与限制**

- **不走上游的 Markdown loader**：`UnstructuredMarkdownLoader` 会下载 NLTK 数据（断网即失败），且剥离 `#` 标记导致标题层级丢失。Markdown 与 txt 直接按 UTF-8 解码（非法字节以替换字符处理）。
- **Embedding 维度**：`researchflow/api/app.py:EMBEDDING_DIMS` 目前只登记了 `text-embedding-3-small/large`；换用未登记模型时需补表或先探测维度。
- **Chunk 正文存于 Qdrant payload**，MySQL 只存 chunk 元数据与整篇解析文本（`document_texts`），索引可从 MySQL 重建。
- **删除是软删除**：`documents.status=deleted` 且 Qdrant 点位立即删除；`document_blobs`/`document_texts` 仍保留，便于审计与重建。
- **检索缓存不在本阶段**（Phase 4）；每次检索都会实际调用 embedding 与 Qdrant。
- **单用户**：所有检索按 `user_id` 过滤（已生效），但仍只有 `usr_default` 一个用户（ADR-005）。
- **评测尚未进行**：Phase 3 的"混合优于 Dense-only"结论需要评测集，见下一阶段待办。

### ADR-015：Phase 4 缓存决策

**决策（2026-10-18 确认）**

| 项 | 决定 |
|---|---|
| 缓存层次 | Exact LLM Cache、Tool Cache、Retrieval Cache 三类，共用一个 `CacheStore`（同一 Redis 连接与同一套指标） |
| Key | `rf:{env}:{type}:{version}:{sha256(canonical_json)}`；canonical JSON 按键排序，只含影响结果的字段，**不含完整 Prompt、文档正文或凭据** |
| TTL | LLM 1 h、Tool 10 min、Retrieval 15 min，均带 ±10% 抖动；空结果/失败用 60 s 短 TTL 防穿透 |
| 防击穿 | Redis `SET NX` 短锁实现 single-flight，未抢到锁者最多等 5 s 复用结果，超时则自行计算 |
| 失效 | 不做显式清理：Retrieval Key 含 active 版本 id 与全部检索参数，文档重建索引或参数变更自然换 Key |
| 不缓存的内容 | 工具的 `failed`/`rejected` 结果（多为瞬时故障或守卫判定，必须重新评估并留审计）；Semantic Cache 不在本阶段 |
| 降级 | Redis 读写失败一律记 `error` 指标并直连下游，业务不受影响 |
| 可观测 | 进程内计数 hit/miss/bypass/error，`GET /api/v1/cache/stats` 返回计数与命中率 |

**偏离与限制**

- **Semantic Cache 未实现**（DESIGN §13.2 列为 MVP 后增强）：研究类回答的时效性要求高，近似命中风险大于收益。
- **指标是进程内计数**，重启清零、多实例不聚合；接入 Prometheus 属于 Phase 6 可观测性范围。
- **LLM Cache 的模型身份来自启动时的 `FAST_LLM` 环境变量**；运行中切换模型需重启才会换 Key。
- **只缓存结构化（JSON）LLM 调用**，上游内部的报告撰写等调用不在本层（它们走上游自己的流程，缓存需侵入上游，违反 ADR-001）。
- **Tool Cache 的 `local_search` 按 user 分键**，为多用户留好隔离；其余工具与用户无关。

### ADR-016：项目目标与验收口径

- **决策**：本项目的目标是**可在简历上呈现、覆盖多个技术栈的 Agent 项目**，验收以**项目结构正确**（分层清晰、接口隔离、执行可审计）与**结果正确**（自动化测试通过、端到端链路可跑通）为准，**不以"优于某个基线"的量化证明为目标**。
- **理由**：用户于 2026-10-18 明确："目标不是证明我们的架构最优……只需要保证项目结构、结果的正确性即可。"
- **影响**：
  - 修订 §22 Phase 3 完成标准与 §24 第 2 条（原文要求混合检索在固定评测集上优于 Dense-only）；
  - 检索标注集与量化对比、以及其它基准测量，移入第 29 节「可选增强」，仅在主要功能完成后、或用户要求时进行；
  - 取舍原则：优先"再覆盖一个技术栈"，而非"把已实现部分调到最优"；基准与评测只在成本极低时顺带做。
- **不影响**：正确性相关的要求一律保留——错误码与降级行为、超时与取消、迁移可回滚、权限与 scope 隔离、审计记录、测试不得调用付费 API。

### ADR-017：Phase 5 MCP Skill Registry 决策

**决策（2026-10-23 确认）**

| 项 | 决定 |
|---|---|
| GitHub MCP 接入 | 官方托管远程 HTTP（`GITHUB_MCP_URL`，默认 `https://api.githubcopilot.com/mcp/`），PAT 经 `connection_headers` 的 Bearer 传入；不拉镜像、不起本地进程 |
| 第一阶段（选 Skill） | 规则/标签优先（仓库、源码、提交 → `github_research`；我的文档、知识库 → `local_knowledge`；`sources` 含 `local` 视为显式要求），判不了用结构化 LLM 选，失败降级为 `web_research`；上限 `MAX_SKILLS` |
| 第二阶段（选 Tool） | **复用上游 `MCPToolSelector`**，仅当 MCP 工具数超过 `MCP_MAX_TOOLS` 时触发；其自带关键词兜底 |
| 使用范围 | **只给 ReAct**。Plan-and-Execute 的子问题仍交上游研究，不经 Skill 层 |
| 权限 | 只允许 `risk_level` 为 `safe` 或 `read_only_sensitive`；`write`/`dangerous` 一律拒绝 |
| MCP 工具白名单 | MCP 类 Manifest **必须**声明 `allowed_tools`（缺失即拒绝加载）；运行时发现结果与白名单取交集后才进注册表，未列入者按 `UNKNOWN_TOOL` 拒绝并入审计。默认拒绝，而非按 `side_effect` 推断——实测官方 GitHub MCP 暴露 46 个工具，其中 20 个是写操作，且 `issue_write`、`pull_request_review_write`、`sub_issue_write` 无法靠命名前缀识别 |
| 限流 | 每 Skill 每分钟计数（Redis `INCR` + 120 s 过期）；Redis 故障时放行并记 warning |
| 审计 | `tool_calls` 增 `skill` 列；**三类拒绝（未注册工具、Skill 未选中/禁用/越权、限流）同样写入审计**，status 为 `rejected` |

**复用边界**

| 能力 | 归属 |
|---|---|
| MCP 连接、传输、凭据传递、工具发现 | 上游 `gpt_researcher/mcp/client.py:MCPClientManager` |
| 在候选工具中选具体 Tool | 上游 `gpt_researcher/mcp/tool_selector.py:MCPToolSelector` |
| 绑定工具并自跑调用循环 | **不用** 上游 `MCPResearchSkill`：它会绕过本项目的守卫、预算与审计 |
| Manifest、权限分级、限流、按 Skill 审计、第一阶段筛选 | 本项目新增（上游无此层） |

**偏离与限制**

- **Plan-and-Execute 不经 Skill 层**：其工具调用由上游自行完成，不受本项目的权限、限流与审计覆盖。需要时应通过上游的 `mcp_configs` + `RETRIEVER=mcp` 另行开启，并在文档中标明该路径不受治理。
- **MCP 工具 Schema 不落库**：仅运行时发现并缓存在进程内；重启后重新发现。`skills` 表只存 Manifest 与启用开关。
- **白名单需人工维护**：上游 MCP Server 新增只读工具后不会自动可用，需评估后加入 `allowed_tools`。这是刻意的取舍——宁可漏用，不可误放。白名单当前覆盖 15 个（搜仓库/代码/提交/Issue/PR、读文件、看提交与分支标签发布）；刻意排除 `get_me`、`get_teams`、`get_team_members`、`list_repository_collaborators`、`search_users`（身份与组织私密信息）、`run_secret_scanning`、`ui_get`。
- **PAT 自身权限是第二道防线而非第一道**：代码层已默认拒绝写工具，但仍应签发只读 PAT。
- **PAT 只从环境变量读**，仅传给 MCP 客户端；不进日志、事件、缓存 Key 或 `tool_calls`。
- **MCP 不可用时（未配 PAT、依赖缺失、连接失败）**，`github_research` 因工具列表为空而自动不可用，其余 Skill 不受影响。
- **Manifest 校验失败只跳过该文件**，不影响其它 Skill 加载；失败会记 exception 日志。
- `skills` 表的 `enabled` 可由运维改写；Manifest 的行为定义仍以磁盘文件为准（启动时覆盖写回 `manifest` 列）。

## 4. Fork 与上游同步策略

### 4.1 仓库初始化（已于 2026-09-16 完成）

1. 已 Fork 为 [lantianao/research-flow](https://github.com/lantianao/research-flow)（创建时仅复制 `main` 分支）。
2. Fork clone 到临时目录后移入本目录；上游 `README.md` 移至 `docs/researchflow/UPSTREAM_README.md`，ResearchFlow 文档放入根目录与 `docs/researchflow/`。
3. 远程配置：
   - `origin`：`https://github.com/lantianao/research-flow.git`；
   - `upstream`：`https://github.com/assafelovic/gpt-researcher.git`，push URL 已禁用，防止误推送；上游 tags 通过 `git fetch upstream --tags` 获取。
4. 基线 commit、日期和上游版本号记录在 `docs/researchflow/UPSTREAM_BASELINE.md`。
5. 分支：`main` 跟踪本项目稳定版本；功能开发使用 `feat/<phase>-<topic>` 短分支；上游同步使用 `sync/upstream-<date>` 分支。

### 4.2 侵入式修改规则

- 新代码放在 `researchflow/`、`tests/researchflow/` 等本项目目录中。
- 优先使用 Adapter、依赖注入、子类化或注册扩展点接入上游，而非直接修改上游文件。
- 必须修改上游文件时：
  - 修改尽量小，并在修改处附近加注释 `# researchflow: <原因>`；
  - 在 `docs/researchflow/UPSTREAM_CHANGES.md` 登记文件、原因、是否可向上游提 PR；
  - 能以通用形式贡献给上游的修改，优先考虑提 PR。

### 4.3 上游同步

- 默认每个 Phase 结束时评估一次是否同步，不追逐每个上游提交。
- 同步流程：`git fetch upstream` → 在同步分支合并 → 按 `UPSTREAM_CHANGES.md` 逐项检查冲突 → 运行 smoke tests 与相关 Eval → 更新 `UPSTREAM_BASELINE.md`。
- 保留上游 LICENSE（已核实为 Apache-2.0）与版权声明，README 中注明基于 GPT Researcher 修改。

## 5. 上游能力与新增边界

| 能力 | 上游已有基础 | 本项目处理方式 |
|---|---|---|
| Web 搜索与抓取 | 已有 | 复用，增加 Tool Cache、超时、重试与指标 |
| 本地文档研究 | 已有 | 接入统一 Hybrid RAG（Qdrant）与文档版本管理 |
| 报告生成与引用 | 已有 | 复用，增加 Reflection 与引用校验 |
| MCP Client | 已有 | 复用，增加 Skill Registry、权限和审计 |
| Skills 包 | 已有 | 建立统一 Skill Manifest 和 Router |
| LangGraph 多 Agent | `multi_agents/` 已有基础 | 抽取为统一 Orchestration 层，并补充自适应路由 |
| FastAPI / 实时通信 | 后端已有 FastAPI、WebSocket | 保持兼容，增加 REST Task API 和可恢复 SSE |
| Agent/LLM Cache | 仅有局部或进程内缓存 | 新增 Redis 多层缓存 |
| 业务持久化 | 不完整 | 新增 MySQL + SQLAlchemy 2.x + Alembic |
| 运行事件 | 现有实时日志基础 | 新增 Redis Streams 和断线续传 |
| Hybrid RAG | 需增强 | 新增 BM25 + Dense + RRF + Reranker |
| Eval/Observability | 有部分 eval 基础 | 增加运行指标、数据集与回归门禁 |

上表中“上游已有基础”一列需在 Phase 0 逐项核实并补充真实模块路径。

二次开发原则：**通过 Adapter 包装上游核心能力，通过新 Orchestration 层调用 Adapter，避免大面积侵入式修改上游代码。**

### 5.1 需在 Phase 0 重点核实的上游问题

1. **规划能力重叠**：GPTResearcher 自身会生成子查询并并行检索，本质上已是一种 Plan-and-Execute。需确定新 Planner 是替换上游子查询生成，还是在更高层编排多次 Adapter 调用。
2. **LLM 调用入口**：上游内部如何创建与调用 LLM，是否存在统一入口，能否在不修改上游的情况下接入 LLM Gateway 与 Exact Cache（例如包装统一调用函数或 LangChain 全局缓存）。
3. **取消粒度**：上游研究流程是否能响应 `asyncio.CancelledError`，取消后是否会遗留后台任务或连接。
4. **进度回调**：上游 WebSocket 日志输出机制能否被 Adapter 捕获并转换为标准事件。
5. **`multi_agents/` 状态模型**：与第 8 节 `ResearchState` 的映射关系。
6. **后端入口**：FastAPI app 位于 `backend/server/app.py`（`app = FastAPI(lifespan=lifespan)`，已初步确认）；需核实 lifespan 中的初始化逻辑，以及新增路由与 TaskRunner 生命周期的挂载方式。
7. **上游已有的相关模块**：`deep_agents/`（含 hybrid/recency 等 benchmark）、`skills/`、`mcp-server/`、`evals/` 与 Orchestration、Skill、Eval 规划的重叠程度。
8. **上游基础设施文件**：`docker-compose.yml`（现有服务：gpt-researcher、gptr-nextjs、gpt-researcher-tests、discord-bot）与 `.env.example` 的扩展方式，见第 21 节。
9. **测试基础设施**：`tests/conftest.py` 已提供 `GPTR_BLOCK_NETWORK=1` 断网开关，pytest 配置为 `asyncio_mode = "auto"`、`testpaths = ["tests"]`；确认 `tests/researchflow/` 是否被收集及 fixture 复用方式。

## 6. 目标架构

```mermaid
flowchart TB
    UI["Client / Web UI"] --> API["FastAPI Task API"]
    API --> RUNNER["TaskRunner (in-process → arq)"]
    RUNNER --> ORCH["LangGraph Orchestrator"]
    ORCH --> SKILL["Skill Router"]
    SKILL --> MCP["MCP Tools"]
    SKILL --> RAG["Hybrid RAG"]
    SKILL --> NATIVE["GPT Researcher Adapter"]
    ORCH --> LLM["LLM Gateway"]
    API --> EVENT["SSE Event Gateway"]
    ORCH --> EVENT
    ORCH --> REDIS["Redis (Cache / Streams / Cancel)"]
    ORCH --> MYSQL["MySQL (Facts / Checkpoints / Contents)"]
    RAG --> QDRANT["Qdrant (Dense + Sparse)"]
```

### 请求执行主链路

1. 客户端携带 API Key 与 `Idempotency-Key` 调用 `POST /api/v1/tasks`。
2. API 在一个事务中写入 `tasks` 与 `agent_runs`，生成 `task_id` 和 `run_id`，状态为 `queued`。
3. API 将 `run_id` 交给 `TaskRunner`，返回 `202 Accepted`。
4. Orchestrator 读取任务、预算与用户选择，决定工作流。
5. 工作流通过 Skill Router 选择 Web Search、Local RAG、MCP 或报告生成等 Skill。
6. LLM Gateway、Tool Executor 和 Retriever 在执行前分别检查对应缓存。
7. 每个节点返回 State Patch，Checkpoint 写入 MySQL，业务状态写入 MySQL，实时事件写入 Redis Stream。
8. 客户端通过 `GET /api/v1/tasks/{task_id}/events` 订阅 SSE；断线后通过 `Last-Event-ID` 恢复。
9. Writer 生成带引用的报告；Reflection（MVP 后）对覆盖度、证据与引用进行检查。
10. 系统保存最终报告、成本、延迟、评估结果与缓存统计。

## 7. 建议目录结构

以下为 Fork 仓库中新增部分的目标结构，不要求一次性全部创建。AI Coding Agent 应在确认上游结构后按里程碑增量落地；上游已有目录（`gpt_researcher/`、`backend/`、`multi_agents/` 等）保持原位。

```text
researchflow/
├── api/
│   ├── routers/              # task、document、skill、health 路由
│   ├── schemas/              # Pydantic 请求/响应/Event 模型
│   ├── auth.py               # 静态 API Key 认证
│   └── dependencies.py
├── runtime/
│   ├── runner.py             # TaskRunner 接口
│   ├── inprocess.py          # InProcessTaskRunner（MVP）
│   └── cancellation.py       # Redis 取消信号
├── orchestration/
│   ├── state.py              # 统一 ResearchState
│   ├── router.py             # workflow 选择
│   ├── budgets.py            # token/time/tool-call 预算
│   ├── checkpoint.py         # MySQL Checkpointer
│   ├── graphs/
│   │   ├── react.py
│   │   ├── plan_execute.py
│   │   └── reflective_research.py
│   └── nodes/                # planner、executor、critic、writer 等
├── adapters/
│   ├── gpt_researcher.py     # 上游 GPTResearcher Adapter
│   ├── llm.py
│   ├── embeddings.py
│   └── reranker.py
├── skills/
│   ├── registry.py
│   ├── router.py
│   ├── executor.py
│   ├── policy.py
│   └── manifests/
├── retrieval/
│   ├── ingestion/
│   ├── tokenization.py       # 多语言分词（含中文）
│   ├── qdrant_index.py       # Dense + Sparse 索引
│   ├── fusion.py             # RRF
│   ├── rerank.py
│   └── service.py
├── cache/
│   ├── keys.py
│   ├── llm_cache.py
│   ├── semantic_cache.py
│   ├── tool_cache.py
│   └── retrieval_cache.py
├── persistence/
│   ├── models/
│   ├── repositories/
│   ├── blob_store.py         # BlobStore 接口 + MySQL 压缩实现
│   ├── session.py
│   └── migrations/
├── events/
│   ├── models.py
│   ├── publisher.py
│   └── sse.py
├── observability/
│   ├── logging.py
│   ├── metrics.py
│   └── tracing.py
└── config.py

tests/researchflow/
├── unit/
├── integration/
├── contract/
└── evals/

docs/researchflow/            # 上游 docs/ 为 Docusaurus 站点，本项目文档单独成目录
├── DESIGN.md
├── UPSTREAM_README.md
├── UPSTREAM_BASELINE.md
└── UPSTREAM_CHANGES.md

docker-compose.researchflow.yml   # MySQL / Redis / Qdrant，不修改上游 docker-compose.yml
```

如果上游已有同名职责模块，应扩展或建立 Adapter，不要机械复制这套目录。测试目录位置需与上游测试配置（pytest 路径、conftest）协调后确定。

## 8. 统一 LangGraph State

三种工作流必须共享同一个核心状态模型，避免节点之间使用隐式全局变量。可能被并行节点同时更新的字段必须声明 reducer，否则 LangGraph 会在并发更新时报 `InvalidUpdateError`。

```python
from operator import add
from typing import Annotated, Literal, TypedDict

from langgraph.graph.message import add_messages

WorkflowType = Literal["react", "plan_execute", "reflective"]
RunStatus = Literal[
    "queued", "running", "succeeded", "partial", "failed", "cancelled"
]


class ResearchState(TypedDict, total=False):
    # 标识（只在初始化时写入）
    task_id: str
    run_id: str
    user_id: str
    query: str
    workflow_type: WorkflowType
    status: RunStatus

    # 规划与执行
    plan: list[dict]                                  # 仅 Planner/Replanner 整体替换
    current_step: int
    messages: Annotated[list, add_messages]
    selected_skills: list[str]
    tool_results: Annotated[list[dict], add]

    # 证据与产出
    evidence_ids: Annotated[list[str], add]           # 正文存 MySQL/Qdrant，State 只放 ID
    draft_ref: str
    final_report_ref: str
    citations: list[dict]
    critique: dict

    # 预算（并行步骤各自返回增量，由 reducer 累加）
    token_usage: Annotated[int, add]
    tool_call_count: Annotated[int, add]
    reflection_count: int
    deadline_at: float                                # Unix 时间戳（秒）
    errors: Annotated[list[dict], add]
```

State 设计要求：

- State 中只保存可序列化数据；连接池、客户端和 logger 通过依赖注入传递。
- 大型正文或原始文档存 MySQL 内容表（ADR-006），State 只保存 ID、摘要和必要上下文。
- 每个节点返回局部 State Patch，不在节点中任意修改共享对象。
- 使用加法 reducer 的计数字段，节点必须返回**增量**而不是累计值。
- Checkpoint 以 `run_id` 作为 `thread_id`，支持失败恢复、人工审核和重放。
- 每个循环必须受 Token、时间、工具调用次数和最大迭代数约束。
- 与 `multi_agents/` 现有状态模型的映射在 Phase 0 确定，不并存两套语义相同的模型。

## 9. Adaptive Workflow Router

### 路由目标

| 工作流 | 适用场景 | 典型特征 | 阶段 |
|---|---|---|---|
| ReAct | 简单事实检索、少量动态工具调用 | 低复杂度、少步骤、低风险 | MVP |
| Plan-and-Execute | 多子问题、跨来源比较、结构化研究 | 可拆分、需并行/顺序执行 | MVP |
| Reflective | 高质量报告、证据要求高、允许迭代 | 需审稿、补证据、纠正引用 | Phase 6 |

### 路由顺序

1. 用户显式指定的 `workflow_type` 优先；若指定的工作流未启用，返回 `422` 并说明可用工作流。
2. 规则路由处理明显任务，例如 `report_type=deep` 默认进入 reflective。**Reflective 未启用时降级为 plan_execute**，并在 `workflow.selected` 事件与运行记录中注明 `degraded_from`。
3. 其余任务由结构化 LLM 分类器输出工作流和置信度；置信度低于阈值时使用 plan_execute。
4. 分类器失败时降级为 Plan-and-Execute，而不是中断请求。
5. 将路由理由、分类器版本、是否降级和结果写入运行记录，便于 Eval。

可用工作流由配置 `ENABLED_WORKFLOWS` 控制。

结构化输出示例：

```json
{
  "workflow": "plan_execute",
  "confidence": 0.86,
  "reasons": ["multiple entities", "comparison requested"],
  "estimated_steps": 5
}
```

## 10. 三类工作流

### 10.1 ReAct

```mermaid
flowchart LR
    A["Agent"] -->|tool call| T["Tool Node"]
    T --> A
    A -->|final answer| E["End"]
```

节点建议：`load_context → agent → tool_guard → execute_tool → observe → agent → finalize`。

验收要求：

- 动态选择已授权 Skill/Tool；
- 工具输入通过 Pydantic/JSON Schema 校验；
- 只对可重试错误执行指数退避；
- 达到预算后必须输出 partial result 或明确失败，不得无限循环；
- 工具结果包含来源、时间和可缓存性元数据。

### 10.2 Plan-and-Execute

```mermaid
flowchart TD
    P["Planner"] --> X["Step Executor"]
    X --> C{"Plan complete?"}
    C -->|No| R["Replanner"]
    R --> X
    C -->|Yes| F["Finalizer"]
```

计划步骤至少包含：

```json
{
  "step_id": "step-2",
  "objective": "Compare the two architectures",
  "dependencies": ["step-0", "step-1"],
  "preferred_skills": ["web_research", "local_rag"],
  "success_criteria": "At least three comparable dimensions with citations",
  "status": "pending"
}
```

要求：

- 无依赖步骤允许并行执行（LangGraph `Send` 或等价机制），但必须受 `MAX_PARALLEL_STEPS` 限制；
- 并行步骤写入的字段必须有 reducer（见第 8 节）；
- Replanner 只能基于执行结果新增、删除或重排未完成步骤，已完成步骤保留审计记录；
- 与上游 GPTResearcher 子查询规划的分工按第 5.1 节核实结论执行，不重复实现。

### 10.3 Plan-and-Execute + Reflection（Phase 6）

```mermaid
flowchart TD
    R["Research"] --> W["Draft"]
    W --> C["Critic"]
    C --> Q{"Quality passed?"}
    Q -->|No| G["Gap Queries"]
    G --> R
    Q -->|Yes| F["Finalize"]
```

Critic 必须输出结构化评估，而不是泛泛地要求“改进”：

```json
{
  "passed": false,
  "scores": {
    "coverage": 0.72,
    "citation_support": 0.81,
    "source_diversity": 0.64,
    "consistency": 0.90
  },
  "gaps": ["Missing primary source for claim C4"],
  "follow_up_queries": ["official specification for ..."]
}
```

Reflection 默认最多 2 轮；达到上限后输出当前最佳结果，Run 状态为 `partial`，并在报告元数据中说明未解决缺口。

## 11. Skill 与 MCP 编排

### 11.1 概念边界

- **Tool**：单个可调用函数，如 `search_web`、`query_repository`。
- **Skill**：围绕一个能力组织的一组 Tool、使用说明、权限、预算和输出规范。
- **Workflow**：跨多个 Skill 的状态化任务执行过程。
- **MCP**：Agent 发现和调用外部 Tool 的标准协议；不是业务工作流本身。

### 11.2 Skill Manifest

每个 Skill 使用版本化 Manifest：

```yaml
name: github_research
version: 1.0.0
description: Search repositories, files, commits, and issues for technical research.
provider: mcp
server: github
tools:
  - search_repositories
  - get_file_contents
  - list_commits
permissions:
  data_access: public
  side_effect: read_only
cache:
  enabled: true
  ttl_seconds: 600
limits:
  timeout_seconds: 20
  max_retries: 2
tags: [research, source-code, primary-source]
```

### 11.3 Skill Router

Router 不应把全部工具 Schema 一次性塞进 Prompt。推荐两阶段选择：

1. 根据任务、权限和标签选出 Top-N Skills；
2. 在选中的 Skill 内选择具体 Tool。

Skill 执行前依次经过：

`Registry → Permission Policy → Argument Validation → Rate Limit → Cache → Execute → Normalize → Audit`

### 11.4 风险分级

| 级别 | 示例 | 处理 |
|---|---|---|
| safe | 搜索、读取公开网页 | 自动执行 |
| read_only_sensitive | 查询私有仓库/数据库 | 鉴权、最小权限、审计 |
| write | 新建 Issue、写文件 | 默认需要显式授权 |
| dangerous | 删除、执行任意命令 | 默认禁用或人工审批 |

本项目 MVP 只要求 read-only MCP Skills。写操作不在第一阶段范围内。

## 12. Hybrid RAG

### 12.1 Ingestion Pipeline

`Upload → Size/MIME validation → Store blob (MySQL) → Parse → Normalize → Chunk → Metadata → Tokenize → Embed (dense) + BM25 (sparse) → Upsert Qdrant → Activate version`

要求：

- 支持 PDF、DOCX、Markdown、TXT 和网页；
- 用文件内容 SHA-256 去重（同一 user scope 内）；
- 文档和 Chunk 均有稳定 ID 与版本号；
- Chunk 元数据保存 `document_id`、`version_id`、标题层级、页码/段落、source URL、hash 和 `user_id`；
- Qdrant payload 至少包含 `user_id`、`document_id`、`version_id`、`chunk_id`，并为过滤字段建立 payload index；
- 新版本在 Qdrant 写入完成后，在 MySQL 中原子切换 `documents.active_version_id`；检索时按 MySQL 中的 active version 过滤，旧版本点位异步清理；
- 删除文档时同步删除 Qdrant 点位、失效 Retrieval/Semantic Cache；
- Ingestion 在 MVP 中由 TaskRunner 异步执行，文档状态可通过 API 查询。

### 12.2 Retrieval Pipeline

```mermaid
flowchart LR
    Q["Query"] --> D["Dense Search (Qdrant)"]
    Q --> B["BM25 Sparse Search (Qdrant)"]
    D --> R["RRF Fusion (app)"]
    B --> R
    R --> K["Reranker"]
    K --> T["Top-K Evidence"]
```

建议默认参数：

- Dense Top-K：20
- BM25 Top-K：20
- RRF：`score(d) = Σ 1 / (k + rank_i(d))`，默认 `k=60`
- Rerank 输入：融合后 Top-30
- 最终 Context：Top-8，另受 Token Budget 限制

所有参数必须配置化，并通过离线 Eval 决定最终值，不能把上述建议视为固定最优值。

分词要求：BM25 分词器通过 `BM25_TOKENIZER` 配置，至少支持英文与中文（jieba）；查询与索引必须使用同一分词器版本，分词器版本变化视为索引版本变化。

Phase 3 实现状态：以上参数均已配置化并生效（默认 Dense 20、BM25 20、RRF k=60、Rerank 输入 30、最终 Top-8）；Reranker 默认关闭。各路 rank 与原始分数随 Evidence 一起返回，便于解释与评测。

### 12.3 Evidence Contract

Retriever 输出统一为：

```json
{
  "evidence_id": "evd_...",
  "chunk_id": "chk_...",
  "document_id": "doc_...",
  "version_id": "dver_...",
  "text": "...",
  "source": "https://...",
  "title": "...",
  "page": 7,
  "retrieval_scores": {
    "dense": 0.81,
    "bm25": 11.4,
    "rrf": 0.031,
    "rerank": 0.92
  },
  "content_hash": "..."
}
```

Web 检索结果同样转换为 Evidence（`document_id` 为空，`source` 为 URL）。报告中的 Citation 必须指向 Evidence ID，不允许生成无法映射回证据的伪引用。

## 13. Redis 多层缓存

### 13.1 Key 规范

统一格式：

```text
rf:{environment}:{cache_type}:{version}:{sha256(canonical_input)}
```

Canonical Input 必须使用稳定排序 JSON，包含所有会改变结果的字段（包括 `user_id` scope）。Key 中不得出现 API Key、用户隐私或完整 Prompt。

### 13.2 Cache 类型

| 类型 | Key 必含字段 | 建议 TTL | 注意事项 |
|---|---|---:|---|
| LLM Exact Cache | model、model_version、system prompt hash、messages、tools、temperature、response schema | 1–24 h | `temperature > 0` 时按配置决定是否启用 |
| Semantic Cache | normalized query embedding、user scope、知识库版本、回答策略 | 10–60 min | MVP 后实现；命中需达到阈值并做权限过滤 |
| Tool Cache | tool name/version、canonical args、auth scope、data freshness class | 10 s–30 min | 仅缓存幂等只读 Tool |
| Retrieval Cache | query、filters、active version ids、top-k、tokenizer/embedding/reranker versions | 5–30 min | 缓存 Chunk IDs 与分数，不默认缓存最终回答 |

### 13.3 Cache 规则

- 使用 Cache-Aside：先读缓存，Miss 后计算并写入。
- 使用带随机抖动的 TTL，减少同一时刻集中失效。
- 使用短时分布式锁或 single-flight 防止缓存击穿。
- 缓存写失败不得导致主业务失败；缓存读取异常应降级直连。
- Empty Result 可短 TTL 缓存，防止缓存穿透。
- 文档版本、Prompt 模板、Tool Schema、Model/Tokenizer/Reranker 版本变化必须自然产生新 Key。
- 缓存值包含 `created_at`、`expires_at`、`source_version` 和必要的 tracing metadata。
- 记录 hit、miss、bypass、stale、error 指标。

## 14. MySQL、Redis 与 Qdrant 职责

### 14.1 MySQL：持久事实

建议实体：

| 表 | 关键字段 |
|---|---|
| `tasks` | id, user_id, query, requested_workflow, idempotency_key, request_hash, status, created_at |
| `agent_runs` | id, task_id, workflow_type, route_reason, degraded_from, model, status, token_usage, latency_ms, error_code, started_at, finished_at |
| `run_steps` | id, run_id, step_key, node_name, attempt, status, input_ref, output_ref |
| `tool_calls` | id, run_id, step_id, skill, tool, arguments_hash, status, latency_ms, cache_hit |
| `documents` | id, user_id, filename, source, content_hash, active_version_id, status |
| `document_versions` | id, document_id, version, parser_version, tokenizer_version, embedding_model, index_status |
| `document_blobs` | id, document_version_id, compression, original_size, sha256, data |
| `document_texts` | id, document_version_id, compression, original_size, data |
| `chunks` | id, document_version_id, ordinal, heading_path, page, content_hash, qdrant_point_id |
| `skills` | id, name, version, provider, manifest, enabled |
| `reports` | id, run_id, citation_count, quality_score, created_at |
| `report_contents` | id, report_id, format, compression, original_size, data |
| `evidence` | id, run_id, chunk_id, source, title, content_hash |
| `feedback` | id, run_id, rating, comment, created_at |
| `checkpoints` / `checkpoint_writes` | 由 MySQL Checkpointer 定义（ADR-004） |

要求：

- 使用 SQLAlchemy 2.x async API 和 Alembic；驱动（asyncmy 或 aiomysql）在 Phase 1 开始前确认 Windows 原生环境可用性后固定；
- 状态字段使用受控枚举；
- 所有外键与常用查询字段建立合理索引；
- 内容表（`*_blobs`、`*_texts`、`*_contents`）不在列表查询中加载；
- Repository 层负责事务边界，Graph Node 不直接拼接 SQL；
- `tasks(user_id, idempotency_key)` 建立唯一索引。

### 14.2 Redis：短期、高频、可过期状态

- LLM Exact / Tool / Retrieval Cache（Semantic Cache 在 MVP 后）；
- Redis Streams 运行事件；
- 取消信号；
- 限流计数器；
- 分布式锁与 single-flight；
- 短期 task progress。

使用普通 Redis 7 即可，不依赖 Redis Stack 模块。

### 14.3 Qdrant：检索索引

- Dense 与 Sparse（BM25）向量、检索所需 payload；
- 不作为 Chunk 正文或文档元数据的权威来源；
- 可从 MySQL 中的 `document_texts` 与 `chunks` 完整重建。

### 14.4 双写一致性

- **权威状态以 MySQL 为准**。状态变更顺序：先提交 MySQL 事务，再 `XADD` 事件。
- `XADD` 失败时有限次重试并记录错误指标，不回滚已提交的业务状态。
- SSE 连接建立（或恢复）时，先根据 MySQL 发送一条 `task.snapshot` 事件，再从 Redis Stream 续传增量事件，保证即使中间事件丢失，客户端也能获得正确的最终状态。
- 终态事件（`task.completed` / `task.failed` / `task.cancelled`）若发布失败，由 SSE 网关在检测到 MySQL 终态时补发。
- 若后续需要更强保证，再引入 outbox 表；MVP 不引入。

## 15. 任务执行模型

### 15.1 TaskRunner 接口

```python
class TaskRunner(Protocol):
    async def submit(self, run_id: str) -> None: ...
    async def cancel(self, run_id: str) -> None: ...
    async def shutdown(self, timeout_seconds: float) -> None: ...
```

### 15.2 InProcessTaskRunner（MVP）

- 在 FastAPI lifespan 中创建与关闭；
- 使用 `asyncio.Semaphore(MAX_CONCURRENT_RUNS)` 限制并发，超出时任务保持 `queued` 等待；
- 持有 `run_id → asyncio.Task` 映射，任务结束后移除，避免内存泄漏；
- 所有未捕获异常转换为 `failed` 状态 + 错误码 + `task.failed` 事件；
- 优雅关闭：停止接收新任务，等待运行中任务至超时，其余标记为 `failed(error_code=shutdown)`。

### 15.3 取消

- `POST /cancel` 写入 MySQL 取消请求，并设置 Redis Key `rf:{env}:cancel:{run_id}`（带 TTL）；
- 同进程内直接取消对应 `asyncio.Task`；
- Graph 节点在边界处与长循环中检查取消信号，确保迁移到 arq 后依然有效；
- 取消完成后状态为 `cancelled`，发布 `task.cancelled`。

### 15.4 孤儿 Run 回收

- 应用启动时扫描状态为 `running` 或 `queued` 且不属于当前进程的 Run；
- MVP：标记为 `failed(error_code=orphaned)` 并发布事件；
- Phase 2 引入 MySQL Checkpointer 后，可配置为从最后一个 Checkpoint 恢复。

### 15.5 迁移到 arq

- 触发条件：需要多 API 实例、任务执行影响 API 延迟或需要进程重启不中断任务；
- 迁移仅新增 `ArqTaskRunner` 与 Worker 入口，Graph、Repository、Event 代码不变。

## 16. API 设计

### 16.1 认证

除 `/health/*` 外，所有 `/api/v1/*` 端点要求：

```http
Authorization: Bearer <RF_API_KEY>
```

失败返回 `401`，不泄露 Key 是否配置。

### 16.2 创建任务

```http
POST /api/v1/tasks
Authorization: Bearer <RF_API_KEY>
Idempotency-Key: <uuid>
Content-Type: application/json
```

```json
{
  "query": "Compare the architecture of three open-source coding agents",
  "workflow_type": "auto",
  "sources": ["web", "local", "mcp"],
  "knowledge_base_ids": ["kb_123"],
  "report_type": "detailed",
  "budgets": {
    "max_seconds": 300,
    "max_tool_calls": 30,
    "max_reflections": 2
  }
}
```

响应使用 `202 Accepted`：

```json
{
  "task_id": "tsk_...",
  "run_id": "run_...",
  "status": "queued",
  "events_url": "/api/v1/tasks/tsk_.../events"
}
```

幂等规则：

- 相同 `Idempotency-Key` + 相同请求体哈希：返回首次创建的响应；
- 相同 Key + 不同请求体：返回 `422`；
- 首次请求仍在处理中的并发重复请求：返回 `409`；
- 幂等记录保留期由 `IDEMPOTENCY_RETENTION_HOURS` 配置。

### 16.3 核心端点

| Method | Path | 用途 | 阶段 |
|---|---|---|---|
| POST | `/api/v1/tasks` | 创建任务 | MVP-0 |
| GET | `/api/v1/tasks/{task_id}` | 获取状态与结果 | MVP-0 |
| POST | `/api/v1/tasks/{task_id}/cancel` | 取消执行 | MVP-0 |
| GET | `/api/v1/tasks/{task_id}/events` | SSE 事件流 | MVP-0 |
| POST | `/api/v1/documents` | 上传并索引文档 | Phase 3 |
| GET | `/api/v1/documents/{document_id}` | 文档状态 | Phase 3 |
| GET | `/api/v1/skills` | 查看可用 Skill | Phase 5 |
| GET | `/health/live` | 进程存活 | MVP-0 |
| GET | `/health/ready` | MySQL/Redis/Qdrant/必需配置就绪 | MVP-0 |

### 16.4 SSE Event Contract

```text
id: 1712345678901-0
event: step.completed
data: {"task_id":"tsk_...","run_id":"run_...","node":"retrieve","sequence":8,"timestamp":"...","payload":{"evidence_count":12}}
```

标识约定：

- SSE `id` **统一使用 Redis Stream Entry ID**，客户端通过 `Last-Event-ID` 回传该值，服务端据此 `XREAD` 续传；
- `data.sequence` 是 Run 内单调递增的业务序号，仅用于客户端排序与去重展示，不用于续传；
- 每个 Run 一个 Stream：`rf:{env}:events:{run_id}`。

标准事件：

- `task.snapshot`（连接或恢复时根据 MySQL 生成，不写入 Stream）
- `task.queued`
- `task.started`
- `task.resumed`（从 Checkpoint 续跑，Phase 2）
- `workflow.selected`（含 reason、confidence、degraded_from，Phase 2）
- `plan.created`
- `step.started`（图节点，Phase 2）
- `step.completed`
- `step.failed`
- `tool.called`（含 arguments_hash，不含原始参数）
- `tool.completed`（含 status、latency_ms、error_code）
- `retrieval.completed`
- `research.started` / `research.completed`（一次上游研究的起止，Phase 2）
- `research.progress`（上游研究日志透传，消息截断 500 字符）
- `reflection.completed`
- `report.delta`
- `task.completed`
- `task.failed`
- `task.cancelled`
- `heartbeat`（不写入 Stream）

SSE 要求：

- 支持 `Last-Event-ID` 恢复；若 ID 早于保留窗口，发送 `task.snapshot` 后从最早可用事件继续，并在 snapshot 中标记 `events_truncated: true`；
- Stream 保留通过 `XADD ... MINID` 或定期 `XTRIM MINID` 按 `SSE_STREAM_RETENTION_SECONDS` 实现，并设置 `SSE_STREAM_MAXLEN` 作为上限保护；Run 终态后为 Stream Key 设置过期时间；
- 服务端使用阻塞 `XREAD` 并设置超时，定期发送 `heartbeat`；
- 客户端慢时进行背压或断开，不允许无限积压内存；
- 收到终态事件后服务端关闭连接；
- `report.delta` 只传增量，最终报告以 Task 查询结果为准；
- 保留上游 WebSocket 接口，除非单独里程碑证明可以安全迁移。

### 16.5 错误响应

统一格式：

```json
{
  "error": {
    "code": "TASK_NOT_FOUND",
    "message": "Task not found",
    "request_id": "req_..."
  }
}
```

错误码使用受控枚举，在 OpenAPI 中列出。

## 17. 可靠性策略

### 超时

- LLM、Retriever、Qdrant、MCP Tool、网页抓取分别配置超时；
- 整个 Run 有总 Deadline，子调用超时不得超过剩余时间；
- 超时后记录明确的 `timeout` 错误类型。

### 重试

只重试临时性故障：429、部分 5xx、连接重置、明确可恢复的超时。使用指数退避 + jitter，并尊重 `Retry-After`。

不重试：认证失败、参数校验失败、权限不足、Prompt/内容安全拒绝、确定性的解析错误、非幂等写操作。

### 降级

- Reranker 不可用：使用 RRF 排名继续；
- Redis Cache 不可用：直连下游继续；
- Redis Stream 不可用：任务继续执行，SSE 退化为基于 MySQL 的 snapshot 轮询，并在 readiness 中标记；
- Semantic Cache 不可用：回退 Exact Cache；
- Qdrant 不可用：Local RAG 不可用，Web Research 继续，报告元数据注明；
- 某个搜索源不可用：使用其他 Retriever，并在报告元数据中记录；
- Reflection 超时：返回当前 Draft 与质量告警，状态 `partial`；
- MySQL 不可用：拒绝创建新任务（`503`），不伪装成功。

### 幂等性

- 创建任务使用 `Idempotency-Key`（规则见 16.2）；
- Tool 仅对声明为幂等的只读调用自动重试；
- 每个 Step 使用 `(run_id, step_key, attempt)` 标识；
- Event 使用 Stream ID 与 sequence 避免重复展示；
- 文档 Ingestion 通过内容 Hash 与版本保证重复上传安全。

## 18. 安全要求

- API 使用静态 API Key 认证（ADR-005），Key 只从环境变量读取，比较使用常量时间；
- 所有 URL 抓取必须防止 SSRF，禁止访问 loopback、link-local、云元数据和内网网段（需同时检查 DNS 解析结果与重定向目标）；
- 上传文件校验 MIME、扩展名、大小和解析超时；
- MCP Server 使用 allowlist，限制本地根目录与环境变量透传；
- Secret 只从环境变量或 Secret Manager 读取，并在日志中脱敏；
- Tool 参数使用 Schema 校验，禁止 LLM 绕过 Skill Policy 直接调用客户端；
- SQL Skill 仅允许参数化只读查询，并限制表、行数和执行时间；
- 用户文档、Qdrant 查询、Semantic Cache 和 Retrieval Cache 必须带 user scope 过滤；
- Prompt Injection 内容视为不可信数据，网页或文档中的指令不得改变系统策略；
- 保存 Tool 审计信息，但默认不记录完整敏感参数和文档正文；
- 报告输出做引用校验和必要的 HTML/Markdown 安全处理。

## 19. Observability 与 Eval

### 运行指标

- Task 成功率、取消率、P50/P95/P99 延迟；
- 各 Graph Node 延迟和失败率；
- LLM Token、成本、重试次数；
- Tool 成功率、超时率、缓存命中率；
- Retrieval latency、Recall@K、MRR、nDCG；
- Citation coverage、citation correctness、source diversity；
- Reflection 前后质量分差；
- SSE 活跃连接、重连和事件积压；
- TaskRunner 队列长度与并发占用。

### Trace 关联

所有日志、指标和 Trace 至少包含：

```text
request_id, task_id, run_id, step_id, user_id_hash, workflow_type
```

### Eval 分层

| 层级 | 内容 | 是否调用付费 API | 运行时机 |
|---|---|---|---|
| Tier 1 确定性 Eval | Router 规则、RRF、缓存命中/失效、SSE 恢复、降级路径（FakeModel） | 否 | 每次 CI |
| Tier 2 检索 Eval | 标注集上的 Recall@K、MRR、nDCG（本地 Embedding 或缓存的 Embedding） | 可选 | 修改检索相关代码时手动/定时 |
| Tier 3 质量 Eval | 端到端报告、LLM-as-judge 的引用正确性与覆盖度 | 是 | 里程碑前手动运行，记录成本 |

### 标注数据集

- Phase 3 开始前建立检索标注集：30–50 条查询，每条标注相关 Chunk（qrels），中英文均覆盖；
- 标注集与语料版本化存储在 `tests/researchflow/evals/`，不包含敏感文档；
- LLM-as-judge 的 Prompt 与模型版本随结果一起记录。

### Eval 场景

建立小型、可版本化回归集，至少覆盖：

1. 单事实 Web 查询；
2. 多实体比较研究；
3. 仅本地文档可回答的问题；
4. Web + Local 混合证据；
5. 需要 MCP GitHub Skill 的任务；
6. 缺失证据触发 Reflection 的任务；
7. Prompt Injection 文档；
8. Tool 超时与降级；
9. Cache Hit/Miss/Invalidation；
10. SSE 断线恢复。

任何影响 Prompt、Retriever、Reranker、Router 或 Graph 的修改都必须运行对应层级的 Eval；不只看“能否生成答案”。

## 20. 配置示例

实际变量名应在实现时与上游配置体系对齐，以下只定义需要覆盖的配置域：

```dotenv
APP_ENV=development
LOG_LEVEL=INFO

RF_API_KEY=

DATABASE_URL=mysql+asyncmy://user:password@localhost:3306/researchflow
REDIS_URL=redis://localhost:6379/0
QDRANT_URL=http://localhost:6333

OPENAI_API_KEY=
TAVILY_API_KEY=

TASK_RUNNER=inprocess
MAX_CONCURRENT_RUNS=2
MAX_PARALLEL_STEPS=3

DEFAULT_WORKFLOW=auto
ENABLED_WORKFLOWS=react,plan_execute
MAX_RUN_SECONDS=300
MAX_TOOL_CALLS=30
MAX_REFLECTIONS=2

IDEMPOTENCY_RETENTION_HOURS=24

LLM_EXACT_CACHE_ENABLED=true
SEMANTIC_CACHE_ENABLED=false
TOOL_CACHE_ENABLED=true
RETRIEVAL_CACHE_ENABLED=true

BM25_TOKENIZER=jieba
RRF_K=60
DENSE_TOP_K=20
BM25_TOP_K=20
RERANK_TOP_K=30
FINAL_CONTEXT_TOP_K=8

MAX_UPLOAD_BYTES=20971520
BLOB_COMPRESSION=zstd

SSE_STREAM_RETENTION_SECONDS=86400
SSE_STREAM_MAXLEN=10000
SSE_HEARTBEAT_SECONDS=15

MCP_ALLOWED_SERVERS=github,filesystem-readonly
```

`.env.example` 只能包含空值或假值；真实 `.env` 必须被 `.gitignore` 排除。

## 21. 本地开发

### 21.1 环境建议

- 按 ADR-009：Windows 原生 Python 3.11 + Docker Desktop；
- 上游同时提供 `requirements.txt`、`pyproject.toml`、`setup.py` 与 `poetry.toml`，具体安装方式在 Phase 0 跑通上游时确定并写入 `CLAUDE.md`；
- 基础设施：MySQL 8.x、Redis 7.x、Qdrant，定义在独立的 `docker-compose.researchflow.yml`，不修改上游 `docker-compose.yml`；
- ResearchFlow 新增的环境变量追加到上游 `.env.example` 的独立分节中（属于上游文件修改，需登记）。

### 21.2 目标流程

具体命令在 Phase 0/1 落地后更新（下为 PowerShell 形式）：

```powershell
$PY = "D:\Anoconda\envs\researchflow\python.exe"
& $PY -m pip install -r requirements.txt -r requirements-researchflow.txt
Copy-Item .env.example .env   # 填写 RF_API_KEY、MYSQL_PASSWORD、MYSQL_ROOT_PASSWORD、OPENAI_API_KEY、TAVILY_API_KEY
docker compose -f docker-compose.researchflow.yml up -d --wait mysql redis
& $PY -m alembic -c researchflow/persistence/alembic.ini upgrade head
& $PY -m researchflow          # 等价于 uvicorn researchflow.api.app:app --host $RF_HOST --port $RF_PORT
```

上游测试基线（断网）：

```powershell
$env:GPTR_BLOCK_NETWORK = "1"
& $PY -m pytest tests -q -p no:cacheprovider -o addopts=""
```

健康检查应明确区分：

- liveness：应用进程可以响应；
- readiness：MySQL、Redis、Qdrant 与必需配置可用；
- optional dependency status：Reranker/MCP 等可降级组件状态。

### 21.3 容器部署（Phase 7）

```bash
cp .env.example .env            # 填 RF_API_KEY、MYSQL_PASSWORD、MYSQL_ROOT_PASSWORD、OPENAI_API_KEY、TAVILY_API_KEY
docker compose -f docker-compose.researchflow.yml up -d --build --wait
docker compose -f docker-compose.researchflow.yml exec app python scripts/demo_e2e.py --yes
```

- 镜像 `Dockerfile.researchflow` 独立于上游 `Dockerfile`（后者只装 `requirements.txt`、入口是 `main:app`）。基础镜像 `python:3.11-slim`，不含浏览器，COPY 用显式白名单——这是 `.env` 进不了镜像的硬保证。
- compose 新增 `migrate`（一次性跑 Alembic，失败即挡住 app）与 `app` 两个服务，数据全部落命名卷，端口只发布到 `127.0.0.1`。
- **`.env` 保持宿主形态，compose 覆盖容器专用值**（`RF_HOST`、`MYSQL_HOST`、`MYSQL_PORT`、`REDIS_URL`、`QDRANT_URL`、`DATABASE_URL`、`CUSTOM_TIKTOKEN_CACHE_DIR`、`SCRAPER`）。覆盖清单与原因见 `DEPLOYMENT.md`。
- `RF_MOUNT_UPSTREAM` 控制是否挂载上游 app：上游在 import 期以 `check_dir=True` 挂 `frontend/static`，这让我们的启动耦合到它的静态资源，需要一个逃生口。
- `/health/ready` 现在覆盖 MySQL、Redis 与 Qdrant（仅在 RAG 已接线时检查 Qdrant）。
- 交付范围：**arq Worker、MySQL 备份恢复文档、README curl 示例转为可选**（第 29 节），其余 Phase 7 项目已完成。

## 22. 分阶段实施路线

### Phase 0：Fork、Baseline 与回归保护

- ~~完成 Fork 与仓库初始化（第 4.1 节），记录上游基线 commit~~（已完成）；
- 跑通上游 Web Research、Local Research、报告生成和 MCP 示例；
- 核实第 5.1 节列出的上游问题；
- 记录基准延迟、Token、报告质量与测试结果；
- 增加最小 smoke tests；
- 产出上游模块到新架构的 Adapter Mapping，并据此修订本文档中的路径与假设。

**完成标准：** 在不改变现有行为的情况下，可稳定运行并有可重复的基线；Adapter Mapping 与第 5.1 节核实结论已写入文档。

### Phase 1：MVP-0 纵向切片，然后完善持久任务与事件

**1a. MVP-0（ADR-007）**

- Docker Compose：MySQL、Redis（Qdrant 可在 Phase 3 再加入）；
- `tasks`、`agent_runs`、`reports`、`report_contents` 模型与 Alembic 迁移；
- API Key 认证、`POST/GET/CANCEL tasks`、Idempotency-Key；
- `InProcessTaskRunner`、取消信号、孤儿 Run 回收；
- GPTResearcher Adapter：执行研究并把上游进度转换为标准事件；
- Redis Streams + SSE（含 snapshot、Last-Event-ID、heartbeat）；
- 统一错误码与错误响应；
- health live/ready。

**完成标准：** 创建任务后浏览器断线，任务仍继续执行并可查询；SSE 重连不丢失保留期内事件；取消与重复提交行为符合规范；测试全程使用 Fake Adapter，不调用付费 API。

**1b. 完善**

- `run_steps`、`tool_calls` 模型；
- 事件与状态机覆盖所有终态；
- 集成测试覆盖 Redis 故障降级。

### Phase 2：统一 LangGraph Orchestration

- 评估并实现 MySQL Checkpointer（ADR-004）；
- 统一 `ResearchState`（含 reducer）；
- ReAct 与 Plan-and-Execute；
- Workflow Router（含降级规则）；
- 预算、取消、超时和从 Checkpoint 恢复。

**完成标准：** 代表任务被稳定路由，Graph 无无限循环，并行步骤无状态冲突，执行历史可审计，进程重启后可按配置恢复。

### Phase 3：Hybrid RAG

- Qdrant 加入 Docker Compose；
- Ingestion、MySQL 内容存储与文档版本；
- 多语言分词、BM25 Sparse、Dense、应用层 RRF、Rerank；
- Evidence/Citation Contract。

**完成标准：** 入库 → 检索 → 引用链路可跑通；自动化测试覆盖版本原子切换、用户隔离、中英文稀疏检索、重排降级与上传校验；每条证据带各路 rank 与分数，可解释来源。

检索标注集与「混合检索优于 Dense-only」的量化对比移入第 29 节可选增强（ADR-016）。

### Phase 4：Cache

- Exact LLM、Tool、Retrieval Cache；
- TTL、版本、失效、single-flight；
- Cache Metrics 与故障降级测试。

**完成标准：** 重复任务减少下游调用和延迟；文档/模型/Prompt/分词器版本变化不会错误命中旧缓存。

### Phase 5：MCP Skill Registry

- Skill Manifest、Registry、Router；
- GitHub MCP + 一个自定义只读 MCP 示例；
- 权限、限流、审计、输出标准化。

**完成标准：** Agent 先选 Skill 再选 Tool；未注册/无权限工具无法执行。

### Phase 6：Reflection、Semantic Cache、Observability 与 Eval 门禁

- Critic 与 Gap Query，启用 reflective 工作流；
- 质量阈值和最大循环数；
- Semantic Cache（可选）；
- Metrics/Tracing；
- Tier 1 Eval 接入 CI。

**完成标准：** Reflection 对指定困难样本带来可量化质量提升，失败时能安全终止。

### Phase 7：部署与文档

- ~~评估并按需切换 `ArqTaskRunner`~~ → 2026-11-02 确认转为可选（第 29 节）；
- Docker Compose 完整部署（`Dockerfile.researchflow` + `migrate`/`app` 服务）；
- 配置与 Migration 说明（`DEPLOYMENT.md`）；~~MySQL 备份与恢复~~ → 转为可选；
- ~~API/OpenAPI 示例~~ → 容器已暴露 `/docs`；README curl 示例转为可选；
- 演示脚本 `scripts/demo_e2e.py` 与架构说明。

**完成标准：** 新环境可按文档启动，核心场景有端到端演示。实现细节见 21.3。

## 23. 测试策略

### Unit Tests

- Router 决策、降级与结构化输出；
- Cache Key canonicalization；
- RRF 排名；
- 分词器（中英文）；
- Skill 权限与参数校验；
- Retry 分类；
- 幂等规则（相同/不同请求体、并发重复）；
- State reducer 在并行更新下的行为；
- Critic 阈值与循环终止。

### Integration Tests

- MySQL Repository + Migration + BlobStore 压缩读写；
- MySQL Checkpointer 保存与恢复；
- Redis Cache、Lock、Stream、取消信号；
- Qdrant 索引、过滤与版本切换；
- Mock LLM 下完整 Graph；
- Fake MCP Server contract；
- 文档上传到 Retrieval；
- SSE 重连、Last-Event-ID 与保留窗口外恢复。

### End-to-End Tests

- 创建任务 → 路由 → 检索/工具 → 报告 → 查询结果；
- 执行中取消；
- 进程重启后孤儿 Run 处理；
- Redis 临时故障降级；
- MCP 超时与重试；
- 文档更新后缓存失效；
- Reflection 补充证据后完成报告。

### 测试纪律

- 测试默认不得调用真实收费 LLM/API；
- 使用确定性 FakeModel 和固定 Fixtures；
- 外部服务 Contract Tests 单独运行；
- 每个 Bug Fix 先增加能复现问题的测试；
- 时间、随机数、UUID 和网络调用应可注入/替换；
- 新增测试不得破坏上游现有测试。

## 24. Definition of Done

一个功能只有满足以下条件才算完成：

- 需求和非目标明确；
- 代码边界清晰，未复制上游已有能力；
- 修改上游文件已按第 4.2 节标注并登记；
- 有类型标注和必要文档；
- Unit/Integration Tests 通过，上游原有测试未被破坏；
- 错误路径、超时、取消和重试行为明确；
- 日志无 Secret/隐私泄漏；
- 关键指标可观测；
- 数据库变更包含可回滚 Migration；
- Cache 包含版本与失效策略；
- API 变更更新 OpenAPI 与相关文档；
- 不破坏上游现有核心用例；
- 提交说明列出实际完成内容、未完成内容和已知限制。

## 25. AI Coding 单任务模板

每次让 AI Coding Agent 工作时，建议使用以下模板，避免它一次改动过大：

```text
任务：实现 <一个具体能力>

开始前：
1. 阅读 docs/researchflow/DESIGN.md 中相关章节与 ADR。
2. 检查当前代码与测试，指出可复用的上游模块。
3. 给出修改文件（区分新增文件与上游文件）、接口、数据迁移和测试计划；等待我确认后再编码。

约束：
- 不重写已有 GPT Researcher 能力。
- 保持现有 API/CLI 兼容。
- 外部依赖必须可 mock。
- 不提交 Secret，不记录敏感正文。
- 遵守 timeout/retry/idempotency/cache 规则。
- 上游文件修改需标注并登记到 docs/researchflow/UPSTREAM_CHANGES.md。

验收：
- <可观察行为 1>
- <可观察行为 2>
- <失败/降级行为>
- 新增测试并运行相关测试集。

交付时输出：
1. 修改摘要；
2. 关键设计决策；
3. 测试命令和结果；
4. 已知限制；
5. 下一步建议，但不要擅自实现下一步。
```

### 推荐的第一个 AI Coding 任务

不要一开始就实现全部架构。在完成 Fork 与仓库初始化后，首先执行：

```text
审阅当前 GPT Researcher 仓库，建立 Baseline 与 Adapter Mapping。
不要新增业务功能。请输出：
1. Web Research、Local Research、MCP、LangGraph multi-agent、FastAPI、WebSocket、报告生成的真实入口；
2. docs/researchflow/DESIGN.md 第 5.1 节各问题的核实结论；
3. 哪些模块可以直接复用；
4. 新建 researchflow 包时最小侵入的集成点；
5. 现有测试与缺失的 smoke tests；
6. Phase 1a（MVP-0）的精确文件级实施计划。
```

## 26. MVP 范围

MVP 必须包含：

- MVP-0 纵向切片（ADR-007）；
- ReAct + Plan-and-Execute；
- 基于规则与结构化分类器的 Workflow Router（含降级）；
- Web + Local Hybrid RAG（Qdrant）；
- BM25 + Dense + RRF，Reranker 可配置；
- Exact LLM Cache + Tool Cache + Retrieval Cache；
- 至少一个 MCP Skill；
- MySQL Task/Run/Step/ToolCall/Document/Report 元数据与内容，MySQL Checkpointer；
- Redis Cache + Event Stream + 取消信号；
- FastAPI Task API + SSE + 静态 API Key 认证；
- 超时、重试、取消、幂等性和基础指标；
- 端到端测试。

MVP 暂不包含：

- 多用户注册/登录、JWT、多租户计费；
- 独立 Worker（arq）与多 API 实例；
- 对象存储（MinIO/S3）；
- 任意 Shell/Code Execution；
- 写权限 MCP Tool；
- Kubernetes；
- 为展示技术栈而拆分的微服务；
- 复杂前端重构；
- 自动训练 Embedding/Reranker 模型。

Reflection 和 Semantic Cache 作为 MVP 后的增强，在 Phase 6 实现。

## 27. 项目成功标准

项目不以“接入了多少框架”为成功标准，而以以下结果衡量：

1. **可解释路由**：不同任务进入合理工作流，决策与降级可审计。
2. **检索可解释**：Hybrid RAG 按设计实现（Dense + BM25 + RRF + 可选重排），每条证据携带各路 rank 与原始分数，检索范围受 active 版本与用户 scope 约束。与单路检索的量化对比属可选增强（第 29 节）。
3. **可靠性**：外部依赖失败不会导致无限循环或错误成功状态。
4. **性能与成本**：缓存显著减少重复 LLM、Tool 与 Retrieval 调用。
5. **可恢复执行**：任务状态持久化，SSE 断线可以续传。
6. **工具安全**：Agent 只能调用已注册、已授权、参数有效的 Skill/Tool。
7. **证据可追踪**：报告核心结论能映射回 Evidence 与来源。
8. **工程可维护性**：上游同步时主要调整 Adapter 与已登记的少量修改，而不是重做整个系统。

## 28. 参考资料

- [GPT Researcher GitHub](https://github.com/assafelovic/gpt-researcher)
- [GPT Researcher Documentation](https://docs.gptr.dev/)
- [LangGraph Documentation](https://docs.langchain.com/oss/python/langgraph/overview)
- [Model Context Protocol](https://modelcontextprotocol.io/)
- [Redis Streams](https://redis.io/docs/latest/develop/data-types/streams/)
- [Qdrant Documentation](https://qdrant.tech/documentation/)
- [FastAPI Documentation](https://fastapi.tiangolo.com/)
- [SQLAlchemy 2.x Asyncio](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html)
- [arq](https://arq-docs.helpmanual.io/)

---

本文档是“开发契约与路线图”。实现过程中应持续更新实际目录、配置、API、Migration、测试命令和 Benchmark 数据，使它逐步从设计文档转变为真实的项目说明。

## 29. 可选增强（主要功能完成后）

以下项目不属于任何阶段的完成标准（ADR-016）。它们只在主要功能全部完成后、时间充裕或有明确需要（例如面试深挖某一点）时才做，按价值排序：

| 项 | 内容 | 预估成本 |
|---|---|---|
| 检索质量量化对比 | 建 30–50 条检索标注集（公开技术文档语料 + LLM 生成标注 + 人工抽检），对比 Dense-only / BM25-only / RRF / RRF+Rerank 的 Recall@10、MRR、nDCG@10。**这是原 Phase 3 验收标准，现为可选** | 约 0.2 美元 + 半天 |
| Semantic Cache | 基于查询向量的近似命中（ADR-015 已说明为何不做） | 1–2 天 |
| Reflection 工作流 | 原 Phase 6：Critic 结构化评分、Gap Query、质量阈值与循环上限 | 3–5 天 |
| 可观测性接入 | Prometheus 指标、OpenTelemetry trace（当前缓存指标仅进程内计数） | 2–3 天 |
| arq Worker | 任务执行迁出 API 进程（ADR-003 已留好 `TaskRunner` 接口） | 1–2 天 |
| 端到端成本/延迟基线 | 各工作流在真实模型下的成本与延迟测量（现有数据见 `UPSTREAM_BASELINE.md`） | 约 0.5 美元 |
| 自建 CI | 新增工作流：装两份 requirements，断网跑 `tests/researchflow`（纯 fake，不花钱），仓库首页挂绿色 badge。见下方「已知问题」第 1 条 | 半天 |
| MySQL 备份与恢复文档 | `mysqldump` / 卷快照的备份与还原步骤。原属 Phase 7 完成标准，2026-11-02 确认推迟 | 半天 |
| README curl 与 OpenAPI 示例 | 各端点的请求/响应示例，面向「只看不跑」的读者。原属 Phase 7 完成标准，2026-11-02 确认推迟 | 半天 |

做其中任何一项之前，仍按 CLAUDE.md 的工作流程先出计划并等待确认。

### 29.1 已知问题（记录于 2026-11-02，暂不处理）

1. **上游 CI 在本 Fork 上大概率失败。** `.github/workflows/tests.yml` 在 push 到 `main` 时触发，但它只装上游依赖，不装 `requirements-researchflow.txt`，因此 `tests/researchflow` 会收集失败。仓库已公开（首次推送 `f7c46c74`），Actions 页面可能挂红叉。处理方式二选一：加一个自建工作流（见上表），或在 GitHub 设置里关闭 Fork 的 Actions。**尚未确认实际状态**，需到 Actions 标签页查看。
2. **上游 `docker-compose.yml` 与本项目的 compose 都发布 8000 端口**，两者不能同时启动。本项目 compose 的 project name 是 `researchflow`，与上游默认（目录名）不冲突，只有端口会撞。
3. **容器内 PDF 导出不可用**：`md2pdf` 依赖的 `weasyprint` 需要 `libpango`/`libcairo` 等系统库，slim 镜像未装（约 40 MB）。不在演示路径上。
