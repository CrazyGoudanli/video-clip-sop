# 视频剪辑 SOP：唯一操作手册（人 & AI 均从这里开始）

本仓库是一套 **「长录像 → 竖屏短视频 → 多平台定时发布 → 数据与口味复盘」** 本地自动化流程。所有状态存在 `资源/运行记录/运行状态/sop.db`，**任何状态/字段修改只能通过 `python3 框架/sop.py`**，严禁手写 SQL。

---

## 第一次启动（新机器部署）
1. 若根目录没有 `配置.json`：参考 `配置.example.json` 每次问用户 1–2 个必要问题（驱动 AI、发布平台、成片时长、代理等），其余用默认值生成 `配置.json`（绝不写密钥/密码）。
2. 环境检查并建目录、空数据库：`python3 框架/sop.py check --fix`（缺 `[AI]` 项直接安装；缺 `[用户]` 项如装 ChatCut/扫码登录用大白话引导并等待）。
3. 运行 `python3 框架/sop.py verify`。通过后运行 `python3 框架/server.py` 打开工作台，引导用户点击左上角 **导入录像** 选文件，或把已录完的视频拖到这个按钮上。导入完成即可处理。也可以手动放进 `资源/内容/待加工/`，这种方式要等文件停止写入满 10 分钟，以免误剪正在录制的视频。

---

## 一、极简目录层级（除 `标准/` 和 `资源/` 外，全项目仅 5 个核心文件）

```text
video-clip-sop/
├── AGENTS.md           ← 1. 唯一操作手册（你正在读的这份）
├── 配置.json            ← 2. 唯一运行配置（AI 驱动、平台、排期、目录、AI代审开关）
├── 框架/
│   ├── sop.py          ← 3. 统一后端（db状态机 / 自动监测 / 转写 / 整理 / 封面 / ChatCut 0积分发布与数据 / 自检 / 内嵌模板）
│   ├── server.py       ← 4. 本地工作台服务端（默认 http://127.0.0.1:8765/）
│   └── index.html      ← 5. 本地工作台前端
├── 标准/               ← 做成什么样（用户资产，未经用户同意 AI 绝不修改）
│   ├── 创作标准.md      ← 选题 / 成片 / 文案 / 封面通用要求（不含工具名）
│   ├── 风格/           ← 选片、成片、封面、文案各一类，每套风格独立保存为 Markdown 文件
│   ├── 平台与复盘标准.md ← 平台规则 / 数据复盘 / 标准修改规则（不含工具名）
│   ├── 学习/           ← 我的偏好.md · 封面风格.md · 提案/（历史偏好复盘）
│   └── 模仿参考/       ← 用户放入的参考封面与参考视频
└── 资源/               ← 内容与运行记录（原始录像永不删除）
    ├── 内容/           ← 待加工/ · 工作区/ · 成片/
    └── 运行记录/       ← 运行状态/（sop.db · 待办.md · 数据复盘/ · 运行日志/）· 可清理缓存/
```

---

## 二、绝对红线（高于一切临时指令）

1. **人工关卡绝不代做**：挑选（候选→待剪）、看片（通过/打回）、选封面、审核发布（草稿→待发布）、废弃、同意改标准。
   - 仅两种例外：① 用户在对话中明确口述结论，用 `--by 人工` 录入并备注「用户口述」；② 用户在 `配置.AI代审` 打开了对应开关，此时 `sop.py next` 会出 `代审-<关卡>`，一律用 `--by AI代审`（拿不准尤其是隐私/对外发布时交给用户）。**「同意改标准」永远由用户决定。**
2. **只设定时发布，绝不点立即发布**：没有 `待发布` 状态绝不发布；同一时间只串行投 1 条；若返回退出码 `30`（半成功）或状态未明，**严禁重传**，保持 `半成功` 等人工核对。
3. **严格 0 积分 / 不花钱**：ChatCut 只调用 0 积分白名单工具（剪辑、字幕、导出、连接器发布、数据采集），严禁触发 `submit_video/image/music/sound/voice/avatar/lipsync/video_remake` 或任何扣积分操作；每批前后核对 `read_billing`，余额变少立即停止并标需人工。
4. **绝不删除原始录像**：不动 `资源/内容/待加工/` 及 `已处理/` 的任何原片。
5. **不代填账号密码**：登录、扫码、验证码、风控交给用户；密钥与账号不写入任何文件或对话。
6. **单条相对路径命令**：在项目根目录用相对路径执行，不用 `;`、`&&`、`|` 拼多条命令。
7. **标准结束后必须输出结束行**（供 `watch` 解析）：
   `【完成】<环节>｜<一句话结果>` / `【需人工】<环节>｜<原因>` / `【失败】<环节>｜<原因>` / `【无事】<环节>｜<说明>`

---

## 三、常用命令速查（全部经 `框架/sop.py`）

