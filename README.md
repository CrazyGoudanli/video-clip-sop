# 百搭剪辑 · 视频剪辑 SOP

把课程、直播或访谈剪成竖屏短片。在本机工作台挑片段、看成片、选封面和确认发布，再通过 ChatCut 跟踪每条作品的表现。

[产品官网](https://crazygoudanli.github.io/video-clip-sop/) · [体验风格选择](https://crazygoudanli.github.io/video-clip-sop/#form) · [版本记录](https://crazygoudanli.github.io/video-clip-sop/#log) · [呆胶布](https://daijiaobu.com/) · MIT

## 2026-12-22 工作台更新

- **风格选择**　选片、成片、封面、文案各带一份「标准版」。每套风格是独立的 Markdown 文件，可以新建、编辑、删除，也能拖入参考素材让 Codex 学习。
- **单片设置**　默认跟随项目设置。给某条录像或切片单独指定风格，其他片子不受影响。开剪时保存本版成片标准，看片时仍按该版验收，重剪时再读取新选择。
- **流程与标准**　从环节直接查看对应文件，编辑当前章节或全文。创作成片时可按需用本机 Blender 渲染三维镜头。
- **作品数据**　通过 ChatCut 读取发布账号和作品表现。可选用 T3 Code CLI 根据汇总指标生成复盘建议，是否修改标准由你决定。

## 如何运行

转写使用 Apple Silicon 上的 `mlx_whisper`，任务状态保存在本机 SQLite 中。默认由你在四个环节审核，支持分别开启 AI 代审。发布通过 ChatCut 桌面连接器逐条定时提交，支持抖音、B 站、视频号、小红书和快手。

示例配置默认使用 Codex。需要登录的工具由你完成授权。调用 AI 服务可能消耗对应账号的额度，学习风格时会将参考文字或抽帧交给 Codex 分析。T3 Code CLI 和 Blender 按需安装。

## 目录结构

```text
video-clip-sop/
├── AGENTS.md              ← 唯一操作手册（任何 AI 接手先读它）
├── 配置.example.json      ← 示例配置模板（复制为 配置.json 后使用）
├── 框架/
│   ├── sop.py             ← 统一后端（状态机 / 自动监测 / 转写 / 封面 / ChatCut发布与数据 / 自检）
│   ├── server.py          ← 本地网页工作台服务端（默认 http://127.0.0.1:8765/）
│   └── index.html         ← 本地网页工作台前端
├── 标准/
│   ├── 创作标准.md        ← 选题 / 成片 / 文案 / 封面通用要求
│   ├── 风格/             ← 每套风格一份 Markdown 文件
│   └── 平台与复盘标准.md  ← 5 平台排期规则 / 复盘口径 / 修改规则
└── docs/                  ← GitHub Pages 官网源码
```

本机的 `配置.json`、`资源/`、学习档案、参考素材、风格回收站和各类风格下的 `自定义/` 目录已加入 `.gitignore`。直接编辑随仓库提供的「标准版」会修改受版本管理的文件。个人风格建议使用「新建风格」。

---

## 给 AI 的开场白（复制即用）

```text
请把 https://github.com/CrazyGoudanli/video-clip-sop 克隆到我的电脑（没有 git 就先帮我装），
进入项目后完整阅读 AGENTS.md，按其中「第一次启动」部署：
参考 配置.example.json 一次问我一两题生成 配置.json，
运行 python3 框架/sop.py check --fix，缺的工具你能装就直接装，需要我操作的用大白话告诉我并等我，
最后运行 python3 框架/sop.py verify，用大白话告诉我结果和下一步。
不要编造路径或账号，不代填密码，人工关卡（挑片段 / 看成片 / 选封面 / 确认发布 / 同意改标准）不要代做。
```

---

## 手动快速上手（Mac · Apple Silicon）

```sh
# 1. 生成本机配置
cp 配置.example.json 配置.json

# 2. 检查环境、建好目录和空数据库
python3 框架/sop.py check --fix

# 3. 跑通全流程自检（副本模拟，不改真实库）
python3 框架/sop.py verify

# 4. 启动本地工作台（自动打开 http://127.0.0.1:8765/）
python3 框架/server.py
```

常驻自动运行（macOS launchd）：

```sh
python3 框架/sop.py autorun install            # 定时监测并自动推进 AI 环节
python3 框架/sop.py autorun install-workbench  # 常驻工作台服务
python3 框架/sop.py autorun status             # 查看运行状态
```
