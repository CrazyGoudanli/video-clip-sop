# 视频剪辑 SOP

> 长录像 → 竖屏短视频 → 5 平台 0 积分定时发布 → 数据与口味复盘  
> 一套给人和 AI 协作的极简本地自动化工作流。

**官网介绍：** https://crazygoudanli.github.io/video-clip-sop/  
**作者：** [呆胶布](https://daijiaobu.com/) · **GitHub：** [CrazyGoudanli](https://github.com/CrazyGoudanli) · **协议：** MIT

---

## 核心特性

- **极简 5 文件核心架构**：无冗余多层嵌套，核心逻辑收敛在 `框架/sop.py`、`框架/server.py`、`框架/index.html` 与根目录 `AGENTS.md`、`配置.json`（代码总量 < 0.6 MB）。
- **ChatCut 桌面连接器全链路**：剪辑包装 + 抖音 / B站 / 视频号 / 小红书 / 快手 5 平台 **0 积分单条串行定时发布** + 自动回填作品链接与 24h / 72h / 7d 播放数据。
- **人工拍板红线**：挑片段、看成片、选封面、确认发布、同意改标准默认由你在本地网页工作台拍板；只设定时发布，绝不立即发布。
- **本地零云端依赖**：状态全在本地 SQLite（`资源/运行记录/运行状态/sop.db`），转写走 Apple Silicon 本机 `mlx_whisper`。

---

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
│   ├── 创作标准.md        ← 选题 / 剪辑 / 文案 / 封面标准
│   └── 平台与复盘标准.md  ← 5 平台排期规则 / 复盘口径 / 修改规则
└── docs/                  ← GitHub Pages 官网源码
```

*(本机运行时自动生成的 `配置.json`、`资源/`、`标准/学习/`、`标准/模仿参考/` 均在 `.gitignore` 中，绝不会上传。)*

---

## 给 AI 的开场白（复制即用）

```text
请把 https://github.com/CrazyGoudanli/video-clip-sop 克隆到我的电脑（没有 git 就先帮我装），
进入项目后完整阅读 AGENTS.md，按其中「第一次启动」部署：
参考 配置.example.json 一次问我一两题生成 配置.json，
运行 python3 框架/sop.py check --fix，缺的工具你能装就直接装，需要我操作的用大白话告诉我并等我，
最后运行 python3 框架/sop.py verify，用大白话告诉我结果和下一步。
不要编造路径或账号，不代填密码，人工关卡（挑选 / 看片 / 授权发布 / 改标准）不要代做。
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