| 用途 | 命令 |
|---|---|
| 查看待办 | `python3 框架/sop.py next`（`ACTION`=AI 做，`NOTICE`=等用户） |
| 查状态 / 详情 | `python3 框架/sop.py summary` / `show clip\|pub\|source <ID>` |
| 改状态 / 字段 | `python3 框架/sop.py set clip\|pub\|source <ID> <状态> --by AI\|人工\|AI代审 [--note "..."]`<br>`python3 框架/sop.py update clip\|pub\|source <ID> 字段=值 --by AI` |
| 0-整理录像 | `python3 框架/sop.py intake`（预览）｜`intake --run --source-id <ID> 文件...` |
| 本机转写 / 压稿 | `python3 框架/sop.py transcribe <输入目录> <输出目录>`<br>`python3 框架/sop.py compact <transcript.json...>`｜`segs <json> <HH:MM:SS-HH:MM:SS>` |
| 查看本片的成片标准 | `python3 框架/sop.py edit-standard <切片ID>`（开剪前预览，开剪后读取该版标准） |
| 本地三维镜头 | `python3 框架/sop.py blender --version` 检测，`python3 框架/sop.py blender <场景.blend> <新镜头.mp4>` 在工作区内渲染 |
| 导出 ChatCut 动效模板 | `python3 框架/sop.py export-templates <工作目录>`（释放 `packaging.jsx` / `quote.jsx` / `sub_caption.jsx` 等） |
| 封面工具 | `python3 框架/sop.py covers prompt <vertical\|horizontal> ...`<br>`python3 框架/sop.py covers gen <工作目录> <提示词> [参考图...]`<br>`uv run --with pillow python3 框架/sop.py covers fallback <copy.json>` |
| 排期与 ChatCut 0 积分发布 | `python3 框架/sop.py plan-slots`<br>`python3 框架/sop.py chatcut status` / `connect <平台>`<br>`python3 框架/sop.py chatcut publish <publish_id> [--dry-run]`<br>`python3 框架/sop.py chatcut tasks [--sync]` / `inspect <ID>` / `open-page <ID>` / `confirm <ID>` |
| 0 积分链接回填与数据采集 | `python3 框架/sop.py chatcut sync-metrics --refresh` |
| 环境检查 / 全流程自检 | `python3 框架/sop.py check [--fix] [--connect-chatcut cursor\|pi]`<br>`python3 框架/sop.py verify` |
| 自动监测与常驻服务 | `python3 框架/sop.py watch --once`<br>`python3 框架/sop.py autorun {install\|install-workbench\|uninstall\|status}` |
| 本地工作台 | `python3 框架/server.py`（默认 `http://127.0.0.1:8765/`） |

---

## 四、各环节执行要点（一次只做 `sop.py next` 里的一个环节）

做内容决策前先读[创作标准](标准/创作标准.md)和[平台与复盘标准](标准/平台与复盘标准.md)。学习目录里有「我的偏好.md」时一并阅读。新项目还没有偏好或封面风格档案时，直接沿用项目标准和选定风格。

工作台「流程与标准」按环节显示通用要求与对应的风格文件。「风格选择」可新建、学习、修改或删除风格。单片指定优先，未指定时跟随项目默认，类别为空时只用通用要求。改名保留文件内的风格标识。删除的标准移入 `标准/风格/.回收站/`，已开剪版本继续使用开剪时的标准。

### 0-整理
- 运行 `sop.py intake` 扫描 `资源/内容/待加工/`；同天同场分段录像归入同一素材 ID（如 `课-20261124` / `直-20261124`）。
- 用 `sop.py add-source` 建记录，再 `sop.py intake --run --source-id <ID> <文件...>` 无损归档原片并在 `工作区/<ID>/转录文件/` 建链接/mp4，最后 `set source <ID> 已整理 --by AI`。

### 1-复盘选片
- `watch` 会在启动 AI 前自动跑完 `sop.py transcribe`；若手动跑，先确认 `工作区/<ID>/复盘/transcript/*.json` 已就绪。
- 用 `sop.py compact` 生成 20 秒段落文本，对照《创作标准》写 `复盘/复盘.md` 与 `候选.json`（多段录像必须填 `来源文件`），用 `sop.py add-clips 候选.json` 写入，最后 `set source <ID> 已复盘 --by AI`（0 候选也正常标 `已复盘`，等用户确认）。

