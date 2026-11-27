# 部署指南

一条命令起全栈：应用 + MySQL + Redis + Qdrant，迁移自动执行。本文档面向**第一次接触这个仓库的人**。

## 前置条件

| 项 | 要求 |
|---|---|
| Docker | Docker Desktop，Compose **≥ 2.1.1**（`--wait` 需要）。`docker compose version` 查看 |
| 磁盘 | 应用镜像约 1 GB + 基础设施镜像约 1 GB + 数据卷。Windows 上 Docker 数据盘位置见 ADR-011（本项目用 `E:\docker`） |
| 凭据 | OpenAI API Key、Tavily API Key（研究步骤需要）。不填也能起来，但付费步骤会失败 |

不需要本机 Python——演示脚本在容器里跑。

## 启动

```bash
cp .env.example .env
# 编辑 .env，至少填这五项：
#   RF_API_KEY           任意随机字符串，调用 API 时作 Bearer Token
#   MYSQL_PASSWORD       任意强密码（见下方「密码里的 $」）
#   MYSQL_ROOT_PASSWORD  同上，另取一个
#   OPENAI_API_KEY       sk-...
#   TAVILY_API_KEY       tvly-...

docker compose -f docker-compose.researchflow.yml up -d --build --wait
```

`--wait` 会等到所有服务 healthy 才返回。首次构建约 3–6 分钟。

验证：

```bash
curl -s http://127.0.0.1:8000/health/ready
# {"status":"ok","checks":{"mysql":"ok","redis":"ok","qdrant":"ok"}}
```

- 上游 Web UI：<http://127.0.0.1:8000/>
- OpenAPI 文档：<http://127.0.0.1:8000/docs>
- ResearchFlow API：`/api/v1/*`，需要 `Authorization: Bearer <RF_API_KEY>`

## 端到端演示

```bash
# 不做研究：健康检查、Skill 注册表、缓存统计、幂等性
# （幂等性要真的 POST 两次，创建出的任务会被立即取消）
docker compose -f docker-compose.researchflow.yml exec app python scripts/demo_e2e.py --no-paid

# 完整：再加文档索引、真实研究、SSE 断线重连、取消、清理
docker compose -f docker-compose.researchflow.yml exec app python scripts/demo_e2e.py --yes
```

完整模式会调用真实付费 API（约 0.01–0.06 美元，取决于工作流与模型）。脚本结束会打印每步耗时与服务端报告的总成本。

## 配置：`.env` 保持宿主形态，compose 负责覆盖

**不要为了容器去改 `.env`。** 它是给本机开发用的，容器里有几个值必须不同，已在 compose 的 `environment` 里统一覆盖：

| 变量 | `.env` 里的值 | 容器里的值 | 为什么 |
|---|---|---|---|
| `RF_HOST` | `127.0.0.1` | `0.0.0.0` | 容器内只听回环就无法从发布端口访问 |
| `MYSQL_HOST` | `127.0.0.1` | `mysql` | 走 compose 网络的服务名 |
| `MYSQL_PORT` | 宿主发布端口 | `3306` | 同一个变量两种含义：`ports:` 用它发布到宿主，`Settings.mysql_port` 用它连接。容器侧钉死 3306 |
| `REDIS_URL` | `redis://127.0.0.1:6379/0` | `redis://redis:6379/0` | 同上 |
| `QDRANT_URL` | `http://127.0.0.1:6333` | `http://qdrant:6333` | 同上 |
| `DATABASE_URL` | 可能被设置 | `""` | 它在 `resolved_database_url()` 里优先级最高，会盖掉 `MYSQL_HOST` |
| `CUSTOM_TIKTOKEN_CACHE_DIR` | `D:\cache\tiktoken` | `/app/.cache/tiktoken` | Windows 路径。该变量由 litellm 读取，本项目代码不读 |
| `SCRAPER` | 未设置 | `bs` | 浏览器类抓取器会在运行时以非 root 身份 `pip install` 并失败 |

其余变量（API Key、模型选择、各类上限）从 `.env` 原样透传。

额外的容器专用开关：

