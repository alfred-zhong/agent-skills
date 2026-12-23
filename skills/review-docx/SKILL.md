---
name: review-docx
description: |
  审阅 Word 文档（.docx）：不开 Word/WPS，把长文档按逻辑重排成块、逐块呈现原文，附问题建议与术语解释，按用户确认把批注写进 `<原名>.review.docx`，支持暂停续审。当用户提到以下场景时触发：
  - 帮我审阅 / review 一份 Word 文档、docx、方案或产品文档
  - 文档太长找不到重点、内容重复，想按逻辑顺序看原文
  - 审阅到一半暂停，下次继续审阅同一份文档
  - 把 review 意见直接写成 Word 批注
  触发词：审阅文档、审阅 word、review docx、review 文档、给文档加批注、方案审阅、继续审阅
---

# review-docx：按逻辑顺序审阅 Word 文档

把 `.docx` 拆成**源单元**，按逻辑主题重排成**块**逐块呈现原文，块下给**建议**和**术语解释**；用户确认后把批注写进 `<原名>.review.docx`。原文件不改，正文不改写。

全部命令在技能目录下用 conda 环境 `docxcheck` 执行（带 `lxml`，用于解析源文档和必要时切分 run）；docx 的批注写入、run 拆分与收尾校验走已安装的 `officecli`（`officecli --version` 确认可用，缺失按 `officecli` 技能安装）：

```bash
RV="conda run -n docxcheck python <skill_dir>/scripts/review.py"
```

## 步骤

### 1. 建立或续审工作区

```bash
$RV init <文档.docx>
```

- 输出里带 `EXISTS` 说明已经有 `review-<文件名>/`：问用户「继续上次审阅，还是重新开始？」。续审直接读 `state.json` / `blocks.json` / `source.json` / `comments.json`，从第一个 `status=pending` 的块继续，跳过下面第 2 步。重新开始加 `--restart`（旧目录自动备份成 `review-<文件名>.bak-<时间>`）。
- 首次执行会创建同目录的 `review-<文件名>/` 和 `<文件名>.review.docx`（原文件的副本），用 officecli 回填 `paraId`，再抽取 `source.json`，并把文档里的图片落到 `review-<文件名>/images/`（PNG/JPEG 等直接抽取；EMF/WMF 等用 `officecli view html` 渲染后取图，转换失败的图片保留占位符并在输出里打 `WARN`）。

`source.json` 的 `units` 是按原文顺序的源单元，每个带：`n`（源单元编号，引用它）、`paraId`（批注落点）、`kind`（`heading` / `paragraph` / `table`）、`level`、`list_level`（列表层级，非列表为 `null`）、`text`（原文逐字，图片位置记作 `[图片]` 或带替代文字的 `[图片：…]`、脚注为 `[脚注 N]`）、`media`（与 `text` 里的图片占位符按顺序对应的图片，含 `alt` 与 `path`，`path` 指向 `review-<文件名>/images/` 下的文件）、`section`（所属标题路径）、`footnotes`、`existing_comments`（原文档已有批注，只展示不改）、表格另有 `cells`（每格文本与段落的 `paraId`）。

### 2. 分析文档，写中间产物

通读 `source.json`，在 `review-<文件名>/` 下写两份文件：

- `blocks.json`：重排方案——块、建议、术语。
- `analysis.md`：总览——原结构、建议阅读顺序、重复清单、主要逻辑问题、术语表。

```json
{
  "doc": "原文件名.docx",
  "blocks": [
    {
      "id": "B1",
      "title": "块标题（按逻辑主题起名）",
      "source_location": "原文 第2章 2.1 / 第1章",
      "unit_refs": [7, 8, 1],
      "duplicate_refs": [{"ref": 12, "note": "重复 → 见 B3"}],
      "terms": [{"term": "术语", "explain": "一句话解释", "source": ""}],
      "status": "pending"
    }
  ],
  "suggestions": [
    {"id": "S1", "block": "B1", "ref": 8, "anchor": "原文里的问题片段", "category": "重复", "text": "建议文案", "status": "pending"}
  ]
}
```

| 字段 | 规则 |
|---|---|
| `unit_refs` | 按推荐阅读顺序排的源单元 `n`。块以小节/自然段为粒度，单块过长按约 800 字拆 |
| `duplicate_refs` | 文本完全一致或相似度 ≥ 0.8 的重复段落：只在最完整处保留在 `unit_refs`，其他位置放这里并指向那一块；不删原文 |
| `suggestions` | 全局连续编号 `S1..`，每条挂 `block` + `ref` + `anchor`（问题所在原文片段，段落内唯一）；类别用 `错别字` / `措辞` / `逻辑` / `重复` / `缺依据` / `术语存疑` |
| `terms` | 只放专业名词、缩写、内部术语；一句话说清，内部知识不确定或涉及时效时才联网查并写 `source` |

### 3. 发总览，逐块审阅

先发一屏以内的总览，里面完整列一次下面的快捷回复约定（用普通文字和列表，不要放进代码块），不等回复直接进入第一个 pending 块。每个块用脚本渲染后原样发给用户，并在块末尾附一份极简的快捷回复列表：

```bash
$RV render <review_dir> --block B1
```

