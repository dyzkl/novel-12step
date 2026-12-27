# 长篇小说 12 步流程控制器 · novel-12step v1.0.3

> 仓库：[github.com/dyzkl/novel-12step](https://github.com/dyzkl/novel-12step) · 许可证：MIT

面向 20 万字以上长篇连载的 AI 写作流程控制器：12 步流程、五条铁律、场景块粒度、确定性扫描、证据哈希、离线工作台。作者始终拍板；脚本只判可计算项，不判文学质量或事实真伪。

## 环境要求

- **Python 3.9 或更高**（已在 Windows + Python 3.12.10 验证；仅标准库，无需 pip 安装）。
- **本机 Ollama 可选，但只对 `run` 和 `audit` 是必需**：默认地址 `http://localhost:11434`，默认模型见 `scripts/config.json`（writer/reviser `qwen3:8b`、auditor `qwen3.5:9b`，可按本机已装模型修改配置）。
- 无需联网、无第三方 Python 依赖、无遥测。除本机 Ollama 外，脚本不访问网络。

## 三步上手

在**工作区根目录**执行（下面用 `python scripts/novel_flow.py` 代指技能包里的脚本；实际路径是 `<技能安装目录>/scripts/novel_flow.py`）。

```bash
# 1. 机械回归：不调用模型
python scripts/novel_flow.py selftest          # 58 项回归，全 PASS 返回 0

# 2. 环境预检：Python、数据目录可写、提示词、本机 Ollama 与模型
python scripts/novel_flow.py doctor             # 只探测，不生成正文；可加 --json / --no-ollama / --require-model

# 3. 新建工程，然后写第一章
python scripts/novel_flow.py init --project mybook --title "我的书"
# 编辑数据根下 projects/mybook/tasks/task_example.json：三件事 / 人物三栏 / 上一段200字 / 作者真相 / 读者已知 / 活跃伏笔
python scripts/novel_flow.py compile --project mybook --task task_example.json
python scripts/novel_flow.py run --project mybook --task task_example.json --mode daily
```

`doctor` 的退出码：`0` 机械条件通过（加 `--require-model` 时还要求模型全部就绪），`1` 有失败项。默认情况下 Ollama 不可达只报警告，因为 16 个机械/文档命令仍可用。

## 数据写在哪（v1.0.1 已改为工作区）

**默认数据根：`<当前工作区>/小说12步/novel_flow/`，工程在 `projects/<工程>/` 下。**

- 不再默认写入技能安装目录；安装目录可只读，升级或卸载技能不会带走小说数据。
- 要固定数据位置，在工作区根目录设环境变量 `NOVEL_FLOW_HOME`；它指向**数据根**（其下应有 `projects/`）：
  - PowerShell：`$env:NOVEL_FLOW_HOME = "D:\novel_data"`，然后 `python scripts/novel_flow.py init --project mybook`
  - bash：`export NOVEL_FLOW_HOME="$HOME/novel_data"`
- `doctor` 会打印当前数据根、来源（环境变量或工作区默认）和可写性。请固定在工作区根目录运行，或始终设置 `NOVEL_FLOW_HOME`。
- `--project` 也接受绝对路径（例如 `--project D:\novel_data\projects\mybook`），此时直接使用该工程目录。
- 旧 v1.0.0 工程若仍在 `<脚本目录>/projects/`，按名读取时仍兼容回落；**新工程不会写回旧目录**。若要继续用旧工程，可设 `NOVEL_FLOW_HOME` 到其数据根，或自行把 `projects/` 迁到新数据根后使用。

## 命令与模型依赖（请以本节为准）

| 需要本地 Ollama | 不调用写作模型（16 个） |
|---|---|
| `run`：写手 + 修订员；`--mode pinnacle` 还需审计员 | `init` `set-gates` `status` `doctor` `compile` `consistency` `evidence` `journal` `scout` `continuity` `originality` `cascade` `structure` `snapshot` `reconcile` `selftest` |
| `audit`：审计员模型（v1.0.1 中**不是**无模型命令） | 以上均不生成正文；`doctor` 只读探测 Ollama 的 `/api/tags` |

模型名与参数在 `scripts/config.json`。`doctor` 会分别报告 `run --mode daily`、`run --mode pinnacle`、`audit` 是否就绪；缺模型时 `run` / `audit` 会失败，其余命令照常。

## 作者门禁（v1.0.1 已移除一键全选）

三项写前门禁默认全 `false`。**AI 不得代替作者勾选**；作者在对话中逐项明确回答「确认/同意」后，才可逐项设置：

```bash
python scripts/novel_flow.py set-gates --project mybook \
  --gate "上章状态卡入账" --value true --author-confirmed
# 另两项门禁名：长期约束已确认 / 活跃伏笔≤7
```

- 没有 `--author-confirmed` 时设置为 `true` 会被拒绝（退出码 1），门禁保持 `false`。
- 旧的 `--accept` 已**删除**，传它会由参数解析直接报错（退出码 2）。
- 每次设置都会在 `state.json` 的 `gate_audit` 中追加时间、门禁名、值和 `author_confirmed` 记录。
- 命令行只能记录“已加确认标志”，不能验证屏幕前是谁；因此 SKILL 仍要求模型先取得作者明确确认，禁止自行加该标志。

## `run` 的入账语义（v1.0.1 已修复）

| 结果 | 退出码 | 写什么 | 是否入账 |
|---|---:|---|---|
| 无问题、无需人工复核 | `0` | `正文/第NNN章_场景NN.md`、`审计/第NNN章_场景NN_自检块.txt`、审计 JSON；ledger 追加一条 | 是 |
| 修订次数用尽仍有问题，或 pinnacle 模型审计无法确认/解析失败 | `4` | 仅 `审计/未过稿_第NNN章_场景NN.md`、自检块、审计 JSON（`accepted:false`）；`state.current.已入账=false` | **否**，不写 `正文/`，不增 ledger |

- `state.current.写后扫描` 会标「未过：…」，下一章续写仍被承接门拦截；可修正后重跑当前章。
- `audit` JSON 的 `accepted` 字段是本次 `run` 是否入账的依据；模型审计解析失败标 `needs_human:true`，绝不猜测通过。
- 其他常用退出码：`2` = `needs_input` / 门禁未放行 / 参数错误；`3` = `run` 的承接或章号门拦截；`1` = 各 `--require` 类检查未过或 `doctor` 有失败项。

## 工作台与跨会话交接

- `templates/AI写小说_12步执行工作台.html` 是单文件离线工作台，浏览器直接打开；数据在本机浏览器 `localStorage`。建议复制到工作区 `小说12步/` 下使用。
- 点「导出冷启动包」保存为 `小说12步/新对话_冷启动包.md`；新会话先读它（或直接贴第一句）。也可导出 `AI写小说_工作台备份.json`、`AI写小说_当前进度.md`。
- **工作台与 CLI 是两套本地状态**：工作台用浏览器 localStorage，CLI 用数据根下 `projects/<工程>/state.json`；两者不会自动同步，跨用时要显式导出/回填。跨会话的正式交付以工作台导出的冷启动包 + CLI 状态为准。

## 技能包内容

```
novel-12step/
├── SKILL.md                    # 默认操作手册（386→327 行；外部对标长文已移出）
├── README.md
├── CHANGELOG.md
├── LICENSE                     # MIT
├── avatar.png
├── references/benchmark.md     # 外部对标与模型实测留档，默认不读
├── scripts/novel_flow.py       # 18 个子命令（新增 doctor）
├── scripts/config.json
├── scripts/{audit,revise,write_five_element}.txt   # 提示词直接放在 scripts/，无三级目录
└── templates/AI写小说_12步执行工作台.html
```

## 使用边界

- 确定性脚本只判可计算项（字数、段落、词面、哈希、证据引用、连续性线索），不判断事实真伪与文学质量。
- 质检官只提意见不改写正文；改稿由修订流程或人工完成。
- 合规留痕不等于法律意见；平台 AI 生成内容标识、签约与申报规则以作者后台最新公告为准。
- 平台可能以只读方式安装技能，或用户机器没有 Python。若遇到请运行 `doctor` 并把输出反馈给维护者。

## 许可证

[MIT License](LICENSE) © 2026 符文灵动。
