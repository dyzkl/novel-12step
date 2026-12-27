# Changelog

## v1.0.3 — 2026-12-27

- **修复 WorkBuddy 平台解析失败（目录层级超限）**：平台实测只支持「根目录/二级目录/文件」，`scripts/prompts/*.txt` 的三级路径被拒。将三份提示词上移为 `scripts/audit.txt`、`scripts/revise.txt`、`scripts/write_five_element.txt`，并更新 `scripts/config.json.prompt_files` 为同目录文件名；提示词内容、脚本逻辑不变。
- 其余功能同 v1.0.2（其作者/版权元数据已按开发者公开昵称「符文灵动」对齐）。`version` 升至 `1.0.3`。

## v1.0.2 — 2026-12-27

- **上架前元数据对齐**：WorkBuddy 开发者公开昵称为「符文灵动」；`SKILL.md` 的 `author` 由 `dengy` 改为 `符文灵动`，`LICENSE` 版权行与 README 许可声明同步。`version` 升至 `1.0.2`。
- 功能、脚本、配置、提示词、模板与 v1.0.1 完全相同；58 组 selftest 与 47 项发布回归不变。

## v1.0.1 — 2026-12-27

产品化与交付安全修复（不改变 12 步方法与既有 58 组 selftest 口径）：

- **数据根迁出技能安装目录**：默认写到 `<工作区>/小说12步/novel_flow/projects/<工程>`；支持 `NOVEL_FLOW_HOME`；旧 `scripts/projects` 仅按名兼容读取，新工程一律写新数据根；`init`/`doctor` 显示数据根。
- **新增 `doctor` 子命令**：检查 Python、配置/提示词、数据目录可写性，只读探测 Ollama `/api/tags` 并报告 writer/auditor/reviser 与 daily/pinnacle/audit 就绪情况；支持 `--json`、`--no-ollama`、`--require-model`。
- **纠正运行时口径**：README/SKILL 明确只有 `run` 与 `audit` 需要写作模型；`audit` 实际调用审计模型，不再列为无模型命令。
- **`run` 真实入账门槛**：残余问题 / `needs_human` / 模型审计非 pass 时退出码为 `4`；只写 `审计/未过稿_*` 与审计 JSON（`accepted:false`），不写 `正文/`、不增 ledger；`state.current.已入账=false`。
- **门禁确认**：删除 `set-gates --accept` 一键全选；改为单门禁 `--gate ... --value true --author-confirmed`，无确认标志拒绝设 `true`，并在 `state.json.gate_audit` 留痕。
- **手册瘦身**：`SKILL.md` 386→327 行；§10 外部对标与模型实测移入 `references/benchmark.md`（默认不读）；删除未随包交付的 xlsx / 生成执行表.py / 融合评估说明 / 新对话自动启动指南等引用，更新工作台模板与自检口径说明。
- **公开发布**：增加 MIT `LICENSE`；GitHub 仓库 https://github.com/dyzkl/novel-12step 与 v1.0.1 Release 同步提供源码与压缩包。
- **兼容性**：目录结构与 frontmatter 的 8 项必填字段保持；既有命令与 58 组 selftest 不变。版本号升至 `1.0.1`。
