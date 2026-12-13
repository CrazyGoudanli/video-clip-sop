# 项目交接文档（HANDOFF）

> 更新时间：2026-12-13 22:45（北京时间）  
> 适用场景：重置当前电脑、在新 Mac 上由你和新 AI 无缝接手并继续维护本项目。  
> **接手 AI 请先按顺序阅读**：`AGENTS.md` → 本文件 `HANDOFF.md` → `标准/创作标准.md` & `标准/平台与复盘标准.md`。

---

## 一、⚠️ 重置本机前必看（备份清单 + 2 条定时提醒）

### 1. 这些本机资产不在 GitHub 上，重置前务必先拷走！
以下文件被 `.gitignore` 保护以防隐私泄露，**不会上传到 GitHub**，重置前请先备份到移动硬盘 / 云盘 / AirDrop：

| 必备份路径 | 大致体积 | 说明 |
|---|---:|---|
| `配置.json` | 3 KB | 本机运行配置（AI 驱动、排期、开关、工作台端口等） |
| `资源/运行记录/运行状态/sop.db` | ~1.3 MB | **核心业务数据库**（全部素材、切片、发布、176 条播放数据） |
| `资源/运行记录/运行状态/数据复盘/` | ~100 KB | 13 份历史数据复盘报告 |
| `标准/学习/` | ~60 KB | `我的偏好.md`、`封面风格.md` 与 7 份历史偏好提案 |
| `标准/模仿参考/` | ~4 MB | 你收藏的封面参考图与视频风格参考 |
| `资源/内容/` | ~232 GB | `待加工/` 原片、`工作区/` 逐字稿、`成片/` 已剪视频与封面（至少拷走 `成片/` 和未处理素材） |

> 仅前 5 项加起来不到 **6 MB**，拷贝只需几秒，但保留了你全部的业务状态与口味积累。

### 2. 重置前的定时发布提醒
目前共有 **18 条「已定时」** 发布（排期在 12-13 ～ 12-15）：
- **16 条平台原生定时**：已在 B站 / 视频号 / 小红书 / 快手 服务器端排好，**不受重置电脑影响**，到点自动发出。
- **2 条 ChatCut 本地定时（`desktopPublishAt`）**：
  - `直-20261129-09@抖音`（原定 `12-14 10:00`）
  - `课-20261117-11@快手`（原定 `12-14 10:00`）
  - 这两条依赖旧电脑的 ChatCut 桌面端在 `12-14 10:00` 在线才能自动提交；如果在此之前重置电脑，新电脑装好后把这两条改回 `待发布` 重新跑一次即可。

---

## 二、当前项目概况与架构

- **GitHub 主仓库**：`https://github.com/CrazyGoudanli/video-clip-sop`（`main` 分支）
- **线上官网**：`https://crazygoudanli.github.io/video-clip-sop/`（GitHub Pages 绑定 `main` 分支 `/docs` 目录，已同步 2026-12-13 最新版本记录）
- **已完成两次深度瘦身（体积降超 99%，核心代码 < 0.6 MB）**：
  - 彻底移除未使用的 `Remotion` 渲染引擎（原 474 MB / 1.5 万个依赖文件）与淘汰的旧 `ego lite` 浏览器发布脚本。
  - `框架/` 目录彻底扁平化（无子目录），所有核心程序收敛为 **3 个文件**：
    - `框架/sop.py`：统一后端引擎（DB 状态机 + 自动监测 + 本机转写 + 整理压稿 + 封面工具 + ChatCut 0 积分发布/数据桥接 + 内嵌 ChatCut 动效模板 + 自检 + launchd 常驻管理）
    - `框架/server.py`：本地网页工作台后端（默认端口 `8765`）
    - `框架/index.html`：本地网页工作台前端（含「开始创作 / 流程总览 / 素材与数据」3 栏导航、顶部 5 列目录条、首页 5 步拍板卡片含「发布待处理」专属卡片、规则抽屉直读 `标准/`）
  - 文档收敛为根目录 `AGENTS.md` + `标准/创作标准.md` + `标准/平台与复盘标准.md`（标准层严格不含工具名）。
- **核心工具链路**：
  - **剪辑 + 发布 + 数据监测**：统一使用 **ChatCut Desktop（≥ 0.12.14）官方本地 MCP**（严格 **0 积分** 白名单工具；5 大国内平台抖音/B站/视频号/小红书/快手全设为「自动」单条串行定时发布）。
  - **转写**：Apple Silicon 本机 `mlx_whisper`（免费离线）。
  - **运行日志**：`sop.py watch` 内置自动滚动清理，只保留最近 20 条任务日志。

---

## 三、截至 2026-12-13 22:45 的项目进度

- **素材（`sources`）**：15 场已复盘，1 场已废弃。
- **切片（`clips`）**：**10 条成片待你人工看片（`3-看片`）**，19 条已通过，158 条已放弃。
- **发布（`publishes`）**：
  - `已发布`：70 条
  - `已定时`：18 条（覆盖 12-13 ～ 12-15）
  - `待发布`：**0 条** ｜ `需人工`：**0 条** ｜ `半成功`：**0 条**（工作台「发布待处理」已全部清零）
