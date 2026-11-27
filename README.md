# ResearchFlow

> **ResearchFlow — Agentic Deep Research Platform**  
> Python · LangGraph · FastAPI · MySQL · Redis · Qdrant · MCP · Hybrid RAG · SSE · Docker

ResearchFlow 基于 [GPT Researcher](https://github.com/assafelovic/gpt-researcher) 二次开发（GitHub Fork），目标是把 Deep Research 场景改造成更接近生产系统的 AI Agent 后端：可路由、可持久化、可恢复、可观测。

> **项目状态：Phase 0–7 已实现**——任务 API 与 SSE、LangGraph 自适应工作流与 MySQL Checkpoint、Hybrid RAG、三层缓存、MCP Skill Registry、容器化部署。完整设计见 [docs/researchflow/DESIGN.md](docs/researchflow/DESIGN.md)，待办与可选增强见其第 29 节。

## 核心能力

- **自适应工作流**：根据任务复杂度在 ReAct、Plan-and-Execute、Plan-and-Execute + Reflection 之间路由，决策可审计。
- **Hybrid RAG**：Web 检索 + 本地知识库；Dense + BM25（支持中文分词）+ RRF 融合 + Reranker，引用可回溯到证据。
- **MCP Skill 编排**：版本化 Skill Manifest，先选 Skill 再选 Tool，带权限、限流与审计。
- **多层缓存**：LLM Exact、Tool、Retrieval Cache，基于版本的失效与防击穿。
- **持久任务与可恢复事件**：MySQL 保存任务、运行、步骤与 Checkpoint；Redis Streams + SSE 支持断线续传。
- **可靠性**：超时、重试分类、降级、取消与幂等创建。
- **评估与观测**：检索指标、引用质量、延迟、Token 与缓存命中率。

## 架构概览

```mermaid
flowchart TB
    UI["Client / Web UI"] --> API["FastAPI Task API"]
    API --> RUNNER["TaskRunner"]
    RUNNER --> ORCH["LangGraph Orchestrator"]
    ORCH --> SKILL["Skill Router"]
    SKILL --> MCP["MCP Tools"]
    SKILL --> RAG["Hybrid RAG"]
    SKILL --> NATIVE["GPT Researcher Adapter"]
    ORCH --> LLM["LLM Gateway"]
    API --> EVENT["SSE Event Gateway"]
    ORCH --> EVENT
    ORCH --> REDIS["Redis"]
    ORCH --> MYSQL["MySQL"]
    RAG --> QDRANT["Qdrant"]
```

## 关键技术决策

| 领域 | 选择 |
|---|---|
| 开发方式 | Fork GPT Researcher，通过 Adapter 复用上游能力 |
| 检索索引 | Qdrant（Dense + Sparse），应用层 RRF |
| 任务执行 | MVP 进程内 asyncio，后续迁移 arq |
| 持久化 | MySQL（SQLAlchemy 2.x async + Alembic），含 LangGraph Checkpoint 与压缩内容存储 |
| 缓存 / 事件 | Redis 7（Cache、Streams、取消信号） |
| 认证 | MVP 单用户静态 API Key |

决策理由与约束见 [docs/researchflow/DESIGN.md 第 3 节](docs/researchflow/DESIGN.md#3-架构决策记录adr)。

## 路线图

| 阶段 | 内容 | 状态 |
|---|---|---|
| Phase 0 | Fork、跑通上游、Baseline 与 Adapter Mapping | 已完成 |
| Phase 1 | MVP-0 纵向切片：任务 API → 上游研究 → Redis Stream + SSE → 报告查询 | 已完成 |
| Phase 2 | 统一 LangGraph 编排：ReAct、Plan-and-Execute、Router、MySQL Checkpoint | 已完成 |
| Phase 3 | Hybrid RAG：Ingestion、Qdrant、BM25 + Dense + RRF | 已完成 |
| Phase 4 | 多层缓存 | 已完成 |
| Phase 5 | MCP Skill Registry | 已完成 |
| Phase 6 | Reflection、Observability、Eval 门禁 | 可选增强（DESIGN §29） |
| Phase 7 | 容器化部署与端到端演示 | 已完成（arq Worker 转为可选） |

## 快速开始

### A. Docker，一条命令

```bash
cp .env.example .env   # 填写 RF_API_KEY、MYSQL_PASSWORD、MYSQL_ROOT_PASSWORD、OPENAI_API_KEY、TAVILY_API_KEY
docker compose -f docker-compose.researchflow.yml up -d --build --wait
```

应用 + MySQL + Redis + Qdrant 一起启动，数据库迁移自动执行。

- 健康检查：<http://127.0.0.1:8000/health/ready>
- OpenAPI：<http://127.0.0.1:8000/docs>
- 上游 Web UI：<http://127.0.0.1:8000/>

端到端演示（加 `--no-paid` 则不做研究，只验证接口、幂等性与降级）：

```bash
docker compose -f docker-compose.researchflow.yml exec app python scripts/demo_e2e.py --yes
```

详见 [docs/researchflow/DEPLOYMENT.md](docs/researchflow/DEPLOYMENT.md)。

### B. 本机开发

```bash
cp .env.example .env
pip install -r requirements.txt -r requirements-researchflow.txt
docker compose -f docker-compose.researchflow.yml up -d --wait mysql redis qdrant
python -m alembic -c researchflow/persistence/alembic.ini upgrade head
python -m researchflow   # http://127.0.0.1:8000/api/v1/tasks
```

## 文档

- [docs/researchflow/DESIGN.md](docs/researchflow/DESIGN.md)：完整设计、ADR、API 契约与实施路线
- [docs/researchflow/DEPLOYMENT.md](docs/researchflow/DEPLOYMENT.md)：部署、配置覆盖规则、运维与已知限制
- [docs/researchflow/UPSTREAM_BASELINE.md](docs/researchflow/UPSTREAM_BASELINE.md)：上游基线版本
- [docs/researchflow/UPSTREAM_CHANGES.md](docs/researchflow/UPSTREAM_CHANGES.md)：对上游文件的修改登记
- [docs/researchflow/UPSTREAM_README.md](docs/researchflow/UPSTREAM_README.md)：GPT Researcher 原 README
- [CLAUDE.md](CLAUDE.md)：AI Coding Agent 工作规则

## 致谢与许可

本项目基于 [GPT Researcher](https://github.com/assafelovic/gpt-researcher) 修改，遵循上游 [Apache-2.0 许可证](LICENSE) 并保留其版权声明。
