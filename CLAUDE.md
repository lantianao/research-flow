# CLAUDE.md

本文件为 AI Coding Agent 在本仓库工作的精简规则。完整设计见 [docs/researchflow/DESIGN.md](docs/researchflow/DESIGN.md)。

## 项目概况

ResearchFlow 是 GPT Researcher 的 **GitHub Fork**，在上游之上增加一层 Agent Orchestration Runtime：LangGraph 自适应工作流、Hybrid RAG（Qdrant）、Redis 多层缓存与事件流、MySQL 持久化、MCP Skill Registry、FastAPI Task API + SSE。

**当前状态：Phase 7（容器化部署与演示）代码已实现，未测试、未提交。** 已提交至 `f7c46c74`（Phase 0–5，已推送到 `origin/main`）。Phase 7 新增：`Dockerfile.researchflow` 与配套 dockerignore、compose 的 `migrate`/`app` 服务、`RF_MOUNT_UPSTREAM` 开关、`__main__` 的日志配置、`/health/ready` 覆盖 Qdrant、演示脚本 `scripts/demo_e2e.py`、`docs/researchflow/DEPLOYMENT.md`。按用户决定，**arq Worker、MySQL 备份恢复文档、README curl 示例转为可选**（DESIGN §29）。

上一阶段测试基线：单元 166 通过、集成 7 通过（真实 MySQL/Redis/Qdrant）、上游回归 556 通过 / 16 个已知失败（基线内）。

**未完成**：Phase 7 跑测试、手动验证（构建镜像、一键起、演示脚本）、统一提交。遗留问题见 DESIGN §29.1。

## 项目目标与取舍（ADR-016）

- 目标：**可在简历上呈现、覆盖多个技术栈的 Agent 项目**；验收看**结构正确**（分层、接口隔离、可审计）与**结果正确**（自动化测试通过、端到端可跑通），**不追求指标最优**。
- 取舍：优先"再覆盖一个技术栈"，而非"把已实现部分调到最优"。
- 基准测量与质量评测（含"混合检索优于 Dense-only"）为**可选增强**，见 DESIGN 第 29 节；仅在主要功能完成后或用户要求时做。
- 正确性要求不打折：错误码与降级、超时与取消、迁移可回滚、scope 隔离、审计记录、测试不调用付费 API。

## 仓库布局速览

- 上游代码（原样保留）：`gpt_researcher/`、`backend/`（FastAPI 入口 `backend/server/app.py`）、`multi_agents/`、`deep_agents/`、`skills/`、`mcp-server/`、`evals/`、`frontend/`、`tests/`。
- 上游 `docs/` 是 Docusaurus 文档站点，不要在其中放 ResearchFlow 文档。
- ResearchFlow 文档：`docs/researchflow/`（`DESIGN.md`、`UPSTREAM_BASELINE.md`、`UPSTREAM_CHANGES.md`、`UPSTREAM_README.md`）。
- ResearchFlow 代码：`researchflow/`（`api/` 入口与路由、`services/` 任务与文档生命周期、`orchestration/` 状态/预算/路由/图/Checkpoint、`retrieval/` 分词/稀疏/切分/索引/融合/重排/入库、`cache/` Key/Store 与三类缓存、`skills/` Manifest/注册表/权限/限流/MCP/执行管道、`runtime/` Runner、`adapters/` 上游适配与工具、`events/` Redis Stream 与 SSE、`persistence/` 模型/仓储/迁移）、`tests/researchflow/`（`unit/`、`integration/`）、`docker-compose.researchflow.yml`、`requirements-researchflow.txt`。
- 图节点通过 LangGraph `runtime.context["rf"]`（`orchestration/context.py:RunContext`）拿到仓储、事件、预算与工具；State 里只放可序列化数据。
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
| ADR-009 | Windows 原生 Python 3.11（conda 环境 `D:\Anoconda\envs\researchflow`）+ Docker Desktop；仓库 `core.autocrlf=false`；不向 C 盘安装或写入任何文件 |
| ADR-010 | 入口 `researchflow/api/app.py` 先注册 `/api/v1`、`/health`，再挂载上游 `backend.server.app:app`；不修改上游 app |
| ADR-011 | Docker Desktop 数据盘位于 `E:\docker`；compose 只用命名卷 |
| ADR-012 | MVP-0 技术细节（aiomysql、zlib、自实现 SSE、仅 127.0.0.1 等）与实现简化清单 |
| ADR-013 | Phase 2：子问题走上游 `subtopic_report`、社区 AIOMySQLSaver、默认恢复（上限 1 次）、`durability="sync"`；恢复为 at-least-once |
| ADR-014 | Phase 3：OpenAI embedding、自实现 jieba+TF 稀疏向量（Qdrant 算 IDF）、默认不重排、txt/md 自行解码（上游 MD loader 要联网且丢标题） |
| ADR-015 | Phase 4：三类缓存共用 `CacheStore`、Key 含版本与全部影响结果的字段、不缓存失败/拒绝的工具结果、无显式失效（Key 自然换） |
| ADR-016 | 项目目标：简历导向、结构与结果正确；量化对比与基准为可选增强（DESIGN §29） |
| ADR-017 | Phase 5：远程 GitHub MCP（PAT 走 header）、规则优先选 Skill + 上游 selector 选 Tool、只放开只读、MCP 工具需 Manifest 白名单（默认拒绝）、三类拒绝均入审计；Plan-and-Execute 不经 Skill 层 |

