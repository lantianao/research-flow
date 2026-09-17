# 上游文件修改登记

所有对 GPT Researcher 上游文件的修改（修改、移动、删除）必须登记在此，便于同步上游时逐项检查冲突。新增的 ResearchFlow 文件（`researchflow/`、`tests/researchflow/`、`docs/researchflow/` 等）不需要登记。

代码中的修改处附近需加注释 `# researchflow: <原因>`（非代码文件无法注释时，仅在此登记）。

| 日期 | 上游文件 | 修改类型 | 原因 | 同步冲突处理 | 可向上游提 PR |
|---|---|---|---|---|---|
| 2026-09-16 | `README.md` | 替换 | 根 README 改为 ResearchFlow 项目说明；上游原文移至 `docs/researchflow/UPSTREAM_README.md` | 保留本项目版本；将上游变化同步到 `UPSTREAM_README.md` | 否 |
