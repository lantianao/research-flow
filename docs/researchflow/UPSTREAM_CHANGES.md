# 上游文件修改登记

所有对 GPT Researcher 上游文件的修改（修改、移动、删除）必须登记在此，便于同步上游时逐项检查冲突。新增的 ResearchFlow 文件（`researchflow/`、`tests/researchflow/`、`docs/researchflow/` 等）不需要登记。

代码中的修改处附近需加注释 `# researchflow: <原因>`（非代码文件无法注释时，仅在此登记）。

| 日期 | 上游文件 | 修改类型 | 原因 | 同步冲突处理 | 可向上游提 PR |
|---|---|---|---|---|---|
| 2026-09-16 | `README.md` | 替换 | 根 README 改为 ResearchFlow 项目说明；上游原文移至 `docs/researchflow/UPSTREAM_README.md` | 保留本项目版本；将上游变化同步到 `UPSTREAM_README.md` | 否 |
| 2026-09-16 | `gpt_researcher/llm_provider/generic/base.py` | 修改 | 在 `NO_SUPPORT_TEMPERATURE_MODELS` 与 `SUPPORT_REASONING_EFFORT_MODELS` 中加入默认 LLM `gpt-5.6-luna`（GPT-5 系列仅接受默认 temperature；支持 reasoning_effort）。测试：`tests/researchflow/unit/test_llm_model_support.py` | 若上游已加入该模型则删除本项目的两行；否则保留并合并列表 | 是 |
| 2026-10-23 | `.env.example` | 追加 | 文件末尾追加 Skills & MCP 分节（MCP 开关、allowlist、GitHub MCP URL、PAT 空值、两阶段上限） | 保留上游变更，ResearchFlow 分节保持在文件末尾 | 否 |
| 2026-10-18 | `.env.example` | 追加 | 文件末尾追加 Cache 分节（三类缓存开关与 TTL），全部为默认值 | 保留上游变更，ResearchFlow 分节保持在文件末尾 | 否 |
| 2026-10-16 | `.env.example` | 追加 | 文件末尾追加 Hybrid RAG 分节（Qdrant、Embedding、分块与检索参数、Reranker 开关），全部为默认值或占位值 | 保留上游变更，ResearchFlow 分节保持在文件末尾 | 否 |
| 2026-09-16 | `.env.example` | 追加 | 文件末尾追加 ResearchFlow 分节（API Key、MySQL/Redis、运行参数、tiktoken 缓存目录），全部为空值或示例值 | 保留上游变更，将 ResearchFlow 分节保持在文件末尾 | 否 |