提示列表内容（每块都带，用普通文字无序列表分行展示，不要用代码块）：

- 下一块：回复 好 / OK / 没问题 / 1
- 跳过：回复 跳过 / skip / s / 2
- 暂停：回复 暂停 / pause / p / 3
- 也可以直接说意见或「采纳 S#」

`render` 会直接把图片替换成指向 `review-<文件名>/images/…` 的 Markdown 图片，聊天里按原样发出即可显示。

块后用 `AskUserQuestion` 确认（`header` 用 `审阅确认`，问题文案里标出对应快捷回复，如 `B1 怎么处理？（好/OK 下一块，跳过/s 跳过，暂停/p 暂停）`），选项：

- `没问题，下一块`：不采纳任何建议、不写批注
- `跳过这块`：不写批注，标记跳过
- `暂停存档`：保存进度，下次说「继续审阅 <文档>」

用户的自由输入在系统自动追加的 Other 输入框里：直接写 review 意见、或「采纳 S1」。`AskUserQuestion` 被禁用或不可用（如 auto 权限模式）时，改用普通文字列出同样选项等待文字回复。

文字回复支持下面的快捷回复。只用于块审阅确认；整条回复去掉首尾空白和标点、忽略大小写后**完全等于**下表某个词才生效，带其他内容（如「好，采纳 S1」）一律按普通意见处理：

| 动作 | 快捷回复 |
|---|---|
| 没问题，下一块 | `OK` / `okay` / `好` / `好的` / `没问题` / `下一块` / `继续` / `1` |
| 跳过这块 | `跳过` / `skip` / `s` / `2` |
| 暂停存档 | `暂停` / `pause` / `p` / `3` |

同时命中多个动作词（如「跳过，先暂停」）时先问一句确认；未列入表中的短回复（如「嗯」）不猜，按普通意见处理，语义明显不清时追问一句。

按答复处理：

| 答复 | 动作 |
|---|---|
| 没问题，下一块（含快捷回复） | `$RV set <review_dir> --block B1 --status passed`，下一块 |
| 跳过这块（含快捷回复） | `$RV set <review_dir> --block B1 --status skipped`，下一块 |
| 暂停存档（含快捷回复） | 状态已实时落盘，告知用户下次说「继续审阅 <文档>」即可，结束本轮 |
| 其他文字（意见） | 解析并写批注，见下 |

写批注：

```bash
$RV annotate <review_dir> --block B1 --para 2 --anchor "原文里的片段" --text "批注文案"
```

- `--para` 是块内段落序号 `[N]`；`--ref` 可改用源单元 `n`（批注重复对照里的原文用 `--ref`）；表格用 `--para` 指向表格段，再加 `--cell 行,列`（从 1 开始）。
- 意见点到了原文片段就 `--anchor` 那个片段（该段内必须唯一；脚本遇到不唯一会自动回退到整段）；没点名具体片段就锚到该段开头一小段不重复的原文。锚点优先落在原文片段所在的 Word run（必要时用 officecli 拆分 run 精确定位）；锚点跨多个 run 或所在 run 无法拆分时会回退到整段，并打印提示。
- 用户说「采纳 S#」：可省去 `--anchor` / `--text`（默认取该建议的 `anchor` / `text`），并加 `--suggestion S#`；用户直接提意见：`--text` 用用户原话（保留原意）。
- 指代的段落或片段不明确时先问一句，不要猜。脚本报 anchor 不存在时按报错调整原文片段重试。
- 块内意见都写完，`$RV set <review_dir> --block B1 --status done`，下一块。同块多条意见就多次 `annotate`。
- 随时可用 `$RV status <review_dir>` 查看阶段、各状态块数量与未处理块。

### 4. 收尾

所有块都不是 `pending` 后：

```bash
$RV finish <review_dir>
```

它会用 `officecli validate` 过门禁，并核对批注台账与 review 副本里的批注是否一致，逐条打印 `COMMENT`（批注编号、所在块、锚定的原文片段与批注文案）和 `SUMMARY`。向用户汇报：批注条数与位置（所在块 + 锚点）、有批注/通过/跳过的块、跳过的块编号，交付 `<文件名>.review.docx` 的路径。还有 `pending` 块且用户没叫停时不要 `finish`。

## 约定与边界

- 快捷回复只适用于块审阅确认（`init` 等其它提问照常询问），且按整条回复完全匹配判定，不做包含式匹配。
- 只处理 `.docx`；原文件保持不动，只在 `<文件名>.review.docx` 里加批注，不改正文。用户明确要求改正文时，用 `officecli` 单独处理修订/正文修改。
- 呈现的原文逐字来自 `source.json`，不润色、不合并改写；重复段落只做提示。
- 批注作者取当前系统用户名（`REVIEW_AUTHOR` 环境变量可覆盖），首字母作缩写。
- 原文档已有的批注只在块里展示作为参考，不修改、不解决。
- 进度实时落盘：每块状态写 `blocks.json`，每条批注写 `comments.json`，阶段写 `state.json`。断点续审靠 `review-<文件名>/state.json` 自动识别。
- 文件一览：`source.json`（源单元）、`blocks.json`（重排与建议）、`analysis.md`（总览）、`comments.json`（批注台账）、`state.json`（阶段）、`images/`（抽取的图片）。
