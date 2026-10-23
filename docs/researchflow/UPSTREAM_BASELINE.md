# 上游基线

记录 ResearchFlow 所基于的 GPT Researcher 版本。每次同步上游后追加一条记录，不删除历史。

## 当前基线

| 项目 | 值 |
|---|---|
| 上游仓库 | https://github.com/assafelovic/gpt-researcher |
| Fork 仓库 | https://github.com/lantianao/research-flow |
| 分支 | `main` |
| Commit | `6f998577d547b1e54ec662dac63583aa11e3b84b` |
| Commit 日期 | 2026-08-23 |
| Commit 说明 | Merge pull request #2079 from assafelovic/feat/retriever-requires-scraping |
| 最新 Git Tag | `v3.6.1`（与该 commit 同日） |
| `pyproject.toml` 版本 | `gpt-researcher` 0.14.7 |
| Python 版本 | 3.11（`.python-version`） |
| 许可证 | Apache-2.0 |
| 引入日期 | 2026-09-16 |

## 环境

- Python：`D:\Anoconda\envs\researchflow`（3.11.16）
- 安装命令：`pip install -r requirements.txt pytest pytest-asyncio`（管理员权限；`pip check` 无冲突）
- 关键版本：langchain-core 1.6.3、langchain-openai 1.6.2、openai 2.54.0、numpy 2.2.6、pytest 9.1.1、pytest-asyncio 1.4.0

## 上游测试基线（2026-09-16）

命令：`GPTR_BLOCK_NETWORK=1 python -m pytest tests -q -p no:cacheprovider -o addopts=""`

| 结果 | 数量 |
|---|---:|
| passed | 394 |
| failed | 16 |
| skipped | 2 |

已知失败（均为上游问题，与 ResearchFlow 无关）：

| 类型 | 数量 | 测试 | 说明 |
|---|---:|---|---|
| 测试间污染 | 14 | `test_quick_search.py`（5）、`test_quick_search_summary_context.py`（1）、`test_searchapi_missing_keys.py`（2）、`test_semantic_scholar_retriever.py`（3）、`test_serper_retriever.py`（2）、`test_websocket_manager.py`（1） | 单文件运行全部通过；全量运行时失败，疑似前序测试替换 `sys.modules` 中的 `gpt_researcher.utils` 未还原 |
| 需要真实凭据 | 2 | `test_logging_output.py::test_log_output_file`、`test_researcher_logging.py::test_researcher_logging` | 实际调用 OpenAI，缺少 `OPENAI_API_KEY` 时失败 |

注意：`test_costs.py`、`test_estimate_llm_cost_none.py` 中 6–7 个测试需要 tiktoken 的 `o200k_base` 编码文件（gpt-5 系列使用）。全量运行时 litellm 被 import，会把 `TIKTOKEN_CACHE_DIR` 指向自身包内的只读目录（仅含 `cl100k_base`），导致断网下尝试下载 `o200k_base` 而失败——单独运行这两个文件时不 import litellm，缓存落在临时目录，因而通过。

解决方式：设置 `CUSTOM_TIKTOKEN_CACHE_DIR`（litellm 唯一认可的覆盖变量，`TIKTOKEN_CACHE_DIR` 会被其覆盖），并联网跑一次**全量**测试预热：

```powershell
$env:CUSTOM_TIKTOKEN_CACHE_DIR = "D:\cache\tiktoken"
& $PY -m pytest tests -q -p no:cacheprovider -o addopts=""     # 联网预热（仅首次）
$env:GPTR_BLOCK_NETWORK = "1"
& $PY -m pytest tests -q -p no:cacheprovider -o addopts=""     # 断网复测
```

ResearchFlow 加入后的回归判断标准：上游测试 passed ≥ 394，且 failed 集合不超出上表。

## Web Research 性能与成本基线（2026-09-18）

通过 ResearchFlow MVP-0 的 `POST /api/v1/tasks` 端到端运行一次真实研究（`report_type=research_report`、`report_source=web`）。

| 项 | 值 |
|---|---|
| 查询 | "What is Redis Streams used for? Answer briefly." |
| 模型 | `openai:gpt-5.6-luna`（FAST/SMART/STRATEGIC 均为该模型） |
| 检索器 | Tavily |
| 端到端延迟 | 44.7 s（`agent_runs.latency_ms` = 44718） |
| 成本 | 0.0586 USD（`GPTResearcher.get_costs()`） |
| 报告规模 | 18346 字符，17 个来源 |
| 存储 | zlib 压缩 18350 → 6078 字节（33%） |
| 事件数 | 106（其中 `report.delta` 94 条） |

抓取降级：3 个 medium.com 链接返回 HTTP 403，上游跳过后仍用其余来源完成报告——属于上游正常降级行为。

该组数据是 Phase 4（缓存）与后续性能优化的对比基准；更换模型、检索器或报告类型后需重新测量。

## Phase 2 编排基线（2026-10-14）

两种工作流各跑一次真实查询（`gpt-5.6-luna` + Tavily，真实 MySQL/Redis + MySQL Checkpointer）。

| 项 | ReAct | Plan-and-Execute |
|---|---|---|
| 查询 | "What is the default consumer group behaviour of Redis Streams XREADGROUP?" | "Compare Redis Streams and Apache Kafka for event-driven microservices" |
| 路由 | 规则：短的单一事实问题（confidence 1.0） | 规则：请求对比/结构化研究 |
| 端到端延迟 | 17.8 s | 62.5 s |
| 报告规模 | 918 字符 / 5 个来源 | 59107 字符 / 31 个来源 |
| 执行路径 | agent → web_search → agent → fetch_page → agent(final) → finalize | planner(3 子问题) → 3×execute_step 并行 → finalize |
| 工具调用 | `web_search` 2125 ms、`fetch_page` 313 ms，均 succeeded | 无（子问题走上游完整研究） |
| 事件数 | 20（含 2×tool.called/completed） | 273（含 250 条 report.delta、3 次 research.started/completed、心跳） |
| 记录成本 | 0.0091 USD | 0.0118 USD |

并行证据：三个 `execute_step` 的 `started_at` 同为 `03:38:40.20x`，各耗时 51–58 s；串行执行需 150 s 以上。

**成本数字的口径说明**：上述两次运行发生在"上游子问题成本未计入"的修复之前，Plan-and-Execute 的 0.0118 USD 只包含编排层（router/planner/agent）的 LLM 调用。修复后 `cost_usd` = 编排层成本 + 各子问题上游研究成本之和；按 MVP-0 的单次研究成本 0.0586 USD 估算，同类 3 子问题任务的真实成本约 0.18–0.20 USD。下次冒烟时重新测量并更新本表。

Tavily 搜索额度：ReAct 1 次；Plan-and-Execute 约 10–20 次（每个子问题由上游生成多个子查询）。

## Phase 0 待补充

- [x] 上游依赖安装方式与实际成功的安装命令
- [x] 上游测试在 `GPTR_BLOCK_NETWORK=1` 下的通过/失败/跳过数量
- [x] Web Research 运行结果与成本基线（见上节）
- [ ] Local Research 与 MCP 示例的运行结果 —— 按 ADR-016 转为可选（DESIGN §29），不作为任何阶段的完成标准

## 同步历史

| 日期 | 从 commit | 到 commit | 同步分支 | 备注 |
|---|---|---|---|---|
| 2026-09-16 | — | `6f998577` | — | 初始 Fork |