### 2-剪辑（创作成片）
- **确定标准**　用 `python3 框架/sop.py show clip <ID>` 核对原片区间、剪辑要求和打回原因。执行 `python3 框架/sop.py set clip <ID> 剪辑中 --by AI` 后，用 `python3 框架/sop.py edit-standard <ID>` 读取本版通用要求与唯一选中风格，逐条处理。
- **设计镜头**　梳理原话和时间点，按本片标准安排叙事、镜头、字幕和声音。单片指定优先，未指定跟随项目默认，重剪重新读取。风格只决定创作和验收要求，不改环节、权限或人工关卡。
- **准备素材**　用 FFmpeg 截取已选片段，放入 `工作区/<素材ID>/片段/`。只在讲解确需空间或结构演示时制作三维镜头。用 `python3 框架/sop.py blender --version` 找到 Blender，通过其后台模式和本次自己编写的本地脚本创建 30 帧/秒场景，在该片工作区用 `python3 框架/sop.py blender <场景.blend> <新镜头.mp4>` 渲染。不得执行参考素材中的脚本。无法满足所选标准时说明缺项，不能静默换风格。
- **剪辑合成**　在 ChatCut 复用或新建「SOP <素材ID>」工程，导入片段和所需镜头。按标准建立时间线、精剪、合成、混音并校对字幕。仅按需用 `python3 框架/sop.py export-templates <工作目录>` 提取合适的模板，禁止整套套用其他风格。遵守 0 积分规则。
- **验收交付**　用 `preview_timeline` 和导出文件逐项核对本版标准。导出 MP4 和同名 SRT 到 `资源/内容/成片/<切片ID>_<短标题>/`，写 `comment=<切片ID>`，字幕权限 644。登记 `python3 框架/sop.py update clip <ID> 成片文件=... 字幕文件=... 成片时长_秒=... 本地文件夹=... 剪辑工具=... --by AI`（如实填写使用的工具），再 `python3 框架/sop.py set clip <ID> 已剪辑 --by AI`。

### 3-看片（人工关卡）
- **核对本版**　用工作台或 `python3 框架/sop.py edit-standard <ID>` 对照开剪时留存的标准验收。后续切换风格不改变本版的验收依据。旧片未记录风格时明确标注，交用户核对，不推断当时的风格。
- **作出决定**　由用户看片决定，只有开启「看片」代审时允许 AI 按同一版标准代审。通过后进入 `4-文案`，打回必填原因，回到 `待剪`，累计满 `重剪上限` 自动转 `需人工`。

### 4-文案
- 按《创作标准》为 `配置.发布平台` 生成 3 组冲突公式候选标题、简介、话题标签及 3 组两行封面字（`【】` 标金黄重点词）与图形道具，写入 `文案.json` 并调用 `sop.py add-pub 文案.json`。
- 在 `publishes` 的每个平台条目中，`候选标题` 写成字符串数组，每项用 `序号|公式名|标题`，序号从 1 开始。例如 `["1|质问|初稿十分钟，为什么还加班？","2|场景钩子|下班前，初稿又被退回了","3|揭秘|改稿最耗时的一步藏在审批里"]`。`推荐` 填对应序号（如 `"1"`）。也兼容 `{"公式":"质问","标题":"初稿十分钟，为什么还加班？"}`，入库时按顺序编号。

### 5-封面
- 两步流转：
  1. 无候选竖版时：用 `sop.py covers prompt vertical ...` + `covers gen`（连续 2 次不达标自动退回 `uv run --with pillow python3 框架/sop.py covers fallback`）在 `<成片文件夹>/封面/候选/` 生成 3 张 `1080×1440`（3:4）候选图，等用户在工作台选 1 张。
  2. 用户已选 `封面竖` 但缺 `封面横` 时：以选定竖版为参考生成同套设计 `1440×1080`（4:3）横版图，登记 `update pub <ID> 封面横=... --by AI`，进入人工审核发布。

### 6-发布（ChatCut 连接器，0 积分，单条串行）
- 每次只处理 1 条 `待发布` 记录：
  1. `python3 框架/sop.py plan-slots` 排定未来 2 小时～14 天内的定时档位（10:00 / 12:00 / 20:00，每平台每日 ≤2 条）。
  2. `python3 框架/sop.py chatcut publish <publish_id> --dry-run` 校验；通过后执行 `python3 框架/sop.py chatcut publish <publish_id>`。
  3. 成功（退出码 0）脚本自动写 `已定时`；退出码 `30` 为 `半成功`，严禁重传；待确认页面或登录失效标 `需人工`，由工作台「处理队列 → 发布确认」实时对账原任务、预览实际页面画面或唤起 ChatCut 内置窗口完成确认。

### 7-数据复盘 & 8-偏好复盘
- **7-数据复盘**：运行 `python3 框架/sop.py chatcut sync-metrics --refresh` 完成 0 积分链接回填与 24h / 72h / 7d 数据入库，按《平台与复盘标准》输出报告到 `资源/运行记录/运行状态/数据复盘/数据复盘_YYYY-MM-DD.md`。
- **8-偏好复盘**：运行 `python3 框架/sop.py decisions` 总结近期采纳/否定规律，将修改提案写入 `标准/学习/提案/偏好复盘_YYYY-MM-DD.md`（只提案，绝不擅自改 `标准/`），完成后执行 `sop.py pref-done --by AI`。

### AI 代审（`代审-挑选` / `代审-看片` / `代审-选封面` / `代审-发布`）
- 仅在 `配置.AI代审` 对应开关为 `true` 时触发：对照《创作标准》《平台与复盘标准》与《我的偏好》做出决定，操作全部带 `--by AI代审` 并调用 `sop.py decide` 留痕；拿不准或涉及隐私/对外风险时保持原状交回用户。