- **数据复盘（`metrics`）**：已入库 176 条播放/互动数据；有 5 条刚到点作品待走 `7-数据复盘` 自动回填链接与采数（新电脑连好 ChatCut 后跑 `python3 框架/sop.py chatcut sync-metrics --refresh` 即可）。

---

## 四、合作沟通要点与用户偏好（接手 AI 必读）

1. **沟通风格**：用**大白话、简洁清晰**回复，别堆复杂术语；遇到重大结构改动或删文件前先出简明方案让用户拍板，拍板后再干。
2. **极简与整洁优先**：用户非常在意根目录清爽和文件层级清晰——以后加功能尽量放进 `框架/sop.py`，不要随便新增零散小脚本或套娃子目录。
3. **发布自动化原则（用户核心诉求）**：
   - 目标是**把视频稳稳定时发出去**，别动不动卡死抛给用户手动点；
   - 遇到可自动修复的技术问题（队列僵尸批次、标签拒收、原生定时控件失效需切本地定时、回执已成功但库状态未同步等），由 AI 主动查清并顺手优化规则自愈，**不要让用户自己去查平台后台**；
   - 只有真正必须人工操作的场景（扫码登录、平台页面弹出遮罩挡住点击）才请用户介入，并给 1-2 步极简操作；需要用户看 ChatCut 隐藏发布页时，直接调用 `assisted_publish(action="open_workbench", targetPage="current")` 把窗口弹到桌面最前面。
4. **不可违背的红线**：
   - 只设**定时发布**，绝不点立即发布；
   - ChatCut 严守 **0 积分红线**（每批前后核对 `read_billing`）；
   - 绝不删除原始录像；所有 `sop.db` 变更只走 `python3 框架/sop.py`；
   - 人工关卡（看片/挑选/选封面/改标准）未经口述或 `AI代审` 开关授权绝不代做。

---

## 五、新电脑快速恢复指南（5 步跑起来）

1. **装基础环境（Mac · Apple Silicon）**：
   - 装好 `Xcode Command Line Tools`、`uv`、`ffmpeg / ffprobe`、`mlx-whisper`（`uv tool install mlx-whisper --with socksio`）。
   - 安装并登录 **ChatCut Desktop**（确保存在 `~/Library/Application Support/ChatCut/chatcut-mcp`）。
   - 安装并登录你的驱动 AI（Cursor CLI / Claude Code / Codex / Pi 任选其一）。
2. **克隆代码**：
   ```sh
   git clone https://github.com/CrazyGoudanli/video-clip-sop.git
   cd video-clip-sop
   ```
3. **还原备份的个人资产**：
   - 把旧电脑备份的 `配置.json`、`资源/`、`标准/学习/`、`标准/模仿参考/` 放回对应位置（如果是全新起步可 `cp 配置.example.json 配置.json`）。
4. **接入 ChatCut 与全套自检**：
   - 在 ChatCut 桌面端里扫码连接 5 大平台账号（可跑 `python3 框架/sop.py chatcut status` 核对）。
   - 接入 MCP：`python3 框架/sop.py check --connect-chatcut cursor`（其他 AI 按 `AGENTS.md` 接入）。
   - 运行检查与自检：
     ```sh
     python3 框架/sop.py check --fix
     python3 框架/sop.py verify
     ```
     确认全部通过（0 失败）。
5. **拉起工作台与后台常驻**：
   ```sh
   python3 框架/sop.py autorun install
   python3 框架/sop.py autorun install-workbench
   python3 框架/sop.py autorun status
   ```
   然后打开 `http://127.0.0.1:8765/` 即可；把下面这句话发给新电脑上的 AI 即可无缝接手：
   > 请先阅读 `AGENTS.md` 和 `HANDOFF.md`，然后运行 `python3 框架/sop.py next` 告诉我当前待办。

---

## 六、已知坑与已内置防护（防踩坑备忘）

- **ChatCut 本地定时上限 20 条**：已禁用（`enabled=false`）的历史定时任务也会占这 20 个名额，满了会报 `At most 20 scheduled tasks are supported`。可通过 MCP `manage_scheduled_task` 列表清理禁用项。
- **B站常见问题**：① 投稿页偶发新手引导遮罩层（`overlay blocked automated clicking`），需用 `open_workbench` 弹出页面人工点掉一次；② B站频繁拒收 `#AI产品经理`、`#知识分享` 标签，`sop.py` 已内置自动过滤。
- **快手 / 抖音定时**：快手最多 **3 个** 话题标签；快手/抖音原生定时偶发 `schedule_manual`，`sop.py` 已内置自动降级为 ChatCut 本地定时（`desktopPublishAt`）并自动识别 `SCHEDULED` 回执。
- **ChatCut 队列防堵**：`sop.py` 每次 `prepare` 前会自动清理目标工程中残留的 `approved/queued` 僵尸批次；且所有 `assisted_publish` 写操作前必须先 `target_project(openWindow=True)`。
- **ChatCut MCP 客户端名**：必须使用官方客户端名（`cursor` / `claude_code` / `codex_app` / `pi`），自定义名称会被直接断开 EOF。
- **旧库路径兼容**：早期数据库行里有 `成片/...`、`工作区/...` 前缀，`sop.py` 和 `server.py` 的 `resolve_path()` 已自动映射到 `资源/内容/...`，无需在根目录建软链。