- `RF_MOUNT_UPSTREAM=false` —— 只提供 ResearchFlow API，不挂载上游 UI 与 `/ws`。
- `MCP_ENABLED=false` —— 离线环境用。MCP 工具发现是启动期网络调用，失败虽被吞掉不会挡启动，但会让启动多等一个 DNS/TCP 超时。
- `LOG_LEVEL=DEBUG` —— 默认 INFO。

## 服务与启动顺序

```
mysql ──healthy──┐
                 ├──> migrate ──completed──> app
redis ──healthy──┤                            │
qdrant ─healthy──┘                            └──> 127.0.0.1:8000
```

`migrate` 是一次性服务，跑完 Alembic 升级链就退出。它**失败会挡住 app 启动**，而不是和它赛跑。

```bash
docker compose -f docker-compose.researchflow.yml logs migrate   # 看升级链
docker compose -f docker-compose.researchflow.yml logs -f app    # 跟随应用日志
```

> LangGraph 的 checkpoint 表**不归 Alembic 管**，由应用启动时的 `saver.setup()` 创建。所以 `migrate` 成功不等于 schema 完整——首次启动必须能连上可写的数据库。

## 数据与卷

| 卷 | 内容 | `down -v` 后 |
|---|---|---|
| `mysql-data` | 任务、运行、步骤、报告、文档、Skill 注册、Checkpoint | 全部丢失 |
| `redis-data` | 事件流、缓存、幂等记录 | 丢失（可重建） |
| `qdrant-data` | 向量索引 | 丢失（可由文档重建） |
| `app-outputs` / `app-data` | 上游 UI 生成的文件与报告索引 | 丢失 |
| `tiktoken-cache` | 分词器编码缓存 | 丢失（下次联网重新下载） |

```bash
docker compose -f docker-compose.researchflow.yml down      # 停服务，数据保留
docker compose -f docker-compose.researchflow.yml down -v   # 连数据卷一起删，回到空白
```

MySQL 的备份与恢复步骤尚未编写，见 DESIGN 第 29 节。

## 常见问题

- **端口 8000 被占用**：宿主也跑着 `python -m researchflow`，或上游的 `docker-compose.yml` 正在运行（它也发布 8000）。用 `RF_PORT=8001` 换一个发布端口，或停掉另一个。
- **密码里的 `$`**：Compose 会对 YAML 和 `env_file` 的内容做 `${}` 插值（v2.24 起），密码里的 `$` 会被吃掉。用纯字母数字密码，或写成 `$$`。
- **`app` 一直 unhealthy**：先看 `logs app`。最常见是 `RF_API_KEY` 没填（应用会直接拒绝启动）。健康检查有 90 秒宽限期，因为启动时要做 MCP 工具发现。
- **改了代码没生效**：`up` 不会自动重建镜像，加 `--build`。

## 已知限制

- **单进程**：`InProcessTaskRunner`、孤儿回收与 SSE 发布都假设单进程，**永远不要加 `--workers > 1`**。配合 `restart: unless-stopped`，崩溃后运行中的任务会被恢复恰好一次（`MAX_RESUMES=1`，ADR-013 的 at-least-once 语义）——同一份报告出现两次是预期行为，不是 bug。
- **容器内无 PDF 导出**：`weasyprint` 需要 `libpango`/`libcairo` 等系统库，slim 镜像未装（约 40 MB）。DOCX 与 Markdown 导出正常。
- **无浏览器抓取**：镜像不含 chromium/firefox，只支持 `SCRAPER=bs`（上游默认）。
- **只听回环**：所有端口都发布到 `127.0.0.1`（ADR-012）——上游挂载的路由没有鉴权。要对外暴露必须自己加反向代理与鉴权。

## 本机开发（不用容器）

```powershell
docker compose -f docker-compose.researchflow.yml up -d --wait mysql redis qdrant
python -m pip install -r requirements.txt -r requirements-researchflow.txt
python -m alembic -c researchflow/persistence/alembic.ini upgrade head
python -m researchflow
```

这条路径不受容器化影响，`.env` 的宿主形态值正是为它准备的。