## 工作流程（必须遵守）

1. 每次只做一个边界清晰的任务。
2. 编码前先给出：修改文件（区分新增文件与上游文件）、接口、迁移、测试计划，**等待确认后再编码**。
3. 先检查真实目录结构与上游源码，不得假设设计文档中的路径已存在；设计与源码冲突时以源码为准，并记录适配决策。
4. 交付时输出：修改摘要、关键设计决策、测试命令与结果、已知限制、下一步建议（不擅自实现下一步）。
5. 提交策略：MVP-0 开发期间不做中间提交，整个 MVP-0 完成后统一提交；任何提交与推送都需用户明确要求。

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

Python 解释器：`D:\Anoconda\envs\researchflow\python.exe`（下文记为 `$PY`）。

```powershell
# 安装依赖（需管理员权限；缓存与临时目录必须在 D 盘）
$env:CONDA_PKGS_DIRS = "D:\Anoconda\pkgs"; $env:PIP_CACHE_DIR = "D:\pip\cache"
$env:TEMP = "D:\softlink\Temp\UserTemp"; $env:TMP = $env:TEMP
& $PY -m pip install -r requirements.txt -r requirements-researchflow.txt pytest pytest-asyncio

# 断网测试（上游基线：见 docs/researchflow/UPSTREAM_BASELINE.md）
# 首次需联网跑一次全量以预热 tiktoken o200k 缓存，否则多 6 个失败
$env:CUSTOM_TIKTOKEN_CACHE_DIR = "D:\cache\tiktoken"
$env:GPTR_BLOCK_NETWORK = "1"
& $PY -m pytest tests -q -p no:cacheprovider -o addopts=""              # 全量：394 上游 passed + ResearchFlow，16 个已知失败
& $PY -m pytest tests/researchflow -q -p no:cacheprovider -o addopts=""  # ResearchFlow 单元测试

# 容器化部署：一条命令起全栈（app + mysql + redis + qdrant，迁移自动跑）
docker compose -f docker-compose.researchflow.yml up -d --build --wait
docker compose -f docker-compose.researchflow.yml exec app python scripts/demo_e2e.py --no-paid  # 免费演示
docker compose -f docker-compose.researchflow.yml exec app python scripts/demo_e2e.py --yes      # 完整（付费）
# 详见 docs/researchflow/DEPLOYMENT.md；.env 保持宿主形态，容器专用值由 compose 覆盖

# 本机开发：只起基础设施，应用跑在宿主（凭据在 .env）
docker compose -f docker-compose.researchflow.yml up -d --wait mysql redis qdrant
& $PY -m alembic -c researchflow/persistence/alembic.ini upgrade head
& $PY -m researchflow        # http://127.0.0.1:8000 ；上游 UI 与 /ws 仍在同一端口

# 集成测试（需上面的 MySQL/Redis；凭据取自环境变量，不读 .env）
$env:RF_INTEGRATION = "1"
$env:MYSQL_HOST = "127.0.0.1"; $env:MYSQL_PORT = "3306"; $env:MYSQL_USER = "researchflow"
$env:MYSQL_PASSWORD = "<.env 中的值>"; $env:MYSQL_ROOT_PASSWORD = "<.env 中的值>"
$env:REDIS_URL = "redis://127.0.0.1:6379/1"; $env:QDRANT_URL = "http://127.0.0.1:6333"
Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue   # 否则会覆盖测试自建的库
& $PY -m pytest tests/researchflow/integration -q -p no:cacheprovider -o addopts=""
```

集成测试每次自建一个一次性数据库（`researchflow_it_<随机>`）并在结束后删除，**排序规则直接读 `docker-compose.researchflow.yml` 的 `--collation-server`**，保证与部署库一致——手工建库导致配置漂移，曾使集成测试全绿而生产报 MySQL 1267。因此需要 `MYSQL_ROOT_PASSWORD` 建库授权；不会碰 `researchflow` 主库。

## 开发环境

- Windows 原生 Python 3.11（与上游 `.python-version` 一致），环境 `D:\Anoconda\envs\researchflow`；不要使用或修改 `yolo` 等其他 conda 环境。
- 基础设施（MySQL、Redis、Qdrant）使用 Docker Desktop，数据盘位于 `E:\docker`。
- **禁止向 C 盘安装软件包、写缓存或数据**；新增工具若默认缓存到用户目录（如 tiktoken、HuggingFace），需通过环境变量指向 D/E 盘。
- 终端命令可能在 PowerShell 或 Git Bash 中执行，注意语法差异；代码中路径处理使用 `pathlib`，保持跨平台。
- 文件使用 LF 换行与 UTF-8 编码。用 Python 脚本改文件时必须显式传 `newline=""`（或改用 Write/Edit、sed）：Windows 上 `pathlib.write_text` 会把换行转成 CRLF，曾因此把 CRLF 提交进仓库。`.gitattributes` 已对本项目路径强制 LF。
