#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""视频剪辑 SOP 统一后端核心（数据库状态机 / 自动监测 / ChatCut 0 积分发布与数据 / 转写 / 封面 / 自检）。"""
from __future__ import annotations

import argparse, difflib, hashlib, json, math, os, pathlib, platform, re, select, shlex, shutil, sqlite3, subprocess, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path


# ============================================================================
# 1. 核心数据库与状态机
# ============================================================================
"""数据库操作入口。任何 AI 或人都只通过这个脚本读写 data/sop.db,不要直接写 SQL 改状态。

它负责:状态流转是否合法、人工关卡只能由人工通过、重剪计数、每次修改留痕(events 表)。
只用 Python 标准库。所有输出为中文 + 可读的 JSON。

常用命令(在项目根目录执行):
  python3 框架/sop.py init                          新用户:建空数据库(已存在则不动)
  python3 框架/sop.py migrate                       补字段/规整旧数据(可重复运行)
  python3 框架/sop.py summary                       各表状态汇总
  python3 框架/sop.py next                          现在每个环节有什么待办(监测脚本也用它)
  python3 框架/sop.py show clip 课-20261119-08      看一条记录(clip / pub / source)
  python3 框架/sop.py list clip --status 待剪       列出记录

  python3 框架/sop.py add-source --来源 课程 --日期 2026-11-24 --标题 "..." [--原片位置 ...] [--本地文件夹 ...]
  python3 框架/sop.py add-clips 候选.json           批量写入候选切片(格式见 AGENTS.md)
  python3 框架/sop.py add-pub 文案.json             写入发布草稿(格式见 AGENTS.md)
  python3 框架/sop.py add-metrics 数据.json         写入发布数据(格式见 AGENTS.md)

  python3 框架/sop.py set clip <ID> <新状态> --by AI|人工 [--note "..."]
  python3 框架/sop.py set pub  <ID> <新状态> --by AI|人工 [--note "..."]
  python3 框架/sop.py set source <ID> <新状态> --by AI|人工 [--note "..."]
  python3 框架/sop.py update clip|pub|source <ID> 字段=值 [字段=值 ...] --by AI|人工
  python3 框架/sop.py review <切片ID> 通过|打回 --by 人工 [--reason "..."] [--reviewer 名字]

AI 代审:配置.json 的 "AI代审" 里某个关卡(挑选/看片/选封面/确认发布)被用户打开时,
AI 可以用 --by AI代审 代替用户做这个关卡;没打开时一律拒绝。每次代审都记入 events。
  python3 框架/sop.py plan-slots                    给"待发布"排定时时间并写进 publishes.发布时间
  python3 框架/sop.py overlap <切片ID>               和同一场录像里其他在做的片段重叠了多少秒(只读)
  python3 框架/sop.py checked <发布ID> "<在平台后台亲眼看到的内容>"   记一次"上次核对"(时间自动填)
  python3 框架/sop.py decide --关卡 挑选|看片|选封面|确认发布|整场录像|中途不做|"AI 故障" --对象 <ID> [--采纳 ...] [--否定 ...] [--标签 太长,钩子弱] [--备注 ...] [--附件 ...] --by 人工
                                                     记一条"采纳/否定/备注"决策(工作台每个关卡都会写)
  python3 框架/sop.py decisions                     列出全部决策(只读,偏好复盘用)
  python3 框架/sop.py pref-done --by AI             偏好复盘做完后记下时间
"""
import argparse, json, pathlib, sqlite3, sys
from datetime import datetime, timedelta, timezone

import os
def _find_root(start):
    p = pathlib.Path(start).resolve()
    if p.is_file():
        p = p.parent
    for cand in [p, *p.parents]:
        if (cand / "配置.json").exists():
            return cand
    raise SystemExit("找不到项目根目录(缺少 配置.json)")
ROOT = _find_root(__file__)
PROG = ROOT / "框架" / "程序"
_CFG_FILE = os.environ.get("SOP_CFG")            # 自检用:临时配置文件
_CFG_FILE = pathlib.Path(_CFG_FILE) if _CFG_FILE else (ROOT / "配置.json")
CFG = json.loads(_CFG_FILE.read_text())
DB = pathlib.Path(os.environ["SOP_DB"]) if os.environ.get("SOP_DB") else ROOT / CFG.get("数据库位置", "资源/运行记录/运行状态/sop.db")
TZ = timezone(timedelta(hours=8))
MAX_REDO = int(CFG.get("重剪上限", 3))
MAX_PUB_RETRY = int(CFG.get("发布重试上限", 1))
PUB_MODES = ("自动", "仅草稿", "跳过")
HALF_SUCCESS_WORDS = (
    "半成功", "已点发表", "发表按钮已点", "列表无", "列表未见", "未见定时",
    "确认发表", "创作分成", "直接发表", "滞留创建", "单条超时", "疑似重复",
)
PREFIX = {"课程": "课", "直播": "直", "访谈": "访", "论坛": "论"}


def pub_mode(platform):
    """返回某平台的发布模式:自动 / 仅草稿 / 跳过(默认 自动)。"""
    m = (CFG.get("发布平台模式") or {}).get(platform, "自动")
    return m if m in PUB_MODES else "自动"
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".m4v"}
IMG_EXT = {".png", ".jpg", ".jpeg", ".webp"}


def folder(key, default):
    """配置里的文件夹:相对路径按项目根目录算,支持 ~。"""
    p = pathlib.Path(os.path.expanduser(CFG.get(key, default)))
    return p if p.is_absolute() else ROOT / p

GATES = ("挑选", "看片", "选封面", "确认发布")


def gate_on(g):
    return bool((CFG.get("AI代审") or {}).get(g))


def gate_of(kind, old, new):
    """这次流转属于哪个可代审的关卡;None 表示只能人工(如撤回、从需人工恢复)。"""
    if kind == "clip" and old == "候选" and new in ("待剪", "放弃"):
        return "挑选"
    if kind == "clip" and old == "已剪辑" and new in ("已通过", "待剪"):
        return "看片"
    if kind == "pub" and old == "草稿" and new in ("待发布", "已废弃"):
        return "确认发布"
    return None


# ---------------- 状态机 ----------------
# 每个状态 -> 允许转到的状态。标 * 的流转是人工关卡,只能 --by 人工。
SOURCE_FLOW = {
    "待整理": {"已整理", "需人工", "已废弃*"},
    "已整理": {"已复盘", "需人工", "已废弃*"},
    "已复盘": {"需人工", "已整理*", "已废弃*"},     # 已整理 = 让 AI 重新复盘;已废弃 = 整场不剪(要写原因)
    "需人工": {"待整理", "已整理", "已复盘", "已废弃*"},
    "已废弃": {"已复盘*", "已整理*", "待整理*"},          # 改回:回到关掉之前那一步
}
CLIP_FLOW = {
    "候选": {"待剪*", "放弃*"},
    "待剪": {"剪辑中", "放弃*", "候选*"},
    "剪辑中": {"已剪辑", "需人工", "待剪", "放弃*"},          # 剪辑中 -> 待剪 只用于"时长不达标/失败重剪",会计入重剪次数
    "已剪辑": {"已通过*", "待剪*", "需人工", "放弃*"},  # 看片关卡:通过 / 打回(请用 review 命令) / 成片不要了
    "已通过": {"放弃*"},
    "放弃": {"候选*", "待剪*", "已剪辑*", "已通过*"},     # 改回:回到关掉之前那一步
    "需人工": {"候选*", "待剪*", "已剪辑*", "放弃*"},
}
PUB_FLOW = {
    "草稿": {"待发布*", "已废弃*", "需人工"},
    "待发布": {"已定时", "需人工", "半成功", "草稿*", "已废弃*"},
    "半成功": {"已定时*", "已发布*", "需人工*", "草稿*", "已废弃*", "待发布*"},
    "已定时": {"已发布", "需人工", "半成功", "已撤回*"},
    "已发布": {"已撤回*"},
    "已撤回": set(),
    "已废弃": {"草稿*"},
    "需人工": {"草稿*", "待发布*", "已定时*", "已发布*", "已废弃*"},
}
FLOWS = {"source": ("sources", "source_id", SOURCE_FLOW),
         "clip": ("clips", "clip_id", CLIP_FLOW),
         "pub": ("publishes", "publish_id", PUB_FLOW)}

# 需要补的字段(迁移时自动添加,已有则跳过)
NEW_COLUMNS = {
    "sources": {"创建时间": "TEXT", "更新时间": "TEXT"},
    "clips": {
        "重剪次数": "INTEGER DEFAULT 0", "看片结论": "TEXT", "打回原因": "TEXT", "看片人": "TEXT", "看片时间": "TEXT",
        "成片文件": "TEXT", "字幕文件": "TEXT", "剪辑工具": "TEXT", "剪辑工程": "TEXT",
        "封面字候选": "TEXT", "封面字": "TEXT", "封面道具": "TEXT", "剪辑标准版本": "TEXT",
        "剪辑要求": "TEXT",            # 用户挑片段时写给 AI 的要求(和"备注"分开:备注是处理记录)
        "来源文件": "TEXT",            # 片段出自 转录文件/ 里的哪个视频(文件名,可不带扩展名);一场多段录像时必填
        "创建时间": "TEXT", "更新时间": "TEXT"},
    "publishes": {"包装标准版本": "TEXT", "封面竖": "TEXT", "封面横": "TEXT",
                  "后台链接": "TEXT",            # 发布前:平台作品管理页;发布后仍保留
                  "上次核对": "TEXT", "上次核对时间": "TEXT",   # AI 最后一次在平台后台亲眼看到了什么、几点
                  "创建时间": "TEXT", "更新时间": "TEXT"},
}
# 各平台作品管理页(发布前"去后台查看"用)
ADMIN_URL = {"抖音": "https://creator.douyin.com/creator-micro/content/manage",
             "小红书": "https://creator.xiaohongshu.com/new/note-manager",
             "视频号": "https://channels.weixin.qq.com/platform/post/list",
             "B站": "https://member.bilibili.com/platform/upload-manager/article",
             "快手": "https://cp.kuaishou.com/article/manage/video?status=2"}
LOGIN_URL = {"抖音": "https://creator.douyin.com/", "小红书": "https://creator.xiaohongshu.com/login",
             "视频号": "https://channels.weixin.qq.com/login.html", "B站": "https://passport.bilibili.com/login",
             "快手": "https://cp.kuaishou.com/"}
# 人工关卡的决策记录:给了哪些选项、采纳了哪个、否定了哪些、原因标签、备注、附件(参考图等)
DECISIONS = """CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, 时间 TEXT, 关卡 TEXT, 对象ID TEXT,
  采纳 TEXT, 否定 TEXT, 标签 TEXT, 备注 TEXT, 附件 TEXT, 操作者 TEXT)"""
GATE_NAMES = ("整场录像", "挑选", "看片", "选封面", "确认发布", "中途不做")   # 整场录像:整场不剪 / 让 AI 重新复盘;中途不做:AI 环节里你决定不要了
FAULT_GATE = "AI 故障"   # AI 环节出问题被你关掉:单独统计,不算进口味偏好
DECIDE_GATES = GATE_NAMES + (FAULT_GATE,)
EVENTS = """CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, 时间 TEXT, 对象 TEXT, 对象ID TEXT,
  动作 TEXT, 旧值 TEXT, 新值 TEXT, 操作者 TEXT, 备注 TEXT)"""
META = "CREATE TABLE IF NOT EXISTS meta (键 TEXT PRIMARY KEY, 值 TEXT)"


def now():
    return datetime.now(TZ).isoformat(timespec="seconds")


def die(msg, code=2):
    print("❌ " + msg)
    sys.exit(code)


def conn():
    if not DB.exists():
        die(f"找不到数据库 {DB}")
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def cols(c, table):
    return [r[1] for r in c.execute(f"pragma table_info({table})")]


def log(c, obj, oid, action, old, new, by, note=""):
    c.execute("insert into events (时间,对象,对象ID,动作,旧值,新值,操作者,备注) values (?,?,?,?,?,?,?,?)",
              (now(), obj, oid, action, old, new, by, note))


def row(c, kind, oid):
    table, key, _ = FLOWS[kind]
    r = c.execute(f"select * from {table} where {key}=?", (oid,)).fetchone()
    if not r:
        die(f"找不到 {kind} {oid}")
    return r


def append_note(old, note):
    if not note:
        return old
    stamp = datetime.now(TZ).strftime("%m-%d %H:%M")
    return ((old + "\n") if old else "") + f"[{stamp}] {note}"


# ---------------- 命令 ----------------
def cmd_migrate(a):
    c = conn()
    c.execute(EVENTS)
    c.execute(META)
    c.execute(DECISIONS)
    added = []
    for t, spec in NEW_COLUMNS.items():
        have = cols(c, t)
        for k, typ in spec.items():
            if k not in have:
                c.execute(f'alter table {t} add column "{k}" {typ}')
                added.append(f"{t}.{k}")
    c.execute("update clips set 重剪次数=0 where 重剪次数 is null")
    for plat, url in ADMIN_URL.items():
        c.execute("update publishes set 后台链接=? where 平台=? and coalesce(后台链接,'')=''", (url, plat))
    # 旧数据规整:素材状态"已生成"(旧复盘池)= 已复盘
    for r in c.execute("select source_id,状态 from sources where 状态='已生成'").fetchall():
        c.execute("update sources set 状态='已复盘' where source_id=?", (r[0],))
        log(c, "source", r[0], "迁移规整状态", "已生成", "已复盘", "迁移脚本")
    # 旧 Notion 里备注"废弃·绝不发布"、但当时没有废弃状态只能留草稿的记录 -> 已废弃
    for r in c.execute("select publish_id,状态 from publishes where 状态='草稿' and 备注 like '%废弃%绝不发布%'").fetchall():
        c.execute("update publishes set 状态='已废弃' where publish_id=?", (r[0],))
        log(c, "pub", r[0], "迁移规整状态", "草稿", "已废弃", "迁移脚本", "旧备注写明老师审核'绝不发布'")
    # 已剪辑但成片时长为空的,尝试从扩展字段补
    for r in c.execute("select clip_id,扩展 from clips where 成片时长_秒 is null and 扩展 is not null").fetchall():
        try:
            v = json.loads(r[1]).get("成片时长(秒)")
            if v not in (None, ""):
                c.execute("update clips set 成片时长_秒=? where clip_id=?", (float(v), r[0]))
                log(c, "clip", r[0], "迁移补成片时长", None, str(v), "迁移脚本")
        except Exception:
            pass
    # 从发布记录的汇总字段补(旧发布池里有"切片·成片时长(秒)")
    for r in c.execute("select p.clip_id, p.扩展 from publishes p join clips k on k.clip_id=p.clip_id "
                       "where k.成片时长_秒 is null").fetchall():
        try:
            v = json.loads(r[1] or "{}").get("切片·成片时长(秒)")
            if v not in (None, ""):
                c.execute("update clips set 成片时长_秒=? where clip_id=? and 成片时长_秒 is null", (float(v), r[0]))
                log(c, "clip", r[0], "迁移补成片时长", None, str(v), "迁移脚本", "取自发布记录")
        except Exception:
            pass
    c.execute("insert or replace into meta values ('结构版本','2')")
    c.execute("insert or replace into meta values ('迁移时间',?)", (now(),))
    c.commit()
    print("✅ 迁移完成。新增字段:" + (", ".join(added) if added else "无(已是最新)"))


def resolve_path(raw):
    """兼容旧库相对路径前缀(如 成片/ → 资源/内容/成片/)。"""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    q = pathlib.Path(os.path.expanduser(s))
    if q.is_absolute():
        return q
    cand = ROOT / q
    if cand.exists():
        return cand
    for prefix, cfg_key, default in (
        ("成片/", "成片目录", "资源/内容/成片"),
        ("工作区/", "工作区目录", "资源/内容/工作区"),
        ("待加工/", "待加工目录", "资源/内容/待加工"),
        ("学习/", "学习目录", "标准/学习"),
    ):
        if s.startswith(prefix):
            return folder(cfg_key, default) / s[len(prefix):]
    return cand


SCHEMA = """
CREATE TABLE sources (
  source_id TEXT PRIMARY KEY,
  来源 TEXT NOT NULL,
  日期 TEXT, 标题 TEXT, 时长 TEXT, 原片位置 TEXT, 本地文件夹 TEXT,
  摘要 TEXT, 评分 TEXT, 状态 TEXT, 备注 TEXT,
  扩展 TEXT, notion_page_id TEXT
);
CREATE TABLE clips (
  clip_id TEXT PRIMARY KEY,
  来源 TEXT NOT NULL, source_id TEXT REFERENCES sources(source_id),
  原编号 TEXT, 标题 TEXT, 开头钩子 TEXT, 概要 TEXT, 理由 TEXT,
  起始 TEXT, 结束 TEXT, 原始时长_秒 REAL, 成片时长_秒 REAL,
  优先级 TEXT, 选题类型 TEXT, 钩子类型 TEXT, 时效性 TEXT,
  状态 TEXT, 本地文件夹 TEXT, 备注 TEXT,
  扩展 TEXT, notion_page_id TEXT
);
CREATE TABLE publishes (
  publish_id TEXT PRIMARY KEY,
  clip_id TEXT REFERENCES clips(clip_id), 来源 TEXT NOT NULL,
  平台 TEXT NOT NULL, 状态 TEXT,
  标题 TEXT, 简介 TEXT, 标签 TEXT, 封面 TEXT,
  候选标题 TEXT, 推荐 TEXT, 选用 TEXT, 标题句式 TEXT, 封面类型 TEXT, 文案标准版本 TEXT,
  发布时间 TEXT, 作品链接 TEXT,
  评论摘要 TEXT, 复盘结论 TEXT, 备注 TEXT,
  扩展 TEXT, notion_page_id TEXT
);
CREATE TABLE metrics (
  publish_id TEXT REFERENCES publishes(publish_id),
  时间档 TEXT,
  播放 REAL, 完播率 REAL, 平均播放时长 REAL, 点赞 REAL, 评论 REAL, 收藏 REAL, 转发 REAL, 涨粉 REAL,
  采集时间 TEXT,
  PRIMARY KEY (publish_id, 时间档)
);
CREATE VIEW v_performance AS
SELECT p.publish_id, p.来源, p.平台, p.状态, p.标题, p.标题句式, p.封面类型, p.发布时间, p.作品链接,
       c.clip_id, c.选题类型, c.钩子类型, c.成片时长_秒,
       m.时间档, m.播放, m.完播率, m.平均播放时长, m.点赞, m.评论, m.收藏, m.转发, m.涨粉
FROM publishes p
LEFT JOIN clips c ON c.clip_id = p.clip_id
LEFT JOIN metrics m ON m.publish_id = p.publish_id;
"""


def cmd_init(a):
    """新用户:建一个空数据库(已存在则不动)。"""
    if DB.exists():
        print(f"数据库已存在:{DB},不覆盖。如需补字段请运行 migrate。")
        return
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB)
    c.executescript(SCHEMA)
    c.commit(); c.close()
    DB.chmod(0o600)
    cmd_migrate(a)
    print(f"✅ 已建空数据库:{DB}")


def cmd_summary(a):
    c = conn()
    out = {}
    for kind, (t, key, _) in FLOWS.items():
        out[t] = {r[0]: r[1] for r in c.execute(f"select 状态,count(*) from {t} group by 1")}
    out["metrics"] = c.execute("select count(*) from metrics").fetchone()[0]
    print(json.dumps(out, ensure_ascii=False, indent=1))


def parse_t(s):
    if not s:
        return None
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=TZ)
    except ValueError:
        return None


def pending(c):
    """返回待办清单:[{环节, 执行者, 对象: [...], 说明}]。监测脚本靠它判断有没有活。"""
    platforms = CFG.get("发布平台", ["抖音"])
    t = datetime.now(TZ)
    q = lambda s, *p: [r[0] for r in c.execute(s, p)]
    todo = []

    def add(stage, who, ids, note):
        if ids:
            todo.append({"环节": stage, "执行者": who, "对象": ids, "说明": note})

    # 0 整理:待加工文件夹根部有已录完(10 分钟内没再写入)的录像文件
    inbox = folder("待加工目录", "待加工")
    files = []
    if inbox.is_dir():
        for f in sorted(inbox.iterdir()):
            if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in VIDEO_EXT \
                    and (t.timestamp() - f.stat().st_mtime) > 600:
                files.append(f.name)
    add("0-整理", "AI", files, "待加工文件夹里有已录完、未整理的录像")
    add("1-复盘选片", "AI", q("select source_id from sources where 状态='已整理'"), "素材已整理,待转写、复盘、挑候选切片")
    add("人工-零候选", "人工", q("select s.source_id from sources s where s.状态='已复盘' and not exists "
                              "(select 1 from clips k where k.source_id=s.source_id)"),
        "复盘没挑出可剪的片段:确认整场不剪(写原因),或让 AI 重新复盘")
    gate = lambda g, human, ai: (("AI", ai) if gate_on(g) else ("人工", human))
    w, n = gate("挑选", "人工-挑选", "代审-挑选")
    add(n, w, q("select clip_id from clips where 状态='候选'"),
        "AI 代审已开:AI 按选题标准替你挑" if w == "AI" else "候选切片等你挑:要剪的改'待剪'")
    stale = (t - timedelta(hours=3)).isoformat()
    add("2-剪辑", "AI", q("select clip_id from clips where 状态='待剪'") +
        q("select clip_id from clips where 状态='剪辑中' and coalesce(更新时间,'')<?", stale),
        "待剪的切片(含中断超过 3 小时的'剪辑中')")
    w, n = gate("看片", "3-看片", "代审-看片")
    add(n, w, q("select clip_id from clips where 状态='已剪辑'"),
        "AI 代审已开:AI 按剪辑标准替你看片" if w == "AI" else "成片等看片人看:通过 / 打回")
    miss = []
    for cid in q("select clip_id from clips where 状态='已通过'"):
        have = set(q("select 平台 from publishes where clip_id=?", cid))
        if any(p not in have for p in platforms):
            miss.append(cid)
    add("4-文案", "AI", miss, "看片已通过,还没有目标平台的发布草稿")
    ph = ",".join("?" * len(platforms))
    # 封面三步:AI 出竖版候选(封面/候选/) → 用户选一张(写入 封面竖) → AI 按它出横版(封面横) → 用户审核
    need_cand, need_pick, need_h, ready = [], [], [], []
    for r in c.execute(f"select p.publish_id,p.封面竖,p.封面横,p.封面,k.本地文件夹 from publishes p left join clips k "
                       f"on k.clip_id=p.clip_id where p.状态='草稿' and p.平台 in ({ph})", platforms):
        v, h = r["封面竖"] or r["封面"], r["封面横"]
        clip_dir = resolve_path(r["本地文件夹"])
        cand = clip_dir / "封面" / "候选" if clip_dir else None
        has_cand = bool(cand and cand.is_dir() and any(p.suffix.lower() in IMG_EXT for p in cand.iterdir()))
        if not v:
            (need_pick if has_cand else need_cand).append(r["publish_id"])
        elif not h:
            need_h.append(r["publish_id"])
        else:
            ready.append(r["publish_id"])
    add("5-封面", "AI", need_cand + need_h, "草稿还没有封面候选,或已选定竖封面、还缺横版")
    w, n = gate("选封面", "人工-选封面", "代审-选封面")
    add(n, w, need_pick, "AI 代审已开:AI 替你从候选里选一张" if w == "AI" else "封面候选已出,等你选一张(工作台「封面与发布」)")
    w, n = gate("确认发布", "人工-审核发布", "代审-发布")
    add(n, w, ready, "AI 代审已开:AI 检查后直接授权定时发布" if w == "AI" else "草稿已齐(文案+竖横封面),等你审核:要发的改'待发布'")
    active_plats = [p for p in platforms if pub_mode(p) != "跳过"]
    skipped_plats = [p for p in platforms if pub_mode(p) == "跳过"]
    if active_plats:
        aph = ",".join("?" * len(active_plats))
        draft_plats = [p for p in active_plats if pub_mode(p) == "仅草稿"]
        pub_note = "已授权,待设定时发布" + (f"（{'/'.join(draft_plats)} 为仅草稿模式）" if draft_plats else "")
        add("6-发布", "AI", q(f"select publish_id from publishes where 状态='待发布' and 平台 in ({aph})", *active_plats),
            pub_note)
    if skipped_plats:
        sph = ",".join("?" * len(skipped_plats))
        add("人工-暂缓发布平台", "人工",
            q(f"select publish_id from publishes where 状态='待发布' and 平台 in ({sph})", *skipped_plats),
            f"配置.发布平台模式 设为「跳过」的平台({'/'.join(skipped_plats)}):不自动发布,请人工处理或调整配置")
    add("人工-半成功待核实", "人工", q("select publish_id from publishes where 状态='半成功'"),
        "已提交或超时未确认(平台可能已有稿):禁止直接重传,请先去平台后台核对再改状态")
    due_fill, due_metric = [], []
    other = []
    for r in c.execute("select publish_id,平台,状态,发布时间,作品链接 from publishes where 状态 in ('已定时','已发布')"):
        pt = parse_t(r["发布时间"])
        if r["平台"] not in platforms:
            if r["状态"] == "已定时" and pt and pt <= t:
                other.append(r["publish_id"])
            continue
        if r["状态"] == "已定时" and pt and pt <= t:
            due_fill.append(r["publish_id"])
        if r["状态"] == "已发布" and r["作品链接"] and pt:
            have = set(q("select 时间档 from metrics where publish_id=?", r["publish_id"]))
            for tier, h in (("24h", 24), ("72h", 72), ("7d", 168)):
                if pt + timedelta(hours=h) <= t and tier not in have:
                    due_metric.append(r["publish_id"])
                    break
    add("7-数据复盘", "AI", due_fill + due_metric, "到点的定时作品待回填链接;已发布满 24h/72h/7d 待采集数据")
    add("人工-非启用平台", "人工", other, "未启用平台(配置.发布平台 之外)上已到点的定时作品:需人工确认,或在配置里启用该平台")
    add("人工-补链接", "人工", q("select publish_id from publishes where 状态='已发布' and coalesce(作品链接,'')=''"),
        "已发布但没有作品链接,没法采集数据(可让 AI 去平台后台找)")
    # 8 偏好复盘:你在关卡上的采纳/否定攒够样本(距上次复盘新增 ≥20 条决策)就让 AI 总结一次
    last = (c.execute("select 值 from meta where 键='偏好复盘时间'").fetchone() or [""])[0]
    try:
        n_new = c.execute("select count(*) from decisions where 时间>?", (last,)).fetchone()[0]
    except sqlite3.OperationalError:
        n_new = 0
    if n_new >= int(CFG.get("偏好复盘样本", 20)):
        add("8-偏好复盘", "AI", [f"新增决策 {n_new} 条"], "关卡上的采纳/否定攒够了,总结你的偏好、提标准修改提案")
    need = q("select '素材 '||source_id from sources where 状态='需人工'") + \
        q("select '切片 '||clip_id from clips where 状态='需人工'") + \
        q("select '发布 '||publish_id from publishes where 状态='需人工'")
    add("人工-需人工", "人工", need, "看备注里的原因,处理后把状态改回上一个状态")
    return todo


def cmd_next(a):
    c = conn()
    todo = pending(c)
    if a.json:
        print(json.dumps(todo, ensure_ascii=False, indent=1))
        return
    if not todo:
        print("NONE 没有待办")
    for x in todo:
        tag = "ACTION" if x["执行者"] == "AI" else "NOTICE"
        print(f"{tag} {x['环节']} ({len(x['对象'])}) {x['说明']}: " + ", ".join(x["对象"][:8]) +
              (" …" if len(x["对象"]) > 8 else ""))


def cmd_show(a):
    c = conn()
    r = row(c, a.kind, a.id)
    d = {k: r[k] for k in r.keys() if r[k] not in (None, "")}
    ev = [dict(e) for e in c.execute("select 时间,动作,旧值,新值,操作者,备注 from events where 对象=? and 对象ID=? "
                                     "order by id desc limit 10", (a.kind, a.id))]
    print(json.dumps({"记录": d, "最近操作": ev}, ensure_ascii=False, indent=1))


def cmd_list(a):
    c = conn()
    table, key, _ = FLOWS[a.kind]
    sql, p = f"select * from {table} where 1=1", []
    if a.status:
        sql += " and 状态=?"; p.append(a.status)
    if a.source_type:
        sql += " and 来源=?"; p.append(a.source_type)
    show = {"source": ["source_id", "来源", "日期", "状态", "标题"],
            "clip": ["clip_id", "状态", "成片时长_秒", "重剪次数", "标题"],
            "pub": ["publish_id", "平台", "状态", "发布时间", "标题"]}[a.kind]
    for r in c.execute(sql + f" order by {key}", p):
        print(" | ".join(str(r[k] if r[k] is not None else "") for k in show))


def check_by(by):
    if by not in ("AI", "人工", "AI代审", "监测"):
        die("--by 只能是 AI、人工、AI代审 或 监测")


def pub_retry_count(c, pid):
    """统计该发布记录当前一轮(自上次草稿/终态后)连续失败(待发布→需人工/半成功)的次数。"""
    n = 0
    for e in c.execute("select 旧值,新值 from events where 对象='pub' and 对象ID=? and 动作='改状态' order by id desc limit 50", (pid,)):
        if e["新值"] in ("已定时", "已发布", "草稿", "已废弃"):
            break
        if e["旧值"] == "待发布" and e["新值"] in ("需人工", "半成功"):
            n += 1
    return n


def is_half_success(c, pid, note=""):
    """最近一次失败备注(或当前备注末行)是否命中半成功/超时未确认信号。"""
    ev = c.execute("select 备注 from events where 对象='pub' and 对象ID=? and 动作='改状态' and 新值 in ('需人工','半成功') "
                   "order by id desc limit 1", (pid,)).fetchone()
    last_ev = (ev["备注"] if ev else "") or ""
    last_line = [ln.strip() for ln in (note or "").splitlines() if ln.strip()]
    tail = last_line[-1] if last_line else ""
    hay = last_ev + "\n" + tail
    return any(w in hay for w in HALF_SUCCESS_WORDS)


def transition(c, kind, oid, new, by, note=""):
    table, key, flow = FLOWS[kind]
    r = row(c, kind, oid)
    old = r["状态"]
    if old == new:
        return old
    allowed = flow.get(old)
    if allowed is None:
        die(f"{oid} 当前状态'{old}'不在流程定义里,请人工处理")
    plain = {s.rstrip("*") for s in allowed}
    if new not in plain:
        die(f"{oid}:不允许从'{old}'改到'{new}'。允许:" + "、".join(sorted(s.rstrip('*') + ('(仅人工)' if s.endswith('*') else '') for s in allowed)))
    # 监测自动重试:仅允许 发布「需人工」→「待发布」,且必须通过半成功/跳过平台/重试上限三道硬闸
    monitor_ok = False
    if by == "监测" and kind == "pub" and old == "需人工" and new == "待发布":
        if pub_mode(r["平台"]) == "跳过":
            die(f"{oid}:平台「{r['平台']}」在配置.发布平台模式中设为「跳过」,禁止监测自动翻回待发布")
        if is_half_success(c, oid, r["备注"] or ""):
            die(f"{oid}:最近失败疑似半成功/超时未确认,按铁律禁止自动翻回待发布,请人工核对平台后台")
        fails = pub_retry_count(c, oid)
        if fails > MAX_PUB_RETRY:
            die(f"{oid}:本轮已失败 {fails} 次(重试上限 {MAX_PUB_RETRY} 次),按铁律禁止再自动翻回待发布")
        monitor_ok = True
    if (new + "*") in allowed and by != "人工" and not monitor_ok:
        g = gate_of(kind, old, new)
        if not (by == "AI代审" and g and gate_on(g)):
            hint = f"(用户可在工作台打开「AI 代审·{g}」)" if g else ""
            die(f"{oid}:'{old}'→'{new}'是人工关卡,只能由人工执行(--by 人工)。AI 不得代替用户执行。{hint}")
    if by == "AI代审" and not ((new + "*") in allowed):
        by = "AI"
    extra = {}
    if kind == "clip" and new == "已剪辑":
        lo, hi = CFG.get("成片时长", [60, 180])
        d = r["成片时长_秒"]
        if not r["成片文件"]:
            die(f"{oid}:还没登记成片文件(update clip {oid} 成片文件=...),不能提交看片")
        if d is None or not (lo <= float(d) <= hi):
            die(f"{oid}:成片时长 {d} 秒不在 {lo}–{hi} 秒内,不得提交看片。请重剪(set clip {oid} 待剪,会计入重剪次数)")
    if kind == "clip" and old == "剪辑中" and new == "待剪":
        n = (r["重剪次数"] or 0) + 1
        extra["重剪次数"] = n
        if n >= MAX_REDO:
            new = "需人工"
            note = append_note(note, f"累计重剪 {n} 次仍未通过,按规则转需人工")
    sets = {"状态": new, "更新时间": now(), **extra}
    if note:
        sets["备注"] = append_note(r["备注"], note)
    c.execute(f"update {table} set " + ",".join(f'"{k}"=?' for k in sets) + f" where {key}=?", (*sets.values(), oid))
    log(c, kind, oid, "改状态", old, new, by, note)
    return new


def cmd_set(a):
    check_by(a.by)
    c = conn()
    new = transition(c, a.kind, a.id, a.status, a.by, a.note or "")
    c.commit()
    print(f"✅ {a.id} → {new}")


def cmd_delete(a):
    """仅限人工从 SQLite 移除不再需要的记录(绝不删除硬盘上的任何原片或文件),并在 events 表留痕。"""
    if a.by != "人工":
        die("删除数据库记录只能由人工执行(--by 人工),AI 不得自动删库")
    c = conn()
    r = row(c, a.kind, a.id)
    old_st = r["状态"] if "状态" in r.keys() else ""
    note = a.note or "人工从数据库移除"
    removed = []
    if a.kind == "pub":
        c.execute("delete from metrics where publish_id=?", (a.id,))
        c.execute("delete from publishes where publish_id=?", (a.id,))
        removed.append(f"发布 {a.id}")
    elif a.kind == "clip":
        pids = [x[0] for x in c.execute("select publish_id from publishes where clip_id=?", (a.id,))]
        for pid in pids:
            c.execute("delete from metrics where publish_id=?", (pid,))
        c.execute("delete from publishes where clip_id=?", (a.id,))
        c.execute("delete from clips where clip_id=?", (a.id,))
        removed.append(f"切片 {a.id}" + (f"(含 {len(pids)} 条关联发布)" if pids else ""))
    elif a.kind == "source":
        cids = [x[0] for x in c.execute("select clip_id from clips where source_id=?", (a.id,))]
        for cid in cids:
            pids = [x[0] for x in c.execute("select publish_id from publishes where clip_id=?", (cid,))]
            for pid in pids:
                c.execute("delete from metrics where publish_id=?", (pid,))
            c.execute("delete from publishes where clip_id=?", (cid,))
        c.execute("delete from clips where source_id=?", (a.id,))
        c.execute("delete from sources where source_id=?", (a.id,))
        removed.append(f"素材 {a.id}" + (f"(含 {len(cids)} 条关联切片)" if cids else ""))
    log(c, a.kind, a.id, "删除记录", old_st, None, "人工", note)
    c.commit()
    print("✅ 已从 SQLite 移除:" + "、".join(removed))


def cmd_update(a):
    check_by(a.by)
    c = conn()
    table, key, _ = FLOWS[a.kind]
    r = row(c, a.kind, a.id)
    have = cols(c, table)
    sets = {}
    for kv in a.pairs:
        if "=" not in kv:
            die(f"参数格式应为 字段=值:{kv}")
        k, v = kv.split("=", 1)
        if k in ("状态", key):
            die(f"'{k}'不能用 update 改;改状态请用 set / review 命令")
        if k not in have:
            die(f"表 {table} 没有字段'{k}'。可用字段:" + "、".join(have))
        sets[k] = None if v == "" else v
    if "备注" in sets:
        sets["备注"] = append_note(r["备注"], sets["备注"])
    sets["更新时间"] = now()
    c.execute(f"update {table} set " + ",".join(f'"{k}"=?' for k in sets) + f" where {key}=?", (*sets.values(), a.id))
    for k, v in sets.items():
        if k != "更新时间":
            log(c, a.kind, a.id, "改字段 " + k, str(r[k]) if k in r.keys() else None, v, a.by)
    c.commit()
    print(f"✅ {a.id} 已更新:" + "、".join(k for k in sets if k != "更新时间"))


def cmd_review(a):
    if a.by != "人工" and not (a.by == "AI代审" and gate_on("看片")):
        die("看片是人工关卡,只能 --by 人工。AI 不得代替看片人做结论。(用户可在工作台打开「AI 代审·看片」)")
    who = a.by
    c = conn()
    r = row(c, "clip", a.id)
    if r["状态"] != "已剪辑":
        die(f"{a.id} 当前是'{r['状态']}',只有'已剪辑'的切片能看片")
    if a.result == "通过":
        lo, hi = CFG.get("成片时长", [60, 180])
        d = r["成片时长_秒"]
        if d is None or not (lo <= float(d) <= hi):
            die(f"{a.id} 成片时长 {d} 秒不在 {lo}–{hi} 秒内,按规则不能通过,请打回重剪")
        transition(c, "clip", a.id, "已通过", who, a.reason or "")
    else:
        if not a.reason:
            die("打回必须写原因:--reason '哪个时间点、什么问题'")
        n = (r["重剪次数"] or 0) + 1
        c.execute("update clips set 重剪次数=? where clip_id=?", (n, a.id))
        if n >= MAX_REDO:
            c.execute("update clips set 状态='需人工', 更新时间=?, 备注=? where clip_id=?",
                      (now(), append_note(r["备注"], f"看片打回:{a.reason};累计重剪 {n} 次,按规则转需人工"), a.id))
            log(c, "clip", a.id, "看片打回", "已剪辑", "需人工", who, a.reason)
        else:
            transition(c, "clip", a.id, "待剪", who, "看片打回:" + a.reason)
    c.execute("update clips set 看片结论=?, 打回原因=?, 看片人=?, 看片时间=? where clip_id=?",
              (a.result, a.reason if a.result == "打回" else None, a.reviewer or ("AI代审" if who == "AI代审" else "用户"), now(), a.id))
    c.commit()
    print(f"✅ {a.id} 看片{a.result}" + (f",当前状态:{c.execute('select 状态 from clips where clip_id=?', (a.id,)).fetchone()[0]}"))


def secs(t):
    try:
        h, m, s = (t or "").split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    except ValueError:
        return None


ACTIVE_CLIP = ("候选", "待剪", "剪辑中", "已剪辑", "已通过", "需人工")


def overlaps(c, only=None):
    """同一场录像里,时间段互相重叠的片段:{clip_id: [{"片段":..., "标题":..., "秒":...}]}。
    放弃的不算;两条都在做(候选及以后)才提示。"""
    out = {}
    rs = [dict(r) for r in c.execute("select clip_id,source_id,起始,结束,标题,状态 from clips")]
    by = {}
    for r in rs:
        if r["状态"] in ACTIVE_CLIP:
            by.setdefault(r["source_id"], []).append(r)
    for group in by.values():
        for a in group:
            if only and a["clip_id"] != only:
                continue
            a0, a1 = secs(a["起始"]), secs(a["结束"])
            if a0 is None or a1 is None:
                continue
            for b in group:
                if b is a:
                    continue
                b0, b1 = secs(b["起始"]), secs(b["结束"])
                if b0 is None or b1 is None:
                    continue
                ov = min(a1, b1) - max(a0, b0)
                if ov > 0:
                    out.setdefault(a["clip_id"], []).append({"片段": b["clip_id"], "标题": b["标题"], "状态": b["状态"], "秒": round(ov)})
    return out


def cmd_overlap(a):
    c = conn()
    row(c, "clip", a.id)
    hit = overlaps(c, a.id).get(a.id, [])
    if not hit:
        print(f"✅ {a.id} 和同一场录像里其他在做的片段没有重叠")
        return
    for h in hit:
        print(f"⚠️ {a.id} 与 {h['片段']}({h['状态']})重叠 {h['秒']} 秒:{h['标题']}")


def cmd_checked(a):
    c = conn()
    r = row(c, "pub", a.id)
    t = now()
    c.execute("update publishes set 上次核对=?, 上次核对时间=?, 更新时间=? where publish_id=?", (a.text, t, t, a.id))
    log(c, "pub", a.id, "平台核对", r["上次核对"] if "上次核对" in r.keys() else None, a.text, a.by)
    c.commit()
    print(f"✅ {a.id} 已记核对:{a.text}")


def record_decision(c, gate, oid, adopt="", reject="", tags="", note="", files="", by="人工"):
    c.execute(DECISIONS)
    c.execute("insert into decisions (时间,关卡,对象ID,采纳,否定,标签,备注,附件,操作者) values (?,?,?,?,?,?,?,?,?)",
              (now(), gate, oid, adopt or None, reject or None, tags or None, note or None, files or None, by))


def cmd_decide(a):
    check_by(a.by)
    if a.关卡 not in DECIDE_GATES:
        die("关卡只能是:" + "、".join(DECIDE_GATES))
    c = conn()
    record_decision(c, a.关卡, a.对象, a.采纳, a.否定, a.标签, a.备注, a.附件, a.by)
    c.commit()
    print(f"✅ 已记录 {a.关卡} 决策:{a.对象}")


def cmd_decisions(a):
    c = conn()
    c.execute(DECISIONS)
    for r in c.execute("select * from decisions order by id"):
        print(" | ".join(f"{k}={r[k]}" for k in r.keys() if r[k] not in (None, "")))


def cmd_pref_done(a):
    check_by(a.by)
    c = conn()
    c.execute("insert or replace into meta (键,值) values ('偏好复盘时间',?)", (now(),))
    log(c, "meta", "偏好复盘时间", "偏好复盘", None, now(), a.by)
    c.commit()
    print("✅ 已记下偏好复盘时间,攒够新的决策再复盘")


def load_json(p):
    try:
        return json.loads(pathlib.Path(p).read_text())
    except Exception as e:
        die(f"读取 {p} 失败:{e}")


def cmd_add_source(a):
    check_by(a.by)
    c = conn()
    pre = PREFIX.get(a.来源)
    if not pre:
        die(f"未知来源'{a.来源}'。配置里的来源类型:{CFG.get('来源类型')};新来源请先在 db.py 的 PREFIX 里加缩写")
    sid = f"{pre}-{a.日期.replace('-', '')}" + (f"-{a.序号}" if a.序号 else "")
    if c.execute("select 1 from sources where source_id=?", (sid,)).fetchone():
        die(f"素材 {sid} 已存在(同一天同来源有多场时请加 --序号 2)")
    c.execute("insert into sources (source_id,来源,日期,标题,原片位置,本地文件夹,状态,创建时间,更新时间) values (?,?,?,?,?,?,?,?,?)",
              (sid, a.来源, a.日期, a.标题, a.原片位置, a.本地文件夹, a.状态, now(), now()))
    log(c, "source", sid, "新建", None, a.状态, a.by)
    c.commit()
    print(f"✅ 新建素材 {sid}")


CLIP_FIELDS = ["标题", "开头钩子", "概要", "理由", "起始", "结束", "原始时长_秒", "优先级", "选题类型", "钩子类型", "时效性", "来源文件"]


def cmd_add_clips(a):
    data = load_json(a.file)
    c = conn()
    src = row(c, "source", data["source_id"])
    day = src["日期"].replace("-", "")
    sid_tail = src["source_id"].split("-", 1)[1]  # 20261126 或 20261126-2
    start = c.execute("select count(*) from clips where source_id=?", (src["source_id"],)).fetchone()[0]
    fields = [k for k in CLIP_FIELDS if k in cols(c, "clips")]
    tdir = folder("工作区目录", "资源/内容/工作区") / src["source_id"] / "转录文件"
    videos = {p.stem for p in tdir.iterdir() if p.suffix.lower() in VIDEO_EXT} if tdir.is_dir() else set()
    made = []
    for i, it in enumerate(data["clips"], start + 1):
        miss = [k for k in ("标题", "起始", "结束", "选题类型", "钩子类型") if not it.get(k)]
        if miss:
            die(f"第 {i - start} 条缺字段:{miss}")
        if it.get("来源文件"):
            it["来源文件"] = pathlib.Path(str(it["来源文件"]).strip()).stem
            if videos and it["来源文件"] not in videos:
                die(f"第 {i - start} 条的来源文件「{it['来源文件']}」不在 {tdir.relative_to(ROOT)} 里。可选:" + "、".join(sorted(videos)))
        elif len(videos) > 1:
            die(f"第 {i - start} 条缺「来源文件」:这场有 {len(videos)} 段录像,要写明出自哪一段(文件名):" + "、".join(sorted(videos)))
        cid = f"{src['source_id']}-{i:02d}"            # 同一天有第 2 场(素材 ID 带 -2)时,片段编号也带上,不会撞号
        c.execute("insert into clips (clip_id,来源,source_id,原编号,状态,重剪次数,创建时间,更新时间," +
                  ",".join(fields) + ") values (" + ",".join("?" * (8 + len(fields))) + ")",
                  (cid, src["来源"], src["source_id"], f"{sid_tail}-{i:02d}", "候选", 0, now(), now(),
                   *[it.get(k) for k in fields]))
        log(c, "clip", cid, "新建", None, "候选", "AI")
        made.append(cid)
    c.commit()
    print(f"✅ 写入 {len(made)} 条候选:" + ", ".join(made))


PUB_FIELDS = ["标题", "简介", "标签", "推荐", "标题句式", "封面类型", "文案标准版本"]


def cmd_add_pub(a):
    data = load_json(a.file)
    c = conn()
    clip = row(c, "clip", data["clip_id"])
    if clip["状态"] != "已通过":
        die(f"{clip['clip_id']} 是'{clip['状态']}',只有看片'已通过'的切片才能写文案")
    for it in data["publishes"]:
        pid = f"{clip['clip_id']}@{it['平台']}"
        if c.execute("select 1 from publishes where publish_id=?", (pid,)).fetchone():
            print(f"⚠️ {pid} 已存在,跳过(不覆盖用户可能改过的标题)")
            continue
        cands = it.get("候选标题", [])
        if len(cands) < 3:
            die(f"{pid}:候选标题至少 3 个")
        c.execute("insert into publishes (publish_id,clip_id,来源,平台,状态,候选标题,创建时间,更新时间," +
                  ",".join(PUB_FIELDS) + ") values (" + ",".join("?" * (8 + len(PUB_FIELDS))) + ")",
                  (pid, clip["clip_id"], clip["来源"], it["平台"], "草稿", json.dumps(cands, ensure_ascii=False),
                   now(), now(), *[it.get(k) for k in PUB_FIELDS]))
        if ADMIN_URL.get(it["平台"]) and "后台链接" in cols(c, "publishes"):
            c.execute("update publishes set 后台链接=? where publish_id=?", (ADMIN_URL[it["平台"]], pid))
        log(c, "pub", pid, "新建", None, "草稿", "AI")
        print(f"✅ 新建发布草稿 {pid}")
    if data.get("封面字候选"):
        c.execute("update clips set 封面字候选=?, 封面字=coalesce(封面字,?), 封面道具=coalesce(封面道具,?), 更新时间=? where clip_id=?",
                  (json.dumps(data["封面字候选"], ensure_ascii=False), data["封面字候选"][0].get("文字"),
                   data["封面字候选"][0].get("道具"), now(), clip["clip_id"]))
    c.commit()


def cmd_add_metrics(a):
    data = load_json(a.file)
    c = conn()
    for m in data:
        row(c, "pub", m["publish_id"])
        if m.get("时间档") not in ("24h", "72h", "7d", "未标注"):
            die(f"{m['publish_id']}:时间档只能是 24h / 72h / 7d / 未标注")
        keys = ["播放", "完播率", "平均播放时长", "点赞", "评论", "收藏", "转发", "涨粉"]
        c.execute("insert or replace into metrics (publish_id,时间档," + ",".join(keys) + ",采集时间) values (" +
                  ",".join("?" * (len(keys) + 3)) + ")",
                  (m["publish_id"], m["时间档"], *[m.get(k) for k in keys], now()))
        log(c, "pub", m["publish_id"], "写入数据 " + m["时间档"], None, json.dumps({k: m.get(k) for k in keys}, ensure_ascii=False), "AI")
    c.commit()
    print(f"✅ 写入 {len(data)} 条数据")


def cmd_plan_slots(a):
    """按配置.发布排期给待发布排定时:每天最多 N 条(默认=时间点个数),占满则顺延下一天。
    新排出的时间直接写进 publishes.发布时间(不再只打印 SLOT)。"""
    c = conn()
    s = CFG.get("发布排期", {"时间点": ["10:00", "12:00"], "每天最多条数": 2, "最少提前小时": 2, "最多天数": 14})
    points = s.get("时间点") or ["10:00", "12:00"]
    day_cap = int(s.get("每天最多条数") or len(points))
    t = datetime.now(TZ)
    earliest, latest = t + timedelta(hours=s["最少提前小时"]), t + timedelta(days=s["最多天数"])
    taken = {}       # 平台 -> set("YYYY-MM-DD HH:MM")
    day_count = {}   # 平台 -> {"YYYY-MM-DD": n}
    wrote = 0

    def mark(plat, pt):
        k = pt.strftime("%Y-%m-%d %H:%M")
        d = pt.strftime("%Y-%m-%d")
        taken.setdefault(plat, set()).add(k)
        day_count.setdefault(plat, {})
        day_count[plat][d] = day_count[plat].get(d, 0) + 1

    for r in c.execute("select 平台,发布时间 from publishes where 状态 in ('已定时','已发布') and 发布时间 is not null"):
        pt = parse_t(r[1])
        if pt:
            mark(r[0], pt)
    for r in c.execute("select publish_id,平台,发布时间 from publishes where 状态='待发布' order by 更新时间,publish_id"):
        pt = parse_t(r["发布时间"])
        if pt and earliest <= pt <= latest:
            print(f"SLOT {r['publish_id']} {pt.strftime('%Y-%m-%d %H:%M')} 已填(用户手填,原样尊重)")
            mark(r["平台"], pt)
            continue
        got = None
        for day in range(s["最多天数"] + 1):
            day_dt = t + timedelta(days=day)
            dkey = day_dt.strftime("%Y-%m-%d")
            if day_count.get(r["平台"], {}).get(dkey, 0) >= day_cap:
                continue  # 当天已满 → 顺延下一天
            for hm in points:
                h, m = map(int, hm.split(":"))
                cand = day_dt.replace(hour=h, minute=m, second=0, microsecond=0)
                k = cand.strftime("%Y-%m-%d %H:%M")
                if earliest <= cand <= latest and k not in taken.get(r["平台"], set()):
                    got = cand
                    break
            if got:
                break
        if got:
            mark(r["平台"], got)
            iso = got.strftime("%Y-%m-%dT%H:%M:00+08:00")
            c.execute("update publishes set 发布时间=?, 更新时间=? where publish_id=?",
                      (iso, now(), r["publish_id"]))
            log(c, "pub", r["publish_id"], "plan-slots 写库", r["发布时间"], iso, "AI", "排期写入发布时间")
            wrote += 1
            print(f"SLOT {r['publish_id']} {got.strftime('%Y-%m-%d %H:%M')} 排定(已写库)")
        else:
            print(f"FULL {r['publish_id']} {s['最多天数']} 天内没有空位,应标需人工")
    if wrote:
        c.commit()
        print(f"已写入 {wrote} 条发布时间")


def _db_main():
    p = argparse.ArgumentParser(description="视频剪辑 SOP 数据库操作入口")
    sp = p.add_subparsers(dest="cmd", required=True)
    sp.add_parser("migrate").set_defaults(f=cmd_migrate)
    sp.add_parser("init").set_defaults(f=cmd_init)
    sp.add_parser("summary").set_defaults(f=cmd_summary)
    x = sp.add_parser("next"); x.add_argument("--json", action="store_true"); x.set_defaults(f=cmd_next)
    x = sp.add_parser("show"); x.add_argument("kind", choices=FLOWS); x.add_argument("id"); x.set_defaults(f=cmd_show)
    x = sp.add_parser("list"); x.add_argument("kind", choices=FLOWS); x.add_argument("--status"); x.add_argument("--来源", dest="source_type"); x.set_defaults(f=cmd_list)
    x = sp.add_parser("set"); x.add_argument("kind", choices=FLOWS); x.add_argument("id"); x.add_argument("status")
    x.add_argument("--by", required=True); x.add_argument("--note"); x.set_defaults(f=cmd_set)
    x = sp.add_parser("delete"); x.add_argument("kind", choices=FLOWS); x.add_argument("id")
    x.add_argument("--by", required=True); x.add_argument("--note"); x.set_defaults(f=cmd_delete)
    x = sp.add_parser("update"); x.add_argument("kind", choices=FLOWS); x.add_argument("id"); x.add_argument("pairs", nargs="+")
    x.add_argument("--by", required=True); x.set_defaults(f=cmd_update)
    x = sp.add_parser("review"); x.add_argument("id"); x.add_argument("result", choices=["通过", "打回"])
    x.add_argument("--by", required=True); x.add_argument("--reason"); x.add_argument("--reviewer"); x.set_defaults(f=cmd_review)
    x = sp.add_parser("add-source")
    for k in ("来源", "日期", "标题"):
        x.add_argument("--" + k, required=True)
    for k in ("原片位置", "本地文件夹", "序号"):
        x.add_argument("--" + k)
    x.add_argument("--状态", default="已整理"); x.add_argument("--by", default="AI"); x.set_defaults(f=cmd_add_source)
    x = sp.add_parser("add-clips"); x.add_argument("file"); x.set_defaults(f=cmd_add_clips)
    x = sp.add_parser("add-pub"); x.add_argument("file"); x.set_defaults(f=cmd_add_pub)
    x = sp.add_parser("add-metrics"); x.add_argument("file"); x.set_defaults(f=cmd_add_metrics)
    sp.add_parser("plan-slots").set_defaults(f=cmd_plan_slots)
    x = sp.add_parser("overlap"); x.add_argument("id"); x.set_defaults(f=cmd_overlap)
    x = sp.add_parser("checked"); x.add_argument("id"); x.add_argument("text"); x.add_argument("--by", default="AI"); x.set_defaults(f=cmd_checked)
    sp.add_parser("decisions").set_defaults(f=cmd_decisions)
    x = sp.add_parser("pref-done"); x.add_argument("--by", default="AI"); x.set_defaults(f=cmd_pref_done)
    x = sp.add_parser("decide")
    for k in ("关卡", "对象"):
        x.add_argument("--" + k, required=True)
    for k in ("采纳", "否定", "标签", "备注", "附件"):
        x.add_argument("--" + k, default="")
    x.add_argument("--by", default="人工"); x.set_defaults(f=cmd_decide)
    a = p.parse_args()
    a.f(a)





# ============================================================================
# 公共辅助 · 内嵌模板 · 日志滚动
# ============================================================================
SOP_PY = pathlib.Path(__file__).resolve()
DB_PY = SOP_PY
MCP_BIN = pathlib.Path.home() / "Library/Application Support/ChatCut/chatcut-mcp"


def load_cfg() -> dict:
    env = os.environ.get("SOP_CFG")
    p = pathlib.Path(env) if env else (ROOT / "配置.json")
    return json.loads(p.read_text(encoding="utf-8"))


def run_state_dir(cfg: dict | None = None) -> pathlib.Path:
    c = cfg or load_cfg()
    val = c.get("运行状态目录")
    if val:
        p = pathlib.Path(os.path.expanduser(val))
        return p if p.is_absolute() else ROOT / p
    dbp = pathlib.Path(os.path.expanduser(c.get("数据库位置", "资源/运行记录/运行状态/sop.db")))
    return (dbp if dbp.is_absolute() else ROOT / dbp).parent


def cache_dir(cfg: dict | None = None) -> pathlib.Path:
    c = cfg or load_cfg()
    p = pathlib.Path(os.path.expanduser(c.get("可清理缓存目录", "资源/运行记录/可清理缓存")))
    return p if p.is_absolute() else ROOT / p


def rotate_logs(logdir: pathlib.Path, keep: int = 20):
    """自动滚动清理运行日志：保留 autorun.log 与最新 keep 条任务日志。"""
    if not logdir.is_dir():
        return
    files = [p for p in logdir.iterdir() if p.is_file() and p.name != "autorun.log"]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[keep:]:
        try:
            old.unlink()
        except OSError:
            pass
    ar = logdir / "autorun.log"
    if ar.is_file() and ar.stat().st_size > 2 * 1024 * 1024:
        try:
            tail = ar.read_text(errors="ignore")[-200_000:]
            ar.write_text(tail, encoding="utf-8")
        except OSError:
            pass


TEMPLATES = {
 "cover_prompt.md": "<!-- MODE:text -->\n\u8bf7\u4f7f\u7528\u4f60\u7684\u56fe\u50cf\u751f\u6210\u529f\u80fd\uff08GPT Image\uff09\u3002\n\n\u4e3a\u4e00\u6761\u6296\u97f3\u77e5\u8bc6\u7c7b\u77ed\u89c6\u9891\u751f\u6210\u5c01\u9762\u3002**\u753b\u9762\u91cc\u4e0d\u51fa\u73b0\u4efb\u4f55\u771f\u4eba\u3001\u4eba\u8138\u3001\u4eba\u7269\u7167\u7247\u6216\u5199\u5b9e\u4eba\u50cf**\uff0c\u9760\u5927\u5b57 + \u56fe\u5f62\u6293\u773c\u7403\u3002\u6309\u4e0b\u9762\u987a\u5e8f\u51fa\u56fe\uff1a\n{SIZES}\n\n\u3010\u7edf\u4e00\u98ce\u683c\u3011\n- \u56fe\u5f62\u98ce\u683c\uff1a{GRAPHIC_STYLE}\n- \u4e3b\u4f53\u56fe\u5f62\uff1a{PROP}\u3002\u56fe\u5f62\u8981\u548c\u6807\u9898\u610f\u601d\u76f4\u63a5\u76f8\u5173\uff0c\u4e00\u773c\u80fd\u770b\u61c2\uff1b\u653e\u5728\u6587\u5b57\u4e0b\u65b9\u6216\u4fa7\u8fb9\uff0c\u4e0d\u80fd\u538b\u4f4f\u6587\u5b57\u3002\n- \u80cc\u666f\uff1a\u6df1\u8272\uff08\u8fd1\u9ed1\u7684\u6df1\u7070\u6216\u6df1\u85cf\u9752\uff09\uff0c\u53ef\u4ee5\u6709\u67d4\u548c\u7684\u6696\u91d1\u8272\u5149\u6655\u6216\u7ec6\u5fae\u6e10\u53d8\uff0c\u5e72\u51c0\u3001\u9ad8\u7ea7\uff0c\u4e0d\u8981\u6742\u4e71\u7eb9\u7406\u3002\n- \u914d\u8272\uff1a\u9ed1/\u6df1\u7070\u5e95 + \u767d\u5b57 + \u91d1\u9ec4\u8272\uff08#F5C518 \u5de6\u53f3\uff09\u70b9\u7f00\uff0c\u56fe\u5f62\u7528\u91d1\u8272\u3001\u767d\u8272\u548c\u5c11\u91cf\u540c\u8272\u7cfb\u8fc7\u6e21\uff0c\u6574\u4f53\u4e0d\u8d85\u8fc7 3 \u4e2a\u4e3b\u8272\u3002\n\n\u3010\u4e3b\u6807\u9898\uff08\u8fd9\u662f\u5c01\u9762\u6700\u663e\u773c\u7684\u5143\u7d20\uff09\u3011\n- \u5b57\u4f53\uff1a\u8d85\u7c97\u9ed1\u4f53\uff08\u7c7b\u4f3c\u601d\u6e90\u9ed1\u4f53 Heavy / \u7ad9\u9177\u9ad8\u7aef\u9ed1 / \u65b9\u6b63\u5170\u4ead\u7279\u9ed1\uff09\uff0c\u7b14\u753b\u539a\u5b9e\u9971\u6ee1\u3002\u7edd\u5bf9\u4e0d\u8981\u7ec6\u4f53\u3001\u5b8b\u4f53\u3001\u5706\u4f53\u3001\u624b\u5199\u4f53\u3002\n- \u5b57\u53f7\uff1a\u975e\u5e38\u5927\u3002\u7ad6\u7248\u6bcf\u4e2a\u5b57\u9ad8\u7ea6 160\u2013200 \u50cf\u7d20\uff0c\u4e24\u884c\u6587\u5b57\u5408\u8ba1\u5360\u753b\u9762\u9ad8\u5ea6 30\u201335%\u3001\u5bbd\u5ea6 80% \u4ee5\u4e0a\uff1b\u6a2a\u7248\u6bcf\u4e2a\u5b57\u9ad8\u7ea6 140\u2013170 \u50cf\u7d20\u3002\n- \u989c\u8272\uff1a\u767d\u5b57\uff0c\u6307\u5b9a\u7684\u91cd\u70b9\u8bcd\u7528\u91d1\u9ec4\u8272\uff1b\u52a0\u6e05\u6670\u7684\u6df1\u8272\u63cf\u8fb9\u6216\u6295\u5f71\uff0c\u4fdd\u8bc1\u5728\u624b\u673a\u5c0f\u56fe\u91cc\u4e5f\u770b\u5f97\u6e05\u3002\n- \u4f4d\u7f6e\uff1a\u7ad6\u7248\u653e\u5728\u753b\u9762\u4e0a\u534a\u90e8\u5206\uff1b\u6a2a\u7248\u653e\u5728\u5de6\u4fa7\uff0c\u56fe\u5f62\u653e\u53f3\u4fa7\u3002\n- \u6587\u5b57\u5fc5\u987b\u4e0e\u4e0b\u9762\u7ed9\u5b9a\u7684\u5b8c\u5168\u4e00\u81f4\uff0c\u4e0d\u80fd\u6709\u9519\u5b57\u3001\u6f0f\u5b57\u3001\u591a\u5b57\uff0c\u4e0d\u8981\u6dfb\u52a0\u4efb\u4f55\u5176\u4ed6\u6587\u5b57\u3001\u82f1\u6587\u3001\u6570\u5b57\u3001logo\u3001\u6c34\u5370\u3001\u65e5\u671f\u3001\u671f\u53f7\u3002\n\n\u3010\u53c2\u8003\u56fe(\u5982\u679c\u9644\u4e86)\u3011\n- \u53ea\u501f\u8bbe\u8ba1\u611f\u89c9:\u6392\u7248\u548c\u5b57\u53f7\u5c42\u7ea7\u3001\u914d\u8272\u3001\u5149\u611f\u8d28\u611f\u3001\u51b2\u51fb\u529b\u3002\n- \u4e0d\u8981\u7167\u642c\u53c2\u8003\u56fe\u91cc\u7684\u9898\u6750\u3001\u6545\u4e8b\u3001\u4eba\u7269\u3001\u6587\u5b57\u548c\u5e73\u53f0\u754c\u9762(\u64ad\u653e\u6570\u3001\u65f6\u957f\u7b49);\u753b\u9762\u5185\u5bb9\u53ea\u6309\u4e0b\u9762\u7684\u6807\u9898\u6765\u3002\n\n\u3010\u672c\u6761\u5185\u5bb9\u3011\n- \u4e3b\u6807\u9898\u7b2c\u4e00\u884c\uff1a{LINE1}\n- \u4e3b\u6807\u9898\u7b2c\u4e8c\u884c\uff1a{LINE2}\uff08\u5176\u4e2d\u300c{KEY}\u300d\u7528\u91d1\u9ec4\u8272\uff0c\u5176\u4f59\u767d\u8272\uff09\n\n\u3010\u8f93\u51fa\u3011\n- \u6bcf\u5f20\u56fe\u5fc5\u987b\u662f\u7cbe\u786e\u50cf\u7d20\u5c3a\u5bf8\uff1b\u751f\u6210\u540e\u5982\u5c3a\u5bf8\u4e0d\u7b26\uff0c\u7528 python/PIL \u5c45\u4e2d\u88c1\u5207+\u7f29\u653e\u5230\u76ee\u6807\u5c3a\u5bf8\uff0c\u4e0d\u8981\u62c9\u4f38\u53d8\u5f62\u3002\n- \u751f\u6210\u540e\u81ea\u67e5\uff1a\u5b57\u591f\u4e0d\u591f\u7c97\u591f\u5927\u3001\u6709\u6ca1\u6709\u51fa\u73b0\u4eba\u7269\u3001\u6709\u6ca1\u6709\u591a\u4f59\u6587\u5b57\uff1b\u4e0d\u6ee1\u8db3\u5c31\u91cd\u65b0\u751f\u6210\u3002\n- \u6a2a\u7248\u5fc5\u987b\u548c\u7ad6\u7248\u662f\"\u540c\u4e00\u5957\u8bbe\u8ba1\"\uff1a\u540c\u4e00\u56fe\u5f62\u3001\u540c\u4e00\u914d\u8272\u4e0e\u5b57\u4f53\u98ce\u683c\uff0c\u53ea\u662f\u91cd\u65b0\u6392\u7248\u3002\n- \u4fdd\u5b58\u5230\u5f53\u524d\u76ee\u5f55\uff0c\u6587\u4ef6\u540d\u89c1\u4e0a\u3002\u5b8c\u6210\u540e\u53ea\u56de\u590d\u6587\u4ef6\u540d\u5217\u8868\u3002\n\n<!-- MODE:person -->\n\u8bf7\u4f7f\u7528\u4f60\u7684\u56fe\u50cf\u751f\u6210\u529f\u80fd\uff08GPT Image\uff09\u3002\u9644\u56fe\u8bf4\u660e\uff1a{REF_NOTE}\n\n\u4e3a\u4e00\u6761\u6296\u97f3\u77e5\u8bc6\u7c7b\u77ed\u89c6\u9891\u751f\u6210\u5c01\u9762\uff0c\u540c\u4e00\u573a\u666f\u3001\u540c\u4e00\u6784\u56fe\u601d\u8def\uff0c\u6309\u4e0b\u9762\u987a\u5e8f\u51fa\u56fe\uff1a\n{SIZES}\n\n\u3010\u7edf\u4e00\u98ce\u683c\uff08\u5df2\u5b9a\u7a3f\uff1aB1-3 \u98ce\u683c\uff09\u3011\n- \u4eba\u7269\uff1a\u5c31\u662f\u53c2\u8003\u56fe\u91cc\u7684\u7537\u8001\u5e08\u3002\u4e25\u683c\u4fdd\u6301\u672c\u4eba\u4e94\u5b98\u3001\u8138\u578b\u3001\u53d1\u578b\u3001\u80a4\u8272\uff0c\u4e0d\u8981\u7f8e\u5316\u3001\u4e0d\u8981\u6362\u8138\u3001\u4e0d\u8981\u53d8\u5e74\u8f7b\uff1b\u767d\u8272 T \u6064\u3002\n- \u6784\u56fe\uff1a\u8001\u5e08\u8fd1\u666f\uff0c\u628a\u300c\u89c6\u89c9\u94a9\u5b50\u9053\u5177\u300d\u4f38\u5411\u955c\u5934\u3001\u5360\u636e\u753b\u9762\u663e\u8457\u4f4d\u7f6e\uff0c\u53e6\u4e00\u53ea\u624b\u505a\u8f7b\u677e\u81ea\u7136\u7684\u8bb2\u89e3\u624b\u52bf\uff08\u638c\u5fc3\u5411\u4e0a\u6216\u7ad6\u4e00\u6839\u624b\u6307\uff09\uff0c\u4e0d\u8981\u5f20\u5f00\u4e94\u6307\u7684\u722a\u5f62\u624b\u3002\n- \u8868\u60c5\uff08\u91cd\u8981\uff09\uff1a\u4eb2\u548c\u3001\u81ea\u4fe1\u3001\u653e\u677e\uff0c\u5634\u89d2\u4e0a\u626c\u7684\u81ea\u7136\u5fae\u7b11\uff0c\u53ef\u4ee5\u5fae\u5fae\u9732\u9f7f\uff0c\u773c\u795e\u53cb\u597d\u5730\u770b\u955c\u5934\uff0c\u50cf\u5728\u8ddf\u670b\u53cb\u5206\u4eab\u4e00\u4e2a\u597d\u65b9\u6cd5\u3002\n  \u7edd\u5bf9\u4e0d\u8981\uff1a\u76b1\u7709\u3001\u77aa\u773c\u3001\u9f87\u7259\u3001\u5f20\u5927\u5634\u558a\u8bdd\u3001\u6124\u6012\u3001\u8d28\u95ee\u3001\u72f0\u72de\u3001\u4e0d\u8010\u70e6\u7684\u8868\u60c5\u3002\n- \u80cc\u666f\uff1a\u6df1\u8272\u9ad8\u7ea7\u529e\u516c\u5ba4/\u4f1a\u8bae\u5ba4\uff0c\u6696\u91d1\u8272\u6c1b\u56f4\u706f\u3001\u6d45\u666f\u6df1\u865a\u5316\u3002\u4e0d\u8981\u51fa\u73b0\u53c2\u8003\u56fe\u91cc\u7684\u7535\u89c6\u3001\u6295\u5c4f\u3001\u5b66\u5458\u540e\u8111\u52fa\u3002\n- \u4e3b\u6807\u9898\uff08\u91cd\u8981\uff0c\u8fd9\u662f\u5c01\u9762\u6700\u663e\u773c\u7684\u5143\u7d20\uff09\uff1a\n  - \u5b57\u4f53\uff1a\u8d85\u7c97\u9ed1\u4f53\uff08\u7c7b\u4f3c\u601d\u6e90\u9ed1\u4f53 Heavy / \u7ad9\u9177\u9ad8\u7aef\u9ed1 / \u65b9\u6b63\u5170\u4ead\u7279\u9ed1\u90a3\u79cd\u7b14\u753b\u5f88\u539a\u7684\u5b57\uff09\uff0c\u7b14\u753b\u7c97\u58ee\u9971\u6ee1\uff0c\u7edd\u5bf9\u4e0d\u8981\u7ec6\u4f53\u3001\u5b8b\u4f53\u3001\u5706\u4f53\u6216\u624b\u5199\u4f53\u3002\n  - \u5b57\u53f7\uff1a\u975e\u5e38\u5927\u3002\u7ad6\u7248\u6bcf\u4e2a\u5b57\u9ad8\u7ea6 150\u2013180 \u50cf\u7d20\uff0c\u4e24\u884c\u6587\u5b57\u5408\u8ba1\u5360\u753b\u9762\u9ad8\u5ea6\u7684 30% \u5de6\u53f3\u3001\u5bbd\u5ea6\u7684 80% \u4ee5\u4e0a\uff1b\u6a2a\u7248\u6bcf\u4e2a\u5b57\u9ad8\u7ea6 130\u2013150 \u50cf\u7d20\uff0c\u5360\u753b\u9762\u5bbd\u5ea6\u7ea6 45%\u3002\n  - \u63cf\u8fb9\u548c\u9634\u5f71\uff1a\u767d\u5b57\u52a0 10\u201314 \u50cf\u7d20\u7684\u7c97\u9ed1\u63cf\u8fb9\uff0c\u518d\u52a0\u4e00\u5c42\u67d4\u548c\u7684\u9ed1\u8272\u6295\u5f71\uff0c\u4fdd\u8bc1\u5728\u4efb\u4f55\u80cc\u666f\u4e0a\u90fd\u6e05\u695a\u3002\n  - \u4f4d\u7f6e\uff1a\u7ad6\u7248\u653e\u5728\u753b\u9762\u4e0a\u65b9\uff0c\u538b\u5728\u4eba\u7269\u5934\u9876\u4e0a\u65b9\u7684\u7a7a\u767d\u5904\uff0c\u4e0d\u906e\u6321\u8138\uff1b\u6a2a\u7248\u653e\u5728\u4eba\u7269\u53e6\u4e00\u4fa7\u7684\u7559\u767d\u533a\uff0c\u7ad6\u5411\u5c45\u4e2d\u3002\n  - \u6307\u5b9a\u7684\u91cd\u70b9\u8bcd\u7528\u91d1\u9ec4\u8272\uff08#F5C518 \u5de6\u53f3\uff09\uff0c\u540c\u6837\u7c97\u3001\u540c\u6837\u6709\u9ed1\u63cf\u8fb9\u3002\n  - \u6587\u5b57\u5fc5\u987b\u4e0e\u4e0b\u9762\u7ed9\u5b9a\u7684\u5b8c\u5168\u4e00\u81f4\uff0c\u4e0d\u80fd\u6709\u9519\u5b57\u3001\u6f0f\u5b57\u3001\u591a\u5b57\uff0c\u4e0d\u8981\u52a0\u4efb\u4f55\u6807\u70b9\u4ee5\u5916\u7684\u7b26\u53f7\u3002\n- \u4e0d\u8981\u51fa\u73b0\uff1a\u4efb\u4f55\u5176\u4ed6\u4eba\u8138\u3001logo\u3001\u6c34\u5370\u3001\u65e5\u671f\u3001\u671f\u53f7\u3001\u82f1\u6587\u3001\u989d\u5916\u6587\u5b57\u3002\n\n\u3010\u672c\u6761\u5185\u5bb9\u3011\n- \u4e3b\u6807\u9898\u7b2c\u4e00\u884c\uff1a{LINE1}\n- \u4e3b\u6807\u9898\u7b2c\u4e8c\u884c\uff1a{LINE2}\uff08\u5176\u4e2d\u300c{KEY}\u300d\u7528\u91d1\u9ec4\u8272\uff0c\u5176\u4f59\u767d\u8272\uff09\n- \u89c6\u89c9\u94a9\u5b50\u9053\u5177\uff1a{PROP}\n\n\u3010\u8f93\u51fa\u3011\n- \u6bcf\u5f20\u56fe\u5fc5\u987b\u662f\u7cbe\u786e\u50cf\u7d20\u5c3a\u5bf8\uff1b\u751f\u6210\u540e\u5982\u5c3a\u5bf8\u4e0d\u7b26\uff0c\u7528 python/PIL \u5c45\u4e2d\u88c1\u5207+\u7f29\u653e\u5230\u76ee\u6807\u5c3a\u5bf8\uff0c\u4e0d\u8981\u62c9\u4f38\u53d8\u5f62\u3002\n- \u751f\u6210\u540e\u81ea\u67e5\uff1a\u5b57\u662f\u4e0d\u662f\u591f\u7c97\u591f\u5927\u3001\u8868\u60c5\u662f\u4e0d\u662f\u4eb2\u548c\u5fae\u7b11\uff1b\u4e0d\u6ee1\u8db3\u5c31\u91cd\u65b0\u751f\u6210\uff0c\u4e0d\u8981\u4ea4\u4ed8\u7ec6\u5b57\u6216\u51f6\u8868\u60c5\u7684\u56fe\u3002\n- \u6a2a\u7248\u5fc5\u987b\u548c\u7ad6\u7248\u662f\u201c\u540c\u4e00\u5957\u8bbe\u8ba1\u201d\uff1a\u540c\u4e00\u4eba\u7269\u9020\u578b\u3001\u540c\u4e00\u9053\u5177\u3001\u540c\u4e00\u914d\u8272\u4e0e\u5b57\u4f53\u98ce\u683c\uff0c\u53ea\u662f\u91cd\u65b0\u6392\u7248\u3002\n- \u4fdd\u5b58\u5230\u5f53\u524d\u76ee\u5f55\uff0c\u6587\u4ef6\u540d\u89c1\u4e0a\u3002\u5b8c\u6210\u540e\u53ea\u56de\u590d\u6587\u4ef6\u540d\u5217\u8868\u3002\n",
 "packaging.jsx": "import { useCurrentFrame, useVideoConfig, interpolate, Easing } from \"remotion\";\n\n// Persistent 9:16 packaging: dark top/bottom panels,\n// (no issue number / date \u2014 avoids breaking account rhythm) big white title with \u3010gold\u3011 key part, spaced English subtitle line.\n// The video window (between winTop and winBottom) stays transparent.\nconst FONT = '\"Noto Sans SC\", sans-serif';\nconst GOLD = \"#E9B949\";\nfunction rich(text, goldColor) {\n  const parts = String(text || \"\").split(/(\u3010[^\u3011]*\u3011)/g).filter(Boolean);\n  return parts.map((p, i) =>\n    p.startsWith(\"\u3010\") ? <span key={i} style={{ color: goldColor }}>{p.slice(1, -1)}</span> : <span key={i}>{p}</span>\n  );\n}\nexport default function Packaging({ item }) {\n  const p = (item && item.props) || {};\n  const title = p.title ?? \"\u8054\u60f3\u90a3\u4e48\u8d35\\n\u4e3a\u4ec0\u4e48\u3010\u8fd8\u6709\u4eba\u4e70\u3011\";\n  const english = p.english ?? \"WHY PEOPLE STILL BUY LENOVO\";\n  const winTop = Number(p.winTop ?? 600);\n  const winBottom = Number(p.winBottom ?? 1268);\n  const gold = p.accentColor ?? GOLD;\n  const frame = useCurrentFrame();\n  const { fps } = useVideoConfig();\n  const t = frame / fps;\n  const ease = Easing.out(Easing.cubic);\n  const k = (a, b) => interpolate(t, [a, b], [0, 1], { extrapolateLeft: \"clamp\", extrapolateRight: \"clamp\", easing: ease });\n  const titleIn = k(0.1, 0.55), enIn = k(0.3, 0.75), lineIn = k(0.2, 0.9);\n  const lines = String(title).split(\"\\n\");\n  return (\n    <div style={{ position: \"absolute\", inset: 0, background: \"transparent\" }}>\n      {/* top panel */}\n      <div style={{ position: \"absolute\", left: 0, top: 0, width: 1080, height: winTop,\n        background: \"linear-gradient(180deg, #08080B 0%, #0E0E13 70%, #15151B 100%)\" }} />\n      {/* bottom panel */}\n      <div style={{ position: \"absolute\", left: 0, top: winBottom, width: 1080, height: 1920 - winBottom,\n        background: \"linear-gradient(180deg, #15151B 0%, #0E0E13 35%, #08080B 100%)\" }} />\n      {/* gold hairlines framing the video */}\n      <div style={{ position: \"absolute\", left: 540 - 500 * lineIn, top: winTop - 3, width: 1000 * lineIn, height: 3,\n        background: `linear-gradient(90deg, rgba(233,185,73,0) 0%, ${gold} 50%, rgba(233,185,73,0) 100%)` }} />\n      <div style={{ position: \"absolute\", left: 540 - 500 * lineIn, top: winBottom, width: 1000 * lineIn, height: 3,\n        background: `linear-gradient(90deg, rgba(233,185,73,0) 0%, ${gold} 50%, rgba(233,185,73,0) 100%)` }} />\n      {/* title */}\n      <div style={{ position: \"absolute\", left: 50, top: 60, width: 980, height: winTop - 60 - 30,\n        display: \"flex\", flexDirection: \"column\", alignItems: \"center\", justifyContent: \"center\", gap: 22 }}>\n        <div style={{ opacity: titleIn, transform: `translateY(${(1 - titleIn) * 24}px)`, display: \"flex\", flexDirection: \"column\", alignItems: \"center\" }}>\n          {lines.map((ln, i) => (\n            <div key={i} style={{ fontFamily: FONT, fontWeight: 900, fontSize: 96, lineHeight: 1.18, color: \"#FFFFFF\",\n              textAlign: \"center\", letterSpacing: \"0.02em\", whiteSpace: \"nowrap\",\n              textShadow: \"0 6px 24px rgba(0,0,0,0.6)\" }}>{rich(ln, gold)}</div>\n          ))}\n        </div>\n        <div style={{ opacity: enIn * 0.85, fontFamily: '\"Montserrat\", \"Noto Sans SC\", sans-serif', fontWeight: 600, fontSize: 26,\n          letterSpacing: \"0.32em\", color: \"rgba(255,255,255,0.7)\", textTransform: \"uppercase\", textAlign: \"center\", whiteSpace: \"nowrap\" }}>{english}</div>\n      </div>\n    </div>\n  );\n}\n",
 "packaging.props.json": "{\n \"properties\": [\n  {\n   \"key\": \"title\",\n   \"label\": \"\u6807\u9898(\u3010\u3011\u5185\u4e3a\u91d1\u8272, \u6362\u884c\u7528\\\\n)\",\n   \"defaultValue\": \"\u8054\u60f3\u90a3\u4e48\u8d35\\n\u4e3a\u4ec0\u4e48\u3010\u8fd8\u6709\u4eba\u4e70\u3011\",\n   \"type\": \"text\"\n  },\n  {\n   \"key\": \"english\",\n   \"label\": \"\u82f1\u6587\u526f\u6807\u9898\",\n   \"defaultValue\": \"WHY PEOPLE STILL BUY LENOVO\",\n   \"type\": \"text\"\n  },\n  {\n   \"key\": \"winTop\",\n   \"label\": \"\u89c6\u9891\u7a97\u9876\",\n   \"type\": \"number\",\n   \"defaultValue\": 600\n  },\n  {\n   \"key\": \"winBottom\",\n   \"label\": \"\u89c6\u9891\u7a97\u5e95\",\n   \"type\": \"number\",\n   \"defaultValue\": 1268\n  },\n  {\n   \"key\": \"accentColor\",\n   \"label\": \"\u91d1\u8272\",\n   \"defaultValue\": \"#E9B949\",\n   \"type\": \"color\"\n  }\n ],\n \"width\": 1080,\n \"height\": 1920,\n \"duration\": 120000000\n}",
 "quote.jsx": "import { useCurrentFrame, useVideoConfig, interpolate, Easing } from \"remotion\";\n\n// Mid-screen key-quote card: small white lead-in line + big two-line bold text,\n// \u3010key words\u3011 rendered in gold/amber. Sits in the band under the video window.\nconst FONT = '\"Noto Sans SC\", sans-serif';\nfunction rich(text, gold) {\n  const parts = String(text || \"\").split(/(\u3010[^\u3011]*\u3011)/g).filter(Boolean);\n  return parts.map((p, i) =>\n    p.startsWith(\"\u3010\") ? <span key={i} style={{ color: gold }}>{p.slice(1, -1)}</span> : <span key={i}>{p}</span>\n  );\n}\nexport default function Quote({ item }) {\n  const p = (item && item.props) || {};\n  const lead = p.lead ?? \"\u5212\u91cd\u70b9\";\n  const main = p.main ?? \"\u6700\u5927\u7684\u533a\u522b\u4e0d\u662f\u6027\u80fd\\n\u800c\u662f\u3010\u7a33\u5b9a\u6027\u3011\";\n  const top = Number(p.top ?? 1300);\n  const gold = p.accentColor ?? \"#F2B33D\";\n  const frame = useCurrentFrame();\n  const { fps, durationInFrames } = useVideoConfig();\n  const t = frame / fps, dur = durationInFrames / fps;\n  const ease = Easing.out(Easing.back(1.4));\n  const inP = interpolate(t, [0, 0.35], [0, 1], { extrapolateLeft: \"clamp\", extrapolateRight: \"clamp\", easing: ease });\n  const fadeIn = interpolate(t, [0, 0.2], [0, 1], { extrapolateLeft: \"clamp\", extrapolateRight: \"clamp\" });\n  const out = interpolate(t, [dur - 0.25, dur], [1, 0], { extrapolateLeft: \"clamp\", extrapolateRight: \"clamp\" });\n  const leadIn = interpolate(t, [0.05, 0.4], [0, 1], { extrapolateLeft: \"clamp\", extrapolateRight: \"clamp\" });\n  const lines = String(main).split(\"\\n\");\n  const size = lines.some(l => Array.from(l.replace(/[\u3010\u3011]/g, \"\")).length > 9) ? 76 : 88;\n  return (\n    <div style={{ position: \"absolute\", inset: 0, background: \"transparent\", opacity: out }}>\n      <div style={{ position: \"absolute\", left: 60, top, width: 960, display: \"flex\", flexDirection: \"column\", alignItems: \"center\", gap: 14 }}>\n        <div style={{ display: \"flex\", alignItems: \"center\", gap: 16, opacity: leadIn }}>\n          <div style={{ width: 46, height: 3, background: gold, opacity: 0.85 }} />\n          <div style={{ fontFamily: FONT, fontWeight: 600, fontSize: 34, color: \"rgba(255,255,255,0.9)\", letterSpacing: \"0.12em\" }}>{lead}</div>\n          <div style={{ width: 46, height: 3, background: gold, opacity: 0.85 }} />\n        </div>\n        <div style={{ opacity: fadeIn, transform: `scale(${0.86 + 0.14 * inP})`, display: \"flex\", flexDirection: \"column\", alignItems: \"center\" }}>\n          {lines.map((ln, i) => (\n            <div key={i} style={{ fontFamily: FONT, fontWeight: 900, fontSize: size, lineHeight: 1.2, color: \"#FFFFFF\", textAlign: \"center\",\n              whiteSpace: \"nowrap\", letterSpacing: \"0.02em\", textShadow: \"0 4px 18px rgba(0,0,0,0.65)\" }}>{rich(ln, gold)}</div>\n          ))}\n        </div>\n      </div>\n    </div>\n  );\n}\n",
 "quote.props.json": "{\n \"properties\": [\n  {\n   \"key\": \"lead\",\n   \"label\": \"\u5f15\u5bfc\u5c0f\u5b57\",\n   \"defaultValue\": \"\u5212\u91cd\u70b9\",\n   \"type\": \"text\"\n  },\n  {\n   \"key\": \"main\",\n   \"label\": \"\u91d1\u53e5(\u3010\u3011\u91d1\u8272)\",\n   \"defaultValue\": \"\u6700\u5927\u7684\u533a\u522b\u4e0d\u662f\u6027\u80fd\\n\u800c\u662f\u3010\u7a33\u5b9a\u6027\u3011\",\n   \"type\": \"text\"\n  },\n  {\n   \"key\": \"top\",\n   \"label\": \"\u9876\u90e8\u4f4d\u7f6e\",\n   \"type\": \"number\",\n   \"defaultValue\": 1300\n  },\n  {\n   \"key\": \"accentColor\",\n   \"label\": \"\u91d1\u8272\",\n   \"defaultValue\": \"#F2B33D\",\n   \"type\": \"color\"\n  }\n ],\n \"width\": 1080,\n \"height\": 1920,\n \"duration\": 4000000\n}",
 "sub_caption.jsx": "// Bottom subtitle: one line, white, soft shadow; manually emphasized keywords in gold.\nconst OUT = \"0 0 2px rgba(0,0,0,0.9), 0 3px 10px rgba(0,0,0,0.75)\";\nexport default function SubCaption({ item }) {\n  let cap = null;\n  try { cap = typeof useSpecialEffects === \"function\" ? useSpecialEffects().caption_v1 : null; } catch (e) { cap = null; }\n  let words = [], text = \"\";\n  if (cap && cap.content) { words = (cap.content.words || []).filter(w => w.visible !== false); text = cap.content.text || \"\"; }\n  else if (item && item.props && item.props.caption) { const c = item.props.caption; words = (c.words || []).filter(w => w.visible !== false); text = c.visibleText || c.text || \"\"; }\n  if (!words.length && text) words = [{ text }];\n  // strip trailing sentence punctuation for a cleaner subtitle look\n  const clean = words.map((w, i) => ({ ...w, text: i === words.length - 1 ? String(w.text || \"\").replace(/[\uff0c\u3002,.\u3001\uff1b;\uff1a:]+$/, \"\") : String(w.text || \"\").replace(/[\uff0c\u3002]/g, \" \") }));\n  return (\n    <div style={{ position: \"absolute\", inset: 0, display: \"flex\", alignItems: \"center\", justifyContent: \"center\" }}>\n      <div style={{ fontFamily: '\"Noto Sans SC\", sans-serif', fontSize: 56, fontWeight: 700, lineHeight: 1.2, whiteSpace: \"pre\", color: \"#FFFFFF\", textShadow: OUT, textAlign: \"center\", letterSpacing: \"0.02em\" }}>\n        {clean.map((w, i) => {\n          const emph = w.emphasis === true && w.emphasisSource === \"manual\";\n          return <span key={i} style={emph ? { color: \"#F2B33D\", fontWeight: 900 } : null}>{w.text}</span>;\n        })}\n      </div>\n    </div>\n  );\n}\n",
 "caption_settings.json": "{\n \"enabled\": true,\n \"activeToken\": {\n  \"color\": \"#ffffff\",\n  \"background\": null\n },\n \"stackedActiveStyle\": {\n  \"color\": \"#ffffff\",\n  \"background\": null\n },\n \"template\": {\n  \"path\": \"workspace/captions/sub_caption.jsx\",\n  \"runtime\": \"remotion\"\n },\n \"align\": \"center\",\n \"color\": \"#ffffff\",\n \"decorationSlot\": null,\n \"direction\": \"ltr\",\n \"displayMode\": \"single\",\n \"fontFallbacks\": [\n  \"Noto Sans SC\"\n ],\n \"fontFamily\": \"Inter\",\n \"fontSize\": 0.052,\n \"fontStyle\": {\n  \"variant\": \"normal\",\n  \"weight\": \"400\"\n },\n \"highlightColors\": null,\n \"highlightUnit\": \"off\",\n \"letterSpacing\": 0,\n \"lineHeight\": 1.3,\n \"maxCharactersPerLine\": 15,\n \"maxLines\": 1,\n \"normalBackground\": null,\n \"opacity\": 1,\n \"rotation\": 0,\n \"punctuationMode\": \"default\",\n \"strokeColor\": \"#000000\",\n \"strokeWidth\": 0,\n \"textShadow\": \"none\",\n \"textTransform\": \"none\",\n \"wordGlow\": null,\n \"wordsPerPage\": null,\n \"assetId\": \"a244ae12-fa70-4618-9953-3e889c54eaf6\",\n \"composite\": {\n  \"enabled\": true,\n  \"opacity\": 1,\n  \"blendingMode\": \"normal\",\n  \"borderRadius\": 0\n },\n \"captionModelPath\": \"captions/a244ae12-fa70-4618-9953-3e889c54eaf6.json\",\n \"height\": 73,\n \"id\": \"a244ae12-fa70-4618-9953-3e889c54eaf6\",\n \"left\": 81,\n \"preset\": \"plain\",\n \"top\": 1425,\n \"type\": \"captions\",\n \"width\": 918\n}"
}


def _export_templates_main(argv):
    if not argv:
        sys.exit("用法: python3 框架/sop.py export-templates <目标文件夹> [模板名...]")
    out = pathlib.Path(argv[0])
    out.mkdir(parents=True, exist_ok=True)
    names = argv[1:] or [n for n in TEMPLATES if n != "cover_prompt.md"]
    for n in names:
        if n not in TEMPLATES:
            sys.exit(f"未知模板: {n}，可选: {', '.join(TEMPLATES)}")
        (out / n).write_text(TEMPLATES[n], encoding="utf-8")
        print(out / n)


def _transcribe_main(argv):
    """本机 GPU 转写(mlx_whisper，免费不上传)。用法: sop.py transcribe <输入目录> <输出目录>"""
    if len(argv) < 2:
        sys.exit("用法: python3 框架/sop.py transcribe <输入文件夹> <输出文件夹>")
    src, out = pathlib.Path(argv[0]), pathlib.Path(argv[1])
    if not src.is_dir():
        sys.exit(f"输入文件夹不存在: {src}")
    (out / "audio").mkdir(parents=True, exist_ok=True)
    (out / "transcript").mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join([str(pathlib.Path.home() / ".local/bin"), "/opt/homebrew/bin", env.get("PATH", "")])
    c = load_cfg()
    model = c.get("转写模型") or "mlx-community/whisper-large-v3-turbo"
    local = os.path.expanduser(c.get("转写模型本地路径") or "")
    mirror = (c.get("转写模型镜像") or "").rstrip("/")
    if local and os.path.exists(local):
        model = local
        env["HF_HUB_OFFLINE"] = "1"
        for k in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            env.pop(k, None)
        print(f"[{time.strftime('%T')}] 使用本地转写模型: {model}")
    elif mirror:
        env["HF_ENDPOINT"] = mirror
        print(f"[{time.strftime('%T')}] 转写模型镜像: {mirror}")
    env["HF_HUB_DISABLE_XET"] = "1"
    hf_cache = pathlib.Path(env.get("HF_HUB_CACHE") or (pathlib.Path(env.get("HF_HOME") or (pathlib.Path.home() / ".cache/huggingface")) / "hub"))
    slug = "models--" + model.replace("/", "--")
    snap = hf_cache / slug / "snapshots"
    if not model.startswith("/") and snap.is_dir():
        has_big = any(p.is_file() and p.suffix in (".safetensors", ".npz") and p.stat().st_size > 10 * 1024 * 1024 for p in snap.rglob("*"))
        if has_big:
            env["HF_HUB_OFFLINE"] = "1"
            for k in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
                env.pop(k, None)
    for f in sorted(src.iterdir()):
        if not f.is_file() or f.suffix.lower() not in (".mp4", ".mov", ".m4v"):
            continue
        name = f.stem
        aud = out / "audio" / f"{name}.m4a"
        if not aud.exists():
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(f), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "aac", "-b:a", "32k", str(aud)], check=True, env=env)
        tj = out / "transcript" / f"{name}.json"
        if not tj.exists():
            print(f"[{time.strftime('%T')}] 转写 {name}")
            p = subprocess.run([
                "mlx_whisper", str(aud), "--model", model, "--language", "zh",
                "--initial-prompt", "以下是普通话的讲解，使用简体中文和标点。",
                "--condition-on-previous-text", "False",
                "--output-format", "all", "--output-dir", str(out / "transcript"),
                "--output-name", name, "--verbose", "False",
            ], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env)
            comb = (p.stdout or "") + (p.stderr or "")
            if comb:
                print(comb)
            if p.returncode != 0 or not tj.exists() or tj.stat().st_size == 0:
                low = comb.lower()
                if any(w in low for w in ("localentrynotfound", "connecterror", "huggingface", "hf_hub", "ssl", "certificate", "eof occurred", "download", "connection")):
                    print(f"[{time.strftime('%T')}] 转写失败(模型下载失败):{name}")
                else:
                    print(f"[{time.strftime('%T')}] 转写失败(识别失败):{name}")
                sys.exit(1)
    print(f"[{time.strftime('%T')}] DONE")


def _run_ai_main(argv):
    """统一无人值守 AI 执行入口。用法: sop.py run-ai [--ai cursor|claude|codex|pi] "<指令>" """
    ai_override = ""
    if len(argv) >= 2 and argv[0] == "--ai":
        ai_override = argv[1]
        argv = argv[2:]
    if not argv:
        sys.exit("用法: python3 框架/sop.py run-ai [--ai cursor|claude|codex|pi] \"<指令>\"")
    prompt = argv[0]
    os.chdir(ROOT)
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join([str(pathlib.Path.home() / ".local/bin"), "/opt/homebrew/bin", env.get("PATH", "")])
    c = load_cfg()
    proxy = c.get("代理") or ""
    if proxy:
        env["HTTPS_PROXY"] = env["HTTP_PROXY"] = env["ALL_PROXY"] = proxy
    driver = (ai_override or c.get("驱动AI") or "Cursor CLI").lower()
    extra_dirs = []
    if c.get("剪辑工具") == "ChatCut":
        extra_dirs.append(os.path.expanduser("~/Library/Application Support/ChatCut/projects"))
    try:
        ro = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        for (p,) in ro.execute("select distinct 原片位置 from sources where 原片位置 like '/%'"):
            extra_dirs.append(str(pathlib.Path(p).parent))
        ro.close()
    except Exception:
        pass
    dir_args = []
    for d in dict.fromkeys(extra_dirs):
        if os.path.isdir(d):
            dir_args += ["--add-dir", d]
    if "claude" in driver:
        s = json.loads((ROOT / ".claude/settings.json").read_text(encoding="utf-8")) if (ROOT / ".claude/settings.json").exists() else {"permissions": {"allow": [], "deny": []}}
        model = c.get("Claude模型") or "sonnet"
        cmd = ["claude", "-p", prompt, "--model", model, *dir_args, "--allowedTools", ",".join(s["permissions"]["allow"]), "--disallowedTools", ",".join(s["permissions"]["deny"]), "--output-format", "stream-json", "--verbose"]
    elif "codex" in driver:
        model = c.get("Codex模型") or ""
        m_args = ["-c", f'model="{model}"'] if model else []
        cmd = ["codex", "exec", prompt, "-C", str(ROOT), "--skip-git-repo-check", "--sandbox", "workspace-write", "-c", "sandbox_workspace_write.network_access=true", *m_args, *dir_args, "--json"]
    elif "pi" in driver:
        cmd = ["pi", "--print", "--mode", "json", prompt]
    else:
        cli = shutil.which("cursor-agent", path=env["PATH"]) or shutil.which("agent", path=env["PATH"])
        if not cli:
            sys.exit("找不到 cursor-agent / agent 命令")
        model = c.get("Cursor模型") or "composer-2.5"
        cmd = [cli, "-p", prompt, "--model", model, "--output-format", "stream-json", "--force", "--trust", "--approve-mcps", "--workspace", str(ROOT), *dir_args]
    os.execvpe(cmd[0], cmd, env)


def _autorun_main(argv):
    """管理本机 launchd 定时监测与常驻工作台。用法: sop.py autorun install|install-workbench|uninstall|status"""
    act = argv[0] if argv else ""
    if act not in ("install", "install-workbench", "uninstall", "status"):
        sys.exit("用法: python3 框架/sop.py autorun {install|install-workbench|uninstall|status}")
    c = load_cfg()
    h = hashlib.sha256(str(ROOT).encode()).hexdigest()[:10]
    lbl_w, lbl_b = f"com.videoclipsop.{h}.watch", f"com.videoclipsop.{h}.workbench"
    adir = pathlib.Path.home() / "Library/LaunchAgents"
    pl_w, pl_b = adir / f"{lbl_w}.plist", adir / f"{lbl_b}.plist"
    logdir = run_state_dir(c) / "运行日志"
    logf = logdir / "autorun.log"
    dom = f"gui/{os.getuid()}"
    py3 = shutil.which("python3") or sys.executable
    path_val = f"{pathlib.Path.home()}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

    def loaded(lbl):
        return subprocess.run(["launchctl", "print", f"{dom}/{lbl}"], capture_output=True).returncode == 0

    def load_pl(lbl, pl):
        if loaded(lbl):
            subprocess.run(["launchctl", "bootout", f"{dom}/{lbl}"], capture_output=True)
        subprocess.run(["launchctl", "bootstrap", dom, str(pl)], check=True)

    def unload_pl(lbl, pl):
        if loaded(lbl):
            subprocess.run(["launchctl", "bootout", f"{dom}/{lbl}"], capture_output=True)
        if pl.exists():
            subprocess.run(["launchctl", "unload", str(pl)], capture_output=True)
            pl.unlink(missing_ok=True)

    if act == "install":
        logdir.mkdir(parents=True, exist_ok=True); adir.mkdir(parents=True, exist_ok=True)
        sec = max(30, int(c.get("监测间隔秒") or 300))
        pl_w.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{lbl_w}</string>
  <key>ProgramArguments</key><array><string>{py3}</string><string>{SOP_PY}</string><string>watch</string><string>--once</string></array>
  <key>WorkingDirectory</key><string>{ROOT}</string>
  <key>StartInterval</key><integer>{sec}</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>{logf}</string>
  <key>StandardErrorPath</key><string>{logf}</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>{path_val}</string></dict>
</dict></plist>
""", encoding="utf-8")
        load_pl(lbl_w, pl_w)
        print(f"✅ 已安装监测任务 {lbl_w}(每隔 {sec} 秒)")
    elif act == "install-workbench":
        logdir.mkdir(parents=True, exist_ok=True); adir.mkdir(parents=True, exist_ok=True)
        port = int(c.get("工作台端口") or 8765)
        bind = "0.0.0.0" if c.get("工作台局域网") else "127.0.0.1"
        pl_b.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{lbl_b}</string>
  <key>ProgramArguments</key><array><string>{py3}</string><string>{ROOT / '框架/server.py'}</string><string>--no-open</string><string>--port</string><string>{port}</string><string>--bind</string><string>{bind}</string></array>
  <key>WorkingDirectory</key><string>{ROOT}</string>
  <key>KeepAlive</key><true/>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>{logf}</string>
  <key>StandardErrorPath</key><string>{logf}</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>{path_val}</string></dict>
</dict></plist>
""", encoding="utf-8")
        load_pl(lbl_b, pl_b)
        print(f"✅ 已安装工作台任务 {lbl_b}(KeepAlive, {bind}:{port})")
    elif act == "uninstall":
        unload_pl(lbl_w, pl_w); unload_pl(lbl_b, pl_b)
        print("✅ 已卸载监测与工作台任务")
    else:
        print(f"项目: {ROOT}\n监测: {'已装' if pl_w.exists() else '未装'} / {'在跑' if loaded(lbl_w) else '未跑'} ({lbl_w})\n工作台: {'已装' if pl_b.exists() else '未装'} / {'在跑' if loaded(lbl_b) else '未跑'} ({lbl_b})")


def _check_main(argv):
    """环境检查与 ChatCut MCP 接入。用法: sop.py check [--fix|--json|--connect-chatcut cursor|pi]"""
    home = pathlib.Path.home()
    env_path = os.pathsep.join([str(home / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", os.environ.get("PATH", "")])
    if "--connect-chatcut" in argv:
        idx = argv.index("--connect-chatcut")
        tgt = argv[idx + 1] if idx + 1 < len(argv) else ""
        tmap = {"cursor": (home / ".cursor/mcp.json", "cursor"), "pi": (home / ".pi/agent/mcp.json", "pi")}
        if tgt not in tmap:
            sys.exit("用法: python3 框架/sop.py check --connect-chatcut cursor|pi")
        if not MCP_BIN.exists():
            sys.exit(f"找不到 {MCP_BIN}:请先打开一次 ChatCut 并登录")
        path, client = tmap[tgt]
        cfg_m = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        want = {"command": "/bin/sh", "args": [str(MCP_BIN)], "env": {"CHATCUT_MCP_CLIENT": client}}
        cfg_m.setdefault("mcpServers", {})["chatcut_desktop"] = want
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg_m, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"✅ 已把 ChatCut 接入 {tgt}:{path}")
        return
    c = load_cfg()
    fix = "--fix" in argv
    res = []
    def add(g, n, ok, who="AI", f="", detail="", level="❌"):
        res.append({"分组": g, "项目": n, "通过": bool(ok), "级别": "✅" if ok else level, "谁来": who, "处理": "" if ok else f, "详情": detail})
    def wh(x): return shutil.which(x, path=env_path)
    def run_cmd(cmd):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            return r.returncode, (r.stdout + r.stderr).strip()
        except Exception as e:
            return 1, str(e)
    add("系统", "macOS", platform.system() == "Darwin", "用户", "仅支持 Mac", platform.platform())
    add("系统", "Apple 芯片", platform.machine() == "arm64", "用户", "本机转写需 arm64", platform.machine())
    add("系统", "Python 3.9+", sys.version_info >= (3, 9), "AI", "升级 Python", sys.version.split()[0])
    add("系统", "配置.json", (ROOT / "配置.json").exists(), "AI", "缺少 配置.json")
    add("基础工具", "uv", wh("uv"), "AI", "`curl -LsSf https://astral.sh/uv/install.sh | sh`")
    add("基础工具", "ffmpeg", wh("ffmpeg"), "AI", "`brew install ffmpeg`")
    add("基础工具", "ffprobe", wh("ffprobe"), "AI", "`brew install ffmpeg`")
    add("基础工具", "本机转写 mlx_whisper", wh("mlx_whisper"), "AI", "`uv tool install mlx-whisper --with socksio`")
    drv = c.get("驱动AI", "Cursor CLI")
    if drv == "Cursor CLI":
        ok = bool(wh("cursor-agent") or wh("agent"))
        add("驱动 AI", "Cursor CLI 已安装", ok, "AI", "`curl https://cursor.com/install -fsS | bash`")
        if ok:
            rc, _ = run_cmd([wh("cursor-agent") or wh("agent"), "status"])
            add("驱动 AI", "Cursor CLI 已登录", rc == 0, "用户", "运行 `cursor-agent login`")
    elif drv == "Codex":
        ok = bool(wh("codex"))
        add("驱动 AI", "Codex 已安装", ok, "用户", "安装 Codex CLI")
    elif drv == "Claude Code":
        ok = bool(wh("claude"))
        add("驱动 AI", "Claude Code 已安装", ok, "用户", "安装 Claude Code")
    add("驱动 AI", "驱动命令已设置", bool(c.get("驱动命令")), "AI", "`python3 框架/sop.py run-ai {prompt}`", level="⚠️")
    add("ChatCut", "ChatCut Desktop 已安装", pathlib.Path("/Applications/ChatCut.app").exists(), "用户", "安装并登录 ChatCut")
    add("ChatCut", "ChatCut MCP 程序存在", MCP_BIN.exists(), "用户", "打开一次 ChatCut 并登录", str(MCP_BIN))
    if drv == "Cursor CLI":
        try:
            s = json.loads((home / ".cursor/mcp.json").read_text()).get("mcpServers", {}).get("chatcut_desktop")
            linked = bool(s) and " " not in str(s.get("command", ""))
        except Exception:
            linked = False
        add("ChatCut", "Cursor CLI 已接入 ChatCut", linked, "AI", "`python3 框架/sop.py check --connect-chatcut cursor`")
    tmp = cache_dir(c) / "tmp"
    if fix:
        tmp.mkdir(parents=True, exist_ok=True)
    add("项目文件夹", "可清理缓存可写", tmp.is_dir() and os.access(tmp, os.W_OK), "AI", "`python3 框架/sop.py check --fix`")
    for k, d in (("待加工目录", "资源/内容/待加工"), ("成片目录", "资源/内容/成片"), ("工作区目录", "资源/内容/工作区"), ("参考目录", "标准/模仿参考"), ("学习目录", "标准/学习")):
        p = folder(k, d)
        if fix: p.mkdir(parents=True, exist_ok=True)
        add("项目文件夹", f"{k} 存在且可写", p.is_dir() and os.access(p, os.W_OK), "AI", "`python3 框架/sop.py check --fix`", str(p))
    add("项目文件夹", "数据库已建好", DB.exists(), "AI", "`python3 框架/sop.py init`")
    if "--json" in argv:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        for r in res:
            print(f"  {r['级别']} [{r['分组']}] {r['项目']}" + (f" → {r['处理']}" if not r['通过'] else ""))
    sys.exit(1 if any(not r["通过"] and r["级别"] == "❌" for r in res) else 0)


def _verify_main(argv=None):
    """全流程自检（文件、A5 零工具名、数据库只读一致性、副本模拟全流程、环境检查）。"""
    import tempfile
    res = []
    def check(name, ok, detail="", level="❌"):
        res.append((name, ok, level))
        print(("✅ " if ok else level + " ") + name + (f"  —— {detail}" if detail else ""))

    print("== A 核心文件与配置（5 文件极简架构）")
    need = ["AGENTS.md", "配置.json", "框架/sop.py", "框架/server.py", "框架/index.html", "标准/创作标准.md", "标准/平台与复盘标准.md"]
    miss = [f for f in need if not (ROOT / f).exists()]
    check("A1 核心文件齐全", not miss, "缺:" + ",".join(miss) if miss else f"{len(need)} 个")
    c = load_cfg()
    req_keys = ("驱动AI", "驱动命令", "自动执行", "监测间隔秒", "工作台端口", "剪辑工具", "发布方式", "发布平台", "待加工目录", "成片目录", "工作区目录", "参考目录", "学习目录", "数据库位置", "成片时长", "发布排期")
    lack = [k for k in req_keys if k not in c]
    check("A2 配置.json 含全部必需变量", not lack, "缺:" + ",".join(lack) if lack else "")
    txt = "\n".join((ROOT / f).read_text(encoding="utf-8") for f in ("标准/创作标准.md", "标准/平台与复盘标准.md"))
    leak = sorted(set(re.findall(r"(?i)chatcut|notion|codex|claude|mcp|ffmpeg|whisper|sqlite", txt)))
    check("A3 标准层不含工具名(换工具不用改)", not leak, ",".join(leak))

    print("\n== B 数据库一致性(只读)")
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    q = lambda s, *a: con.execute(s, a).fetchall()
    have = [r[1] for r in q("pragma table_info(clips)")]
    check("B1 数据库结构最新", all(k in have for k in NEW_COLUMNS["clips"]))
    for name, t, flow in (("素材", "sources", SOURCE_FLOW), ("切片", "clips", CLIP_FLOW), ("发布", "publishes", PUB_FLOW)):
        bad = [r[0] for r in q(f"select distinct 状态 from {t}") if r[0] not in flow]
        check(f"B2 {name}状态合法", not bad, ",".join(map(str, bad)))
    check("B3 无孤立发布记录", q("select count(*) from publishes p left join clips k on k.clip_id=p.clip_id where k.clip_id is null")[0][0] == 0)
    check("B4 无孤立切片记录", q("select count(*) from clips k left join sources s on s.source_id=k.source_id where s.source_id is null")[0][0] == 0)
    n_link = q("select count(*) from publishes where 状态='已发布' and coalesce(作品链接,'')=''")[0][0]
    check("B5 已发布均有作品链接", n_link == 0, f"{n_link} 条缺", level="⚠️")
    con.close()

    print("\n== C 副本模拟全流程(真实库不动)")
    tmpd = pathlib.Path(tempfile.mkdtemp())
    sim = tmpd / "sim.db"
    shutil.copy(DB, sim)
    env = {**os.environ, "SOP_DB": str(sim)}
    def run_s(*args):
        p = subprocess.run([sys.executable, "-I", str(SOP_PY), *args], capture_output=True, text=True, env=env)
        return p.returncode, (p.stdout + p.stderr).strip()
    def expect(label, args, ok=True, contains=None):
        rc, out = run_s(*args)
        good = (rc == 0) == ok and (contains is None or contains in out)
        check("C " + label, good, "" if good else (out.splitlines()[-1][:150] if out else f"rc={rc}"))
    def j(name, obj):
        (tmpd / name).write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return str(tmpd / name)
    expect("新建素材", ["add-source", "--来源", "课程", "--日期", "2099-01-01", "--标题", "模拟", "--状态", "已整理"])
    expect("写入候选", ["add-clips", j("c.json", {"source_id": "课-20990101", "clips": [{"标题": "模拟切片", "起始": "00:01:00", "结束": "00:02:20", "选题类型": "故事", "钩子类型": "提问"}]})], contains="课-20990101-01")
    T = "课-20990101-01"
    expect("AI 不能代挑选", ["set", "clip", T, "待剪", "--by", "AI"], ok=False, contains="人工关卡")
    expect("人工挑选→待剪", ["set", "clip", T, "待剪", "--by", "人工"])
    expect("领取→剪辑中", ["set", "clip", T, "剪辑中", "--by", "AI"])
    expect("登记成片(75秒)", ["update", "clip", T, "成片文件=/tmp/x.mp4", "成片时长_秒=75", "--by", "AI"])
    expect("提交看片→已剪辑", ["set", "clip", T, "已剪辑", "--by", "AI"])
    expect("AI 不能代看片", ["review", T, "通过", "--by", "AI"], ok=False)
    expect("人工看片通过", ["review", T, "通过", "--by", "人工", "--reviewer", "测试"])
    PLATS = c.get("发布平台") or ["抖音"]
    expect("写发布草稿", ["add-pub", j("p.json", {"clip_id": T, "publishes": [{"平台": pl, "标题": "模拟", "候选标题": ["A", "B", "C"], "推荐": "A"} for pl in PLATS]})])
    P = T + "@" + PLATS[0]
    expect("AI 不能代授权发布", ["set", "pub", P, "待发布", "--by", "AI"], ok=False, contains="人工关卡")
    expect("人工授权→待发布", ["set", "pub", P, "待发布", "--by", "人工"])
    rc, out = run_s("plan-slots")
    check("C 排期成功", rc == 0 and f"SLOT {P}" in out)
    expect("待发布→半成功", ["set", "pub", P, "半成功", "--by", "AI", "--note", "测试半成功"])
    expect("监测禁翻半成功", ["set", "pub", P, "待发布", "--by", "监测"], ok=False, contains="人工关卡")
    expect("人工核对→已定时", ["set", "pub", P, "已定时", "--by", "人工"])
    shutil.rmtree(tmpd, ignore_errors=True)

    print("\n== D 本机环境")
    r = subprocess.run([sys.executable, str(SOP_PY), "check", "--json"], capture_output=True, text=True)
    for it in json.loads(r.stdout):
        check(f"D {it['分组']}:{it['项目']}", it["通过"], "" if it["通过"] else it["处理"], level=it["级别"] if it["级别"] != "✅" else "❌")

    fails = [r for r in res if not r[1] and r[2] == "❌"]
    warns = [r for r in res if not r[1] and r[2] == "⚠️"]
    print(f"\n共 {len(res)} 项:通过 {len(res) - len(fails) - len(warns)},警告 {len(warns)},失败 {len(fails)}。")
    sys.exit(1 if fails else 0)


# ============================================================================
# 2. 自动监测调度 (watch)
# ============================================================================
_STATE_DIR = folder("运行状态目录", "资源/运行记录/运行状态")
STATE = _STATE_DIR / ".watch_state.json"
LOCK = _STATE_DIR / ".watch.lock"
TODO_MD = _STATE_DIR / "待办.md"
LOGDIR = _STATE_DIR / "运行日志"
ORDER = ["0-整理", "1-复盘选片", "代审-挑选", "2-剪辑", "代审-看片", "4-文案", "5-封面", "代审-选封面", "代审-发布",
         "6-发布", "7-数据复盘", "8-偏好复盘"]
CLEAR = _STATE_DIR / ".watch_clear.json"
COOL = 3600
MAX_CHAIN = 8
# 注意:Cursor agent 日志常带 permissionMode,不能用裸 "permission" 去匹配,否则会误判成卡权限
STUCK_WORDS = ("需要权限", "需要批准", "等待批准", "权限被拒", "permission prompt",
               "requires approval", "not allowed", "permission denied", "位置权限")
QUOTA_WORDS = ("actionrequirederror", "weekly usage", "buy credits", "not included in your weekly",
               "usage limit", "rate limit", "quota")
# 可自动翻回待发布的备注关键字(严格限定为未提交前的可恢复错误;半成功/超时/扫码/实名/跳过绝不自动翻)
RETRY_OK = ("上传超时", "时间与库不一致", "时间点错", "封面未完成", "封面未生效", "封面上传失败",
            "压缩失败", "压临时")
RETRY_BLOCK = ("扫码", "验证码", "登录已失效", "风控", "权限", "需人工确认", "实名", "account-auth",
               "半成功", "已点发表", "发表按钮已点", "列表无", "列表未见", "未见", "确认发表",
               "创作分成", "直接发表", "跳过", "首帧", "封面不佳", "单条超时", "疑似重复", "仅草稿")


def stamp():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def load_state():
    try:
        st = json.loads(STATE.read_text())
    except Exception:
        st = {}
    # 旧格式:失败时间 = {环节: 时间戳} → 新格式 {环节: {对象: 时间戳}}("*" 表示整个环节)
    ft = st.get("失败时间") or {}
    st["失败时间"] = {k: (v if isinstance(v, dict) else {"*": v}) for k, v in ft.items()}
    return st


def apply_clear(st):
    """工作台上用户处理过的对象:解除冷却,并允许同一批待办再触发一次。"""
    try:
        objs = set(json.loads(CLEAR.read_text()).get("对象", []))
    except Exception:
        return
    CLEAR.unlink(missing_ok=True)
    if not objs:
        return
    for stage, m in st["失败时间"].items():
        for o in list(m):
            if o in objs or o == "*" or o.split("@")[0] in objs:
                m.pop(o, None)
    for stage, ids in (st.get("上次对象") or {}).items():
        if any(i in objs or i.split("@")[0] in objs for i in ids):
            st["上次指纹"].pop(stage, None)
    for o in objs:
        (st.get("最近结果") or {}).pop(o, None)
    print(f"[{stamp()}] 工作台处理过 {len(objs)} 个对象,已解除冷却")


def cooling(st, stage, oid):
    m = st["失败时间"].get(stage, {})
    t = m.get(oid) or m.get("*")
    return bool(t and time.time() - t < COOL)


def note_result(st, ids, stage, kind, text):
    """每个对象最近一次 AI 处理的结果,工作台卡片上显示(失败原因、几点重试)。"""
    r = st.setdefault("最近结果", {})
    for i in ids:
        r[i] = {"环节": stage, "结果": kind, "说明": text[:300], "时间": time.time()}


def save_state(s):
    STATE.write_text(json.dumps(s, ensure_ascii=False, indent=1))


def write_todo(todo):
    lines = [f"# 待办(自动生成,{stamp()})", ""]
    if not todo:
        lines.append("没有待办。")
    for x in todo:
        who = "🤖 AI" if x["执行者"] == "AI" else "👤 需要你"
        lines.append(f"- **{x['环节']}**({who},{len(x['对象'])} 条):{x['说明']}")
        for o in x["对象"][:15]:
            lines.append(f"  - {o}")
        if len(x["对象"]) > 15:
            lines.append(f"  - …共 {len(x['对象'])} 条")
    TODO_MD.write_text("\n".join(lines) + "\n")


def end_line(logf):
    """从运行日志里找最后一个结束行(【完成】/【需人工】/【失败】/【无事】)。
    兼容纯文本输出和 Claude Code / Codex 的 JSON 流输出。
    只看 AI 自己说的话(Claude Code 的 result、Codex 的 agent_message、纯文本行),
    不看工具结果——AI 读过的说明文件里也有结束行的格式示例,不能算数。"""
    texts = []
    for ln in logf.read_text(errors="ignore").splitlines():
        try:
            d = json.loads(ln)
        except ValueError:
            texts.append(ln)
            continue
        if not isinstance(d, dict):
            continue
        if d.get("type") == "result" and isinstance(d.get("result"), str):       # Claude Code
            texts.append(d["result"])
        item = d.get("item") if isinstance(d.get("item"), dict) else {}
        if item.get("type") == "agent_message" and isinstance(item.get("text"), str):  # Codex
            texts.append(item["text"])
        if d.get("type") in ("message_end", "turn_end"):                       # Pi --mode json
            msg = d.get("message") if isinstance(d.get("message"), dict) else {}
            if msg.get("role") == "assistant":
                for c in (msg.get("content") or []):
                    if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str):
                        texts.append(c["text"])
    found = []
    for t in texts:
        found += re.findall(r"【(?:完成|需人工|失败|无事)】[^\n]*", t)
    return found[-1].strip() if found else ""


def quota_fail(logf):
    """驱动模型额度/配额类失败:进程常秒退且无结束行。"""
    try:
        tail = logf.read_text(errors="ignore")[-8000:].lower()
    except Exception:
        return False
    return any(w in tail for w in QUOTA_WORDS)


def _stage_doc(stage):
    if stage.startswith("代审-"):
        return "AGENTS.md"
    if stage in ("6-发布", "7-数据复盘", "8-偏好复盘"):
        return "AGENTS.md"
    return "AGENTS.md"


def prompt_for(stage, ids):
    serial = ""
    stage_doc = _stage_doc(stage)
    if stage == "6-发布":
        plat = ids[0].split("@")[-1] if ids and "@" in ids[0] else ""
        mode = pub_mode(plat) if plat else "自动"
        mode_rule = (
            "【仅草稿模式】该平台在配置.发布平台模式中设为「仅草稿」:chatcut_pub.sh 会自动走 draft 存草稿并标需人工,绝不点发布。"
            if mode == "仅草稿" else
            "若脚本返回退出码 30(半成功)或状态未明,严禁重传,保持半成功等人工核对。"
        )
        serial = (
            "【主引擎=ChatCut 连接器】同一时间只处理对象列表里的这一条;"
            "直接按 AGENTS.md 和 AGENTS.md 执行:"
            "先 python3 框架/sop.py plan-slots 排期,再 python3 框架/sop.py chatcut publish <ID> --dry-run 演练校验,"
            "通过后执行 python3 框架/sop.py chatcut publish <ID> 完成单条定时发布(0 积分,只定时绝不立即发布)。"
            f"{mode_rule}"
        )
    elif stage == "7-数据复盘":
        serial = (
            "【主引擎=ChatCut 连接器】优先运行 python3 框架/sop.py chatcut sync-metrics --refresh 完成 0 积分链接回填与数据采集,"
            "再按 AGENTS.md 输出数据复盘报告。"
        )
    return (f"你在执行项目「视频剪辑SOP」(当前目录)。先读 AGENTS.md,然后只执行一个环节:{stage}。"
            f"对象:{', '.join(ids[:20])}。{serial}按 {stage_doc} 中对应「{stage}」的步骤做,所有状态修改只用 框架/sop.py。"
            "人工关卡(挑选、看片、选封面、审核发布、同意改标准)绝不代做;只有环节名以「代审-」开头时,才按 AGENTS.md 代用户决定,并用 --by AI代审。最后一行按 AGENTS.md 的格式输出结束行。")


def auto_retry_publish():
    """配置.发布自动重试=true 时:把确认未提交且未超重试上限的可恢复类「需人工」翻回「待发布」。"""
    if not CFG.get("发布自动重试"):
        return 0
    c = conn()
    rows = c.execute("select publish_id,平台,备注 from publishes where 状态='需人工'").fetchall()
    eligible = []
    for r in rows:
        pid = r["publish_id"]
        if pub_mode(r["平台"]) == "跳过":
            continue
        if is_half_success(c, pid, r["备注"] or ""):
            continue
        if pub_retry_count(c, pid) > MAX_PUB_RETRY:
            continue
        lines = [ln.strip() for ln in (r["备注"] or "").splitlines() if ln.strip()]
        tail = lines[-1] if lines else ""
        if any(w in tail for w in RETRY_BLOCK):
            continue
        if not any(w in tail for w in RETRY_OK):
            continue
        eligible.append(pid)
    c.close()
    n = 0
    for pid in eligible:
        p = subprocess.run([sys.executable, "-I", str(SOP_PY), "set", "pub", pid,
                            "待发布", "--by", "监测", "--note", "监测:未提交前可恢复失败,自动翻回待发布(限1次)"],
                           cwd=ROOT, capture_output=True)
        if p.returncode == 0:
            n += 1
    if n:
        print(f"[{stamp()}] 发布自动重试:已将 {n} 条需人工翻回待发布")
    return n


def take_lock(stage):
    """原子地拿锁(工作台和定时任务可能同时触发检查)。超过 4 小时的旧锁视为残留。"""
    LOCK.parent.mkdir(exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(fd, f"{stage} {stamp()} pid={os.getpid()}".encode())
            os.close(fd)
            return True
        except FileExistsError:
            stale = time.time() - LOCK.stat().st_mtime >= 4 * 3600
            if not stale:
                try:
                    m = __import__("re").search(r"pid=(\d+)", LOCK.read_text(errors="ignore"))
                    if m:
                        os.kill(int(m.group(1)), 0)
                except ProcessLookupError:
                    stale = True
                except Exception:
                    pass
            if not stale:
                return False
            LOCK.unlink(missing_ok=True)
    return False


def need_transcribe(sid):
    src = folder("工作区目录", "资源/内容/工作区") / sid / "转录文件"
    out = folder("工作区目录", "资源/内容/工作区") / sid / "复盘" / "transcript"
    if not src.is_dir():
        return False
    vids = [p for p in src.iterdir() if p.suffix.lower() in VIDEO_EXT]
    return any(not (out / (p.stem + ".json")).exists() for p in vids)


def pre_transcribe(ids, st):
    """在启动 AI 之前,由监测脚本直接转写(沙箱外、能用 GPU)。返回转写失败的素材。"""
    bad = []
    for sid in ids:
        if not need_transcribe(sid):
            continue
        LOGDIR.mkdir(parents=True, exist_ok=True)
        rotate_logs(LOGDIR, keep=20)
        logf = LOGDIR / f"{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}_转写_{sid}.log"
        LOCK.write_text(f"1-复盘选片 {stamp()} pid={os.getpid()}\n" + json.dumps(
            {"环节": "1-复盘选片", "步骤": "转写", "对象": [sid], "开始": datetime.now(TZ).isoformat(timespec="seconds"),
             "日志": logf.name, "pid": os.getpid()}, ensure_ascii=False))
        print(f"[{stamp()}] ▶ 转写 {sid}(本机,不交给 AI)")
        try:
            with open(logf, "w") as lf:
                rc = subprocess.run([sys.executable, str(SOP_PY), "transcribe", str(folder("工作区目录", "资源/内容/工作区") / sid / "转录文件"), str(folder("工作区目录", "资源/内容/工作区") / sid / "复盘")],
                                    cwd=ROOT, stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT, timeout=3 * 3600).returncode
        except subprocess.TimeoutExpired:
            rc = -1
        if rc != 0 or need_transcribe(sid):
            text = logf.read_text(errors="ignore")
            tail = [l for l in text.splitlines() if l.strip()][-3:]
            if "模型下载失败" in text:
                why = "本机转写失败(模型下载失败):" + (" / ".join(tail) or f"返回码 {rc}")
            elif "识别失败" in text:
                why = "本机转写失败(识别失败):" + (" / ".join(tail) or f"返回码 {rc}")
            else:
                why = "本机转写失败:" + (" / ".join(tail) or f"返回码 {rc}")
            print(f"[{stamp()}] ❌ 1-复盘选片 结束(返回码 {rc}):转写 {sid} 失败")
            subprocess.run([sys.executable, "-I", str(SOP_PY), "set", "source", sid, "需人工", "--by", "AI",
                            "--note", why[:300]], cwd=ROOT, capture_output=True)
            note_result(st, [sid], "1-复盘选片", "失败", why)
            bad.append(sid)
        else:
            print(f"[{stamp()}] ✅ 转写 {sid} 完成")
    return bad


def run_once(dry, force=False, manual=False):
    """检查一次;做了一步并且成功返回 True(调用方会接着检查下一步)。"""
    preview = bool(os.environ.get("SOP_PREVIEW_NO_PUBLISH"))
    if not dry and not preview:
        auto_retry_publish()
    c = conn()
    todo = pending(c)
    c.close()
    write_todo(todo)
    st = load_state()
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    st.setdefault("今日", today)
    if st["今日"] != today:
        st.update({"今日": today, "今日次数": {}})
    st.setdefault("今日次数", {})
    st.setdefault("上次指纹", {})
    st.setdefault("上次对象", {})
    apply_clear(st)

    for x in todo:
        if x["执行者"] != "AI":
            print(f"[{stamp()}] 👤 {x['环节']}:{len(x['对象'])} 条等你处理(见 data/待办.md)")
    actions = sorted([x for x in todo if x["执行者"] == "AI"], key=lambda x: ORDER.index(x["环节"]) if x["环节"] in ORDER else 99)
    if not actions:
        print(f"[{stamp()}] 没有 AI 待办")
        save_state(st)
        return False
    # 一次只做一个环节,按流程顺序;冷却中的对象跳过,不拖住同环节的其他对象
    stage, ids = None, []
    for x in actions:
        if preview and x["环节"] in ("代审-发布", "6-发布", "7-数据复盘"):
            print(f"[{stamp()}] 试用模式跳过 {x['环节']}")
            continue
        live = x["对象"] if force else [i for i in x["对象"] if not cooling(st, x["环节"], i)]
        if not live:
            print(f"[{stamp()}] {x['环节']}:{len(x['对象'])} 个对象上次失败不到 60 分钟,暂不重试")
            continue
        fp = hashlib.sha1(json.dumps(live, ensure_ascii=False).encode()).hexdigest()
        if not force and st["上次指纹"].get(x["环节"]) == fp:
            print(f"[{stamp()}] {x['环节']}:待办和上次一样,不重复触发(状态没有变化)")
            continue
        # 6-发布不限每日次数(只靠串行+锁防并发);其他环节仍一天最多 3 次
        if x["环节"] != "6-发布" and not force and st["今日次数"].get(x["环节"], 0) >= 3:
            print(f"[{stamp()}] {x['环节']}:今天已触发 3 次,不再触发,请人工查看 data/运行日志/")
            continue
        stage, ids = x["环节"], live
        break
    if not stage:
        save_state(st)
        return False
    # 6-发布铁律:无论待发多少条,本轮只交给 AI 一条
    if stage == "6-发布" and len(ids) > 1:
        print(f"[{stamp()}] 6-发布:共 {len(ids)} 条待发,按串行规则本轮只做 1 条:{ids[0]}")
        ids = ids[:1]

    cmd_tpl = CFG.get("驱动命令", "")
    auto = CFG.get("自动执行", False) or manual
    prompt = prompt_for(stage, ids)
    if dry or not auto or not cmd_tpl:
        why = "演练模式" if dry else ("配置里 自动执行=false" if not auto else "配置里没有驱动命令")
        print(f"[{stamp()}] 🤖 待执行 {stage}({len(ids)} 条)。{why},未启动 AI。")
        print("    要执行的指令:" + prompt)
        if not dry:
            st["上次指纹"][stage] = fp
            st["上次对象"][stage] = ids[:50]
        save_state(st)
        return False
    if not take_lock(stage):
        print(f"[{stamp()}] 已有任务在运行(锁文件 {LOCK.name}),本轮跳过")
        return False
    if stage == "1-复盘选片":
        bad = pre_transcribe(ids, st)
        ids = [i for i in ids if i not in bad]
        if not ids:
            LOCK.unlink(missing_ok=True)
            save_state(st)
            return True          # 转写失败的已标需人工;接着看别的活
        prompt = prompt_for(stage, ids)
    LOGDIR.mkdir(parents=True, exist_ok=True)
    rotate_logs(LOGDIR, keep=20)
    logf = LOGDIR / f"{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}_{stage}.log"
    # 锁文件第一段是环节名(兼容旧读法),后面带一行 JSON 给工作台显示实时状态
    LOCK.write_text(f"{stage} {stamp()} pid={os.getpid()}\n" + json.dumps(
        {"环节": stage, "对象": ids[:20], "开始": datetime.now(TZ).isoformat(timespec="seconds"),
         "日志": logf.name, "pid": os.getpid(), "步骤": "启动中"}, ensure_ascii=False))
    args = [a.replace("{prompt}", prompt) for a in shlex.split(cmd_tpl)]
    print(f"[{stamp()}] ▶ 启动 {stage}:{args[0]} …(日志 {logf.relative_to(ROOT)})")
    st["今日次数"][stage] = st["今日次数"].get(stage, 0) + 1
    # 6-发布单条超时(默认 12 分钟);其它环节仍 3 小时
    if stage == "6-发布":
        timeout = int(float(CFG.get("发布单条超时分钟") or 12) * 60)
    else:
        timeout = 3 * 3600
    try:
        with open(logf, "w") as lf:
            rc = subprocess.run(args, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT, timeout=timeout).returncode
        end = end_line(logf)
        kind = end[1:3] if end else ""
        if (not end) and quota_fail(logf):
            # 额度秒退:不空耗今日次数,文案单独标明(别当成「没有结束行」)
            st["今日次数"][stage] = max(0, st["今日次数"].get(stage, 1) - 1)
            kind, end = "额度", "驱动模型额度不足,请在工作台换 Cursor 模型或加额度后点「现在重试」"
            print(f"[{stamp()}] 💳 {stage} 额度类失败(不计入今日次数):{end}")
        ok = rc == 0 and kind in ("完成", "无事", "需人")
        mark = {"完成": "✅", "无事": "✅", "需人": "👤", "额度": "💳"}.get(kind, "❌") if (rc == 0 or kind == "额度") else "❌"
        if kind != "额度":
            print(f"[{stamp()}] {mark} {stage} 结束(返回码 {rc}):{(end or '没有找到结束行')[:200]}")
        if kind == "需人" and any(w in end.lower() for w in STUCK_WORDS):
            kind = "卡权限"
        elif not end and kind != "额度":
            tail = logf.read_text(errors="ignore")[-4000:].lower()
            if any(w in tail for w in STUCK_WORDS):
                kind, end = "卡权限", "AI 停在等权限批准(无人值守时没人能批),请看运行日志"
        fm = st["失败时间"].setdefault(stage, {})
        fm.pop("*", None)
        if ok and kind != "卡权限":
            for i in ids:
                fm.pop(i, None)
            st["上次指纹"][stage] = fp
            st["上次对象"][stage] = ids[:50]
        else:
            for i in ids:
                fm[i] = time.time()
        label = {"完成": "完成", "无事": "完成", "需人": "需人工", "额度": "额度不足"}.get(kind, kind or "失败")
        note_result(st, ids, stage, label, end or "没有找到结束行")
        return ok and kind != "卡权限"
    except subprocess.TimeoutExpired:
        mins = timeout // 60
        print(f"[{stamp()}] ❌ {stage} 超过 {mins} 分钟未结束,已停止等待")
        for i in ids:
            st["失败时间"].setdefault(stage, {})[i] = time.time()
        note_result(st, ids, stage, "失败", f"超过 {mins} 分钟未结束")
        if stage == "6-发布":
            for i in ids:
                subprocess.run([sys.executable, "-I", str(SOP_PY), "set", "pub", i, "半成功",
                                "--by", "AI", "--note", f"单条超时{mins}分钟未确认完成(可能已提交,禁止直接重传,请先核对后台)"],
                               cwd=ROOT, capture_output=True)
        return False
    finally:
        LOCK.unlink(missing_ok=True)
        save_state(st)


def chain(dry, force=False, manual=False):
    """做完一步立刻看下一步,直到没活、要等人或失败(最多 MAX_CHAIN 步)。"""
    for n in range(MAX_CHAIN):
        if not run_once(dry, force and n == 0, manual=manual):
            return
        print(f"[{stamp()}] → 接着检查下一步")


def _watch_main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--once", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true", help="忽略'没变化/失败冷却/次数上限',立即触发(调试用)")
    p.add_argument("--manual", action="store_true", help="工作台手动点击立即运行(不受 自动执行=false 限制)")
    a = p.parse_args(argv)
    if a.once:
        chain(a.dry_run, a.force or a.manual, a.manual)
        return
    gap = int(CFG.get("监测间隔秒", 300))
    print(f"开始监测,每 {gap} 秒检查一次。Ctrl+C 停止。")
    while True:
        try:
            chain(a.dry_run, a.force)
        except SystemExit:
            pass
        except Exception as e:
            print(f"[{stamp()}] 监测出错:{e}")
        time.sleep(gap)




# ============================================================================
# 3. ChatCut 0 积分发布与数据桥接 (chatcut)
# ============================================================================
# 严格 0 积分工具白名单（绝不允许调用付费生图/生视频/对话工具）
ALLOWED_TOOLS = {
    "list_connectors",
    "manage_connectors",
    "list_projects",
    "target_project",
    "create_project",
    "push_asset",
    "assisted_publish",
    "read_content_insights",
    "read_website_account",
    "read_billing",
}

PLAT_TO_CC = {
    "抖音": "douyin",
    "B站": "bilibili",
    "视频号": "channels",
    "小红书": "xiaohongshu",
    "快手": "kuaishou",
}
CC_TO_PLAT = {v: k for k, v in PLAT_TO_CC.items()}
TEST_WORDS = ("流程测试", "测试片", "demo", "彩条", "smpte")
RELAY_PROJECT_NAME = "SOP 发布中转"




def db_path(cfg: dict) -> Path:
    return ROOT / cfg.get("数据库位置", "资源/运行记录/运行状态/sop.db")


def tmp_dir(cfg: dict) -> Path:
    d = ROOT / cfg.get("可清理缓存目录", "资源/运行记录/可清理缓存") / "tmp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cc_resolve_path(p: str | None) -> Path | None:
    if not p:
        return None
    raw = Path(os.path.expanduser(p))
    if raw.is_absolute():
        return raw if raw.exists() else None
    cand = ROOT / raw
    if cand.exists():
        return cand
    # 兼容旧路径前缀（成片/ → 资源/内容/成片/）
    for old_prefix, cfg_key, default in (
        ("成片/", "成片目录", "资源/内容/成片"),
        ("工作区/", "工作区目录", "资源/内容/工作区"),
        ("待加工/", "待加工目录", "资源/内容/待加工"),
    ):
        if p.startswith(old_prefix):
            alt = ROOT / load_cfg().get(cfg_key, default) / p[len(old_prefix):]
            if alt.exists():
                return alt
    return None


def parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        return dt.astimezone(TZ)
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=TZ)
        except Exception:
            continue
    return None


def run_db(*args: str) -> tuple[int, str]:
    r = subprocess.run(
        [sys.executable, str(DB_PY), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    out = (r.stdout or "") + (("\n" + r.stderr) if r.stderr else "")
    return r.returncode, out.strip()


def ffprobe_duration(path: Path) -> float | None:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        return None
    try:
        return float(r.stdout.strip())
    except Exception:
        return None


class ChatCutMCP:
    """标准 stdio JSON-RPC 客户端，连接本机 ChatCut Desktop MCP。"""

    def __init__(self, timeout: float = 45.0):
        self.timeout = timeout
        self.proc: subprocess.Popen[str] | None = None
        self._id = 0

    def __enter__(self) -> "ChatCutMCP":
        if not MCP_BIN.exists():
            raise RuntimeError(f"找不到 ChatCut MCP 程序：{MCP_BIN}（请先安装并打开一次 ChatCut Desktop）")
        client_map = {"Cursor CLI": "cursor", "Claude Code": "claude_code", "Codex": "codex_app", "Pi": "pi"}
        client = client_map.get(load_cfg().get("驱动AI", ""), "claude_code")
        env = dict(os.environ, CHATCUT_MCP_CLIENT=client)
        self.proc = subprocess.Popen(
            ["/bin/sh", str(MCP_BIN)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "video-clip-sop", "version": "1.0"},
            },
        )
        self._notify("notifications/initialized")
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None

    def _notify(self, method: str, params: dict | None = None):
        assert self.proc and self.proc.stdin
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _request(self, method: str, params: dict, timeout: float | None = None) -> dict:
        assert self.proc and self.proc.stdin and self.proc.stdout
        self._id += 1
        rid = self._id
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        deadline = time.time() + (timeout or self.timeout)
        while time.time() < deadline:
            r, _, _ = select.select([self.proc.stdout], [], [], 0.5)
            if not r:
                if self.proc.poll() is not None:
                    err = (self.proc.stderr.read() if self.proc.stderr else "")[:400]
                    raise RuntimeError(f"ChatCut MCP 提前退出（code={self.proc.returncode}）：{err}")
                continue
            line = self.proc.stdout.readline()
            if not line:
                err = (self.proc.stderr.read() if self.proc.stderr else "")[:400]
                raise RuntimeError(f"ChatCut MCP 连接关闭（{method}，code={self.proc.poll()}）：{err}")
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(f"MCP error ({method}): {msg['error']}")
                return msg.get("result") or {}
        raise TimeoutError(f"ChatCut MCP 调用超时（{method}）")

    def call(self, tool: str, arguments: dict | None = None, timeout: float | None = None) -> dict:
        if tool not in ALLOWED_TOOLS:
            raise RuntimeError(f"红线拦截：禁止调用非白名单工具 {tool}")
        res = self._request("tools/call", {"name": tool, "arguments": arguments or {}}, timeout=timeout)
        if res.get("isError"):
            txt = "\n".join(c.get("text", "") for c in (res.get("content") or []) if isinstance(c, dict))
            raise RuntimeError(f"工具 {tool} 返回错误：{txt}")
        texts = [c.get("text", "") for c in (res.get("content") or []) if isinstance(c, dict) and c.get("type") == "text"]
        dec = json.JSONDecoder()
        for t in texts:
            s = t.lstrip()
            if not s:
                continue
            try:
                obj, _ = dec.raw_decode(s)
                if isinstance(obj, dict):
                    return obj
                if isinstance(obj, list):
                    return {"items": obj}
            except Exception:
                continue
        raw = "\n".join(texts).strip()
        return {"raw": raw} if raw else {}


def pick_any_project_id(cc: ChatCutMCP, preferred_id: str | None = None, preferred_name: str | None = None, create_if_missing: bool = False) -> str | None:
    data = cc.call("list_projects", {})
    projs = data.get("projects") or data.get("items") or (data if isinstance(data, list) else [])
    if preferred_id:
        for pr in projs:
            pid = pr.get("projectId") or pr.get("id")
            if pid == preferred_id:
                return pid
    if preferred_name:
        for pr in projs:
            if pr.get("name") == preferred_name:
                return pr.get("projectId") or pr.get("id")
    if create_if_missing:
        target_name = preferred_name or RELAY_PROJECT_NAME
        for pr in projs:
            if pr.get("name") == RELAY_PROJECT_NAME:
                return pr.get("projectId") or pr.get("id")
        created = cc.call("create_project", {"name": target_name, "compositionWidth": 1080, "compositionHeight": 1920, "openWindow": False})
        return created.get("projectId") or created.get("id")
    if projs:
        return projs[0].get("projectId") or projs[0].get("id")
    return None


def get_credits(cc: ChatCutMCP) -> float | None:
    try:
        b = cc.call("read_billing", {})
        val = b.get("availableCredits")
        return float(val) if val is not None else None
    except Exception:
        return None


def cmd_status(args):
    cfg = load_cfg()
    plats = cfg.get("发布平台", list(PLAT_TO_CC.keys()))
    modes = cfg.get("发布平台模式", {})
    with ChatCutMCP() as cc:
        conns = cc.call("list_connectors", {})
        pid = pick_any_project_id(cc)
        ap = cc.call("assisted_publish", {"action": "list_accounts", "projectId": pid}) if pid else {}
        credits = get_credits(cc)

    by_cc = {c.get("platform"): c for c in (conns.get("connectors") or [])}
    specs = ap.get("platformSpecs") or {}
    accounts_by_cc = {}
    for a in (ap.get("accounts") or []):
        accounts_by_cc.setdefault(a.get("platform"), []).append(a)

    rows = []
    for plat in plats:
        prov = PLAT_TO_CC.get(plat)
        c = by_cc.get(prov, {})
        accts = accounts_by_cc.get(prov) or c.get("accounts") or []
        signed = c.get("status") == "connected" or any(a.get("signedIn") for a in accts)
        names = [a.get("displayName") or a.get("rawDisplayName") or a.get("username") or a.get("localAccountId") or a.get("accountId") for a in accts]
        sw = (specs.get(prov) or {}).get("scheduleWindow")
        rows.append({
            "平台": plat,
            "provider": prov,
            "已连接": signed,
            "账号": [n for n in names if n],
            "模式": modes.get(plat, "自动"),
            "定时窗口": sw,
        })

    if args.json:
        print(json.dumps({"availableCredits": credits, "platforms": rows}, ensure_ascii=False, indent=2))
        return 0

    print(f"ChatCut 连接器状态（当前剩余积分：{credits if credits is not None else '未知'}；发布与国内数据采集均为 0 积分）")
    for r in rows:
        icon = "✅" if r["已连接"] else "❌"
        acct_s = "、".join(r["账号"]) if r["账号"] else "未连接"
        win = r["定时窗口"]
        win_s = f" | 定时窗 {win.get('minMinutes')}分~{win.get('maxDays')}天" if isinstance(win, dict) else ""
        print(f"  {icon} {r['平台']:<4} [{r['模式']}] 账号：{acct_s}{win_s}")
    disconnected = [r["平台"] for r in rows if not r["已连接"] and r["模式"] != "跳过"]
    if disconnected:
        print(f"\n提示：未连接平台可运行 `python3 框架/sop.py chatcut connect <平台>` 唤起 ChatCut 扫码登录（待连：{'、'.join(disconnected)}）")
    return 0


def cmd_connect(args):
    plat = args.platform.strip()
    prov = PLAT_TO_CC.get(plat, plat.lower())
    if prov not in CC_TO_PLAT:
        print(f"不支持的平台：{plat}（支持：{'、'.join(PLAT_TO_CC.keys())}）", file=sys.stderr)
        return 2
    with ChatCutMCP() as cc:
        res = cc.call("manage_connectors", {"action": "connect", "platform": prov})
    print(f"已在 ChatCut Desktop 打开【{CC_TO_PLAT[prov]}】连接/扫码流程，请在弹出的窗口内完成登录。")
    if res.get("status"):
        print("返回状态：", res.get("status"))
    return 0


def norm_title(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"#\S+", "", s)
    s = re.sub(r"【[^】]{1,16}】", "", s)
    s = re.sub(r"[\s\-—_·.,，。！？!?：:；;“”\"'‘’()（）\[\]【】《》<>|/\\]+", "", s)
    return s.lower()


def extract_id_token(url: str | None) -> str | None:
    if not url:
        return None
    for pat in (r"(BV[0-9A-Za-z]{8,})", r"/explore/([0-9a-f]{16,})", r"/video/(\d{10,})", r"/short-video/([0-9A-Za-z_-]{8,})"):
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return None


def match_publication(pub: dict, candidates: list[dict]) -> dict | None:
    """将本地 publish 记录精准匹配到 ChatCut 拉回的已发布作品。"""
    pub_url_tok = extract_id_token(pub.get("作品链接"))
    if pub_url_tok:
        for item in candidates:
            if item.get("postId") == pub_url_tok or extract_id_token(item.get("url")) == pub_url_tok:
                return item

    target_titles = [norm_title(pub.get("标题")), norm_title(pub.get("切片标题"))]
    target_titles = [t for t in target_titles if len(t) >= 4]
    if not target_titles:
        return None
    pub_dt = parse_dt(pub.get("发布时间"))

    best_score = 0.0
    best_item = None
    for item in candidates:
        cand_norm = norm_title(item.get("title"))
        if not cand_norm:
            continue
        score = 0.0
        for tt in target_titles:
            if tt == cand_norm:
                score = max(score, 1.0)
            elif len(tt) >= 6 and (tt in cand_norm or cand_norm in tt):
                score = max(score, 0.88)
            else:
                ratio = difflib.SequenceMatcher(None, tt, cand_norm).ratio()
                score = max(score, ratio)
        if score < 0.72:
            continue
        cand_dt = parse_dt(item.get("publishedAt"))
        if pub_dt and cand_dt:
            diff_h = abs((cand_dt - pub_dt).total_seconds()) / 3600.0
            if diff_h <= 2:
                score += 0.12
            elif diff_h <= 36:
                score += 0.05
            elif diff_h > 120 and score < 0.95:
                continue
        if score > best_score:
            best_score = score
            best_item = item
    return best_item


def to_num(v) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except Exception:
        return None


def cmd_sync_metrics(args):
    cfg = load_cfg()
    plats = cfg.get("发布平台", list(PLAT_TO_CC.keys()))
    now_dt = datetime.now(TZ)

    con = sqlite3.connect(db_path(cfg))
    con.row_factory = sqlite3.Row
    rows = [
        dict(r)
        for r in con.execute(
            """
            select p.publish_id, p.clip_id, p.平台, p.状态, p.标题, p.发布时间, p.作品链接,
                   k.标题 as 切片标题
            from publishes p
            left join clips k on k.clip_id = p.clip_id
            where p.状态 in ('已定时', '已发布')
            """
        )
    ]
    existing_metrics: dict[str, set[str]] = {}
    for r in con.execute("select publish_id, 时间档 from metrics"):
        existing_metrics.setdefault(r["publish_id"], set()).add(r["时间档"])
    con.close()

    # 筛选出需要处理的目标记录（与 db.py next 逻辑对齐）
    need_fill: list[dict] = []
    need_link: list[dict] = []
    need_tiers: dict[str, list[str]] = {}

    for r in rows:
        if r["平台"] not in plats:
            continue
        pt = parse_dt(r["发布时间"])
        if r["状态"] == "已定时" and pt and pt <= now_dt:
            need_fill.append(r)
        if r["状态"] == "已发布" and not (r.get("作品链接") or "").strip():
            need_link.append(r)
        if r["状态"] in ("已发布", "已定时") and pt and pt <= now_dt:
            have = existing_metrics.get(r["publish_id"], set())
            due = [tier for tier, hrs in (("24h", 24), ("72h", 72), ("7d", 168)) if pt + timedelta(hours=hrs) <= now_dt and tier not in have]
            if due:
                need_tiers[r["publish_id"]] = due

    if not need_fill and not need_link and not need_tiers:
        summary = {"connectedPlatforms": [], "unconnectedPlatforms": [], "filled": [], "linked": [], "metrics": [], "unmatched": [], "note": "当前无到点待回填或待采集记录"}
        print(json.dumps(summary, ensure_ascii=False, indent=2) if args.json else "【无事】7-数据复盘｜当前没有到点待回填或待采集数据的作品")
        return 0

    with ChatCutMCP(timeout=60.0) as cc:
        conns = cc.call("list_connectors", {})
        pid = pick_any_project_id(cc)
        if not pid:
            print("ChatCut 中暂无任何工程，请先在 ChatCut 创建一个工程后再拉取数据。", file=sys.stderr)
            return 1
        connected_cc = {
            c.get("platform")
            for c in (conns.get("connectors") or [])
            if c.get("status") == "connected" and c.get("platform") in CC_TO_PLAT
        }
        connected_plats = [CC_TO_PLAT[p] for p in sorted(connected_cc)]
        unconnected_plats = [p for p in plats if PLAT_TO_CC.get(p) not in connected_cc]

        pubs_by_cc: dict[str, list[dict]] = {}
        if connected_cc:
            offset = 0
            for page_idx in range(args.max_pages):
                call_args = {"view": "content", "limit": 50, "offset": offset, "projectId": pid}
                if args.refresh and page_idx == 0:
                    call_args["refresh"] = True
                res = cc.call("read_content_insights", call_args, timeout=90.0)
                items = res.get("publications") or []
                for it in items:
                    prov = it.get("provider")
                    if prov:
                        pubs_by_cc.setdefault(prov, []).append(it)
                nxt = res.get("nextOffset")
                if nxt is None or not items:
                    break
                offset = int(nxt)

    by_id = {r["publish_id"]: r for r in rows}
    target_ids = sorted({r["publish_id"] for r in need_fill} | {r["publish_id"] for r in need_link} | set(need_tiers.keys()))

    filled, linked, metrics_payload, unmatched, skipped_unconnected = [], [], [], [], []
    fill_ids = {r["publish_id"] for r in need_fill}
    link_ids = {r["publish_id"] for r in need_link}

    for pub_id in target_ids:
        pub = by_id[pub_id]
        prov = PLAT_TO_CC.get(pub["平台"])
        if prov not in connected_cc:
            skipped_unconnected.append({"publish_id": pub_id, "平台": pub["平台"], "原因": "ChatCut 尚未连接该平台"})
            continue
        hit = match_publication(pub, pubs_by_cc.get(prov, []))
        if not hit:
            unmatched.append({"publish_id": pub_id, "平台": pub["平台"], "标题": pub.get("标题")})
            continue

        url = (hit.get("url") or "").strip()
        if pub_id in fill_ids:
            filled.append({"publish_id": pub_id, "url": url, "matchedTitle": hit.get("title")})
            if not args.dry_run:
                if url:
                    run_db("update", "pub", pub_id, f"作品链接={url}", "--by", "AI")
                run_db("checked", pub_id, f"ChatCut 连接器核对已发布（{hit.get('title', '')[:30]}）")
                run_db("set", "pub", pub_id, "已发布", "--by", "AI", "--note", "ChatCut 连接器自动回填链接")
        elif pub_id in link_ids and url:
            linked.append({"publish_id": pub_id, "url": url, "matchedTitle": hit.get("title")})
            if not args.dry_run:
                run_db("update", "pub", pub_id, f"作品链接={url}", "--by", "AI")
                run_db("checked", pub_id, f"ChatCut 连接器补全链接（{hit.get('title', '')[:30]}）")

        due_list = need_tiers.get(pub_id) or []
        # 仅在已是已发布或刚刚完成回填且有链接时写入指标
        has_url_now = bool((pub.get("作品链接") or "").strip() or url)
        is_pub_now = pub["状态"] == "已发布" or pub_id in fill_ids
        if due_list and is_pub_now and has_url_now:
            views = to_num(hit.get("views"))
            likes = to_num(hit.get("likes"))
            comments = to_num(hit.get("comments"))
            saves = to_num(hit.get("saves"))
            shares = to_num(hit.get("shares"))
            if any(v is not None for v in (views, likes, comments, saves, shares)):
                # 取当前已到点的最高档位（同时补全缺失的低档位时也按当前快照落档）
                for tier in due_list:
                    metrics_payload.append({
                        "publish_id": pub_id,
                        "时间档": tier,
                        "播放": views,
                        "点赞": likes,
                        "评论": comments,
                        "收藏": saves,
                        "转发": shares,
                    })

    if metrics_payload and not args.dry_run:
        mfile = tmp_dir(cfg) / f"chatcut_metrics_{int(time.time())}.json"
        mfile.write_text(json.dumps(metrics_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        code, out = run_db("add-metrics", str(mfile))
        if code != 0:
            print(f"写入指标失败：{out}", file=sys.stderr)
            return 1

    result = {
        "dryRun": bool(args.dry_run),
        "connectedPlatforms": connected_plats,
        "unconnectedPlatforms": unconnected_plats,
        "filledCount": len(filled),
        "linkedCount": len(linked),
        "metricsCount": len(metrics_payload),
        "unmatchedCount": len(unmatched),
        "skippedUnconnectedCount": len(skipped_unconnected),
        "filled": filled,
        "linked": linked,
        "metrics": metrics_payload,
        "unmatched": unmatched,
        "skippedUnconnected": skipped_unconnected,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    tag = "[DRY-RUN] " if args.dry_run else ""
    print(f"{tag}ChatCut 数据同步完成（已连：{'、'.join(connected_plats) or '无'}；未连：{'、'.join(unconnected_plats) or '无'}）")
    print(f"  - 回填已定时→已发布：{len(filled)} 条")
    print(f"  - 补全作品链接：{len(linked)} 条")
    print(f"  - 写入指标档位：{len(metrics_payload)} 条")
    if unmatched:
        print(f"  - 已连平台但未匹配到：{len(unmatched)} 条 -> " + "、".join(u["publish_id"] for u in unmatched[:6]))
    if skipped_unconnected:
        print(f"  - 未连平台跳过：{len(skipped_unconnected)} 条（可在 ChatCut 连接器登录对应平台）")
    return 0


def parse_tags(raw: str | None, max_tags: int | None) -> list[str]:
    if not raw:
        return []
    parts = re.findall(r"#([^\s#]+)", raw)
    if not parts:
        parts = [x.strip().lstrip("#") for x in re.split(r"[\s,，、]+", raw) if x.strip()]
    out, seen = [], set()
    for p in parts:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    if max_tags and len(out) > max_tags:
        out = out[:max_tags]
    return out


def find_target_status(st: dict, approval_id: str | None, request_id: str | None) -> tuple[dict | None, dict | None]:
    """从 assisted_publish get_status 返回的 batches 里精准定位本次提交对应的 batch 与 target。"""
    batches = st.get("batches") or []
    for b in batches:
        if approval_id and b.get("approvalId") != approval_id:
            continue
        for t in (b.get("targets") or []):
            if request_id and t.get("requestId") != request_id:
                continue
            return b, t
    if request_id:
        for b in batches:
            for t in (b.get("targets") or []):
                if t.get("requestId") == request_id:
                    return b, t
    return None, None


def format_target_issue(t: dict) -> str:
    parts = []
    if t.get("handoffSummary"):
        parts.append(str(t["handoffSummary"]))
    if t.get("error") or t.get("failureReason"):
        parts.append(str(t.get("error") or t.get("failureReason")))
    if t.get("checklist"):
        parts.append("待确认项:" + ",".join(str(x) for x in t["checklist"]))
    if t.get("rejectedTags"):
        parts.append("拒收标签:" + ",".join(str(x) for x in t["rejectedTags"]))
    return "；".join(parts)[:300]


def cmd_audit(args):
    """只读对账：列出 ChatCut 所有工程的 assisted_publish 真实状态，并与本地 sop.db 比对。"""
    cfg = load_cfg()
    con = sqlite3.connect(db_path(cfg))
    con.row_factory = sqlite3.Row
    db_pubs = [dict(r) for r in con.execute("select publish_id, clip_id, 平台, 状态, 标题, 发布时间 from publishes")]
    con.close()

    with ChatCutMCP(timeout=45.0) as cc:
        data = cc.call("list_projects", {})
        projs = data.get("projects") or data.get("items") or []
        records = []
        for pr in projs:
            pid = pr.get("projectId") or pr.get("id")
            if not pid:
                continue
            st = cc.call("assisted_publish", {"action": "get_status", "projectId": pid})
            for b in (st.get("batches") or []):
                for t in (b.get("targets") or []):
                    plat = CC_TO_PLAT.get(t.get("platform"), t.get("platform"))
                    # 匹配本地 publish_id
                    hit_pub = None
                    nt = norm_title(t.get("title"))
                    for dp in db_pubs:
                        if dp["平台"] == plat and nt and norm_title(dp["标题"]) == nt:
                            hit_pub = dp
                            break
                    records.append({
                        "project": pr.get("name"),
                        "approvalId": b.get("approvalId"),
                        "requestId": t.get("requestId"),
                        "平台": plat,
                        "title": t.get("title"),
                        "ccState": t.get("state"),
                        "ccStage": t.get("stage"),
                        "sched": t.get("platformScheduledAtLocal") or t.get("scheduleAtLocal"),
                        "issue": format_target_issue(t),
                        "publish_id": hit_pub["publish_id"] if hit_pub else None,
                        "dbState": hit_pub["状态"] if hit_pub else None,
                    })

    if args.json:
        print(json.dumps(records, ensure_ascii=False, indent=2))
        return 0
    for r in records:
        mismatch = " ⚠️库状态不一致" if (r["dbState"] == "已定时" and r["ccState"] not in ("scheduled", "published")) or (r["dbState"] == "半成功" and r["ccState"] == "scheduled") else ""
        print(f"  {r['publish_id'] or r['title']:<24} | 库={str(r['dbState']):<4} | CC={r['ccState']}/{r['ccStage']} | {r['sched'] or ''}{mismatch}")
        if r["issue"]:
            print(f"    └─ {r['issue']}")
    return 0
def extract_asset_id(push_res: dict) -> str | None:
    if not isinstance(push_res, dict):
        return None
    for k in ("assetId", "id"):
        if isinstance(push_res.get(k), str) and push_res[k]:
            return push_res[k]
    for arr_k in ("assets", "items", "results"):
        arr = push_res.get(arr_k)
        if isinstance(arr, list) and arr:
            first = arr[0]
            if isinstance(first, dict):
                return first.get("assetId") or first.get("id")
    return None


def cmd_publish(args):
    """按 SOP 铁律通过 ChatCut assisted_publish 单条串行定时发布。
    退出码与 AGENTS.md 保持完全一致：
      0  成功（已定时 / 已存草稿 / 已 handoff）
      10 ChatCut 未连接该平台或登录失效
      20 查重命中（严禁重传）
      21 内容/封面/测试片/prepare 校验未通过（未提交）
      22 排期时间缺失或超出平台定时窗口（未提交）
      30 半成功（已提交但最终状态未明或超时，严禁重传）
    """
    cfg = load_cfg()
    con = sqlite3.connect(db_path(cfg))
    con.row_factory = sqlite3.Row
    pub = con.execute("select * from publishes where publish_id=?", (args.publish_id,)).fetchone()
    if not pub:
        con.close()
        print(f"找不到发布记录：{args.publish_id}", file=sys.stderr)
        return 21
    pub = dict(pub)
    clip = con.execute("select * from clips where clip_id=?", (pub["clip_id"],)).fetchone()
    con.close()
    if not clip:
        print(f"找不到对应切片：{pub['clip_id']}", file=sys.stderr)
        return 21
    clip = dict(clip)

    plat = pub["平台"]
    prov = PLAT_TO_CC.get(plat)
    if not prov:
        print(f"平台 {plat} 不在 ChatCut 支持列表内", file=sys.stderr)
        return 21

    if pub["状态"] != "待发布" and not args.dry_run:
        print(f"红线拦截：{args.publish_id} 当前状态为「{pub['状态']}」，仅「待发布」允许发布", file=sys.stderr)
        return 21

    cfg_mode = (cfg.get("发布平台模式") or {}).get(plat, "自动")
    if cfg_mode == "跳过" and not args.mode:
        print(f"平台 {plat} 在配置中设为「跳过」，停止发布", file=sys.stderr)
        return 21

    mode = args.mode or {"自动": "auto", "仅草稿": "draft", "手点": "handoff"}.get(cfg_mode, "auto")
    intent = {"auto": "publish", "draft": "draft", "handoff": "handoff"}[mode]

    # 1. 校验排期时间（严禁立即发布）
    sched_dt = parse_dt(pub.get("发布时间"))
    now_dt = datetime.now(TZ)
    if intent != "draft":
        if not sched_dt:
            print("红线拦截：publishes.发布时间 为空，请先运行 `python3 框架/sop.py plan-slots` 排期（严禁立即发布）", file=sys.stderr)
            return 22
        if sched_dt <= now_dt + timedelta(minutes=5):
            print(f"红线拦截：排定时间 {sched_dt.isoformat()} 已过期或过近，禁止发布", file=sys.stderr)
            return 22

    # 2. 校验成片、时长、禁止测试片
    video_ref = clip.get("成片文件") or clip.get("成片")
    video_path = _cc_resolve_path(video_ref)
    if not video_path:
        print(f"找不到成片文件：{video_ref}", file=sys.stderr)
        return 21
    check_text = f"{pub.get('标题') or ''} {pub.get('简介') or ''} {video_path.name}".lower()
    if any(w in check_text for w in TEST_WORDS):
        print("红线拦截：疑似测试片/占位内容，禁止上正式账号", file=sys.stderr)
        return 21
    dur = ffprobe_duration(video_path)
    min_dur = float((cfg.get("成片时长") or [60, 300])[0])
    if dur is None or dur < min_dur:
        print(f"红线拦截：成片时长 {dur}s 低于下限 {min_dur}s", file=sys.stderr)
        return 21

    # 3. 校验封面合规
    cover_v = _cc_resolve_path(pub.get("封面竖") or pub.get("封面"))
    cover_h = _cc_resolve_path(pub.get("封面横"))
    if not cover_v and not cover_h:
        print("红线拦截：缺少正式封面图，请先完成 5-封面", file=sys.stderr)
        return 21
    if cfg.get("生图方式") == "Codex":
        for cp in (cover_v, cover_h):
            if cp and "模板" in cp.name:
                print(f"红线拦截：生图方式=Codex 时禁止使用模板后备封面（{cp.name}）", file=sys.stderr)
                return 21

    # 4. 连接 ChatCut，检查账号与定时窗口
    with ChatCutMCP(timeout=90.0) as cc:
        billing_before = get_credits(cc)
        preferred_proj = clip.get("剪辑工程") or None
        preferred_name = f"SOP {clip.get('source_id')}" if clip.get("source_id") else RELAY_PROJECT_NAME
        pid = pick_any_project_id(cc, preferred_id=preferred_proj, preferred_name=preferred_name, create_if_missing=not args.dry_run)
        if not pid:
            print("无法获取 ChatCut 工程 ID", file=sys.stderr)
            return 21

        ap_info = cc.call("assisted_publish", {"action": "list_accounts", "projectId": pid})
        accts = [a for a in (ap_info.get("accounts") or []) if a.get("platform") == prov and a.get("signedIn")]
        if not accts:
            print(f"ChatCut 尚未登录【{plat}】，请先运行 `python3 框架/sop.py chatcut connect {plat}` 扫码登录", file=sys.stderr)
            return 10
        acct = accts[0]
        spec = (ap_info.get("platformSpecs") or {}).get(prov) or {}

        # 检查平台原生定时窗口
        schedule_iso = sched_dt.strftime("%Y-%m-%dT%H:%M:%S+08:00") if sched_dt else None
        if intent == "publish" and sched_dt:
            win = spec.get("scheduleWindow") or {}
            min_m = win.get("minMinutes")
            max_d = win.get("maxDays")
            delta_m = (sched_dt - now_dt).total_seconds() / 60.0
            if min_m is not None and delta_m < float(min_m):
                print(f"定时时间距现在 {delta_m:.0f} 分钟，短于 {plat} 最短提前量 {min_m} 分钟", file=sys.stderr)
                return 22
            if max_d is not None and delta_m > float(max_d) * 1440:
                print(f"定时时间距现在 {delta_m/1440:.1f} 天，超过 {plat} 最长窗口 {max_d} 天", file=sys.stderr)
                return 22

        title = (pub.get("标题") or clip.get("标题") or "").strip()
        max_title = spec.get("maxTitleChars")
        if max_title and len(title) > int(max_title):
            title = title[: int(max_title)]
        body = (pub.get("简介") or "").strip()
        tags = parse_tags(pub.get("标签"), spec.get("maxTags"))

        target_preview = {
            "platform": prov,
            "localAccountId": acct.get("localAccountId"),
            "accountName": acct.get("displayName"),
            "intent": intent,
            "scheduleAt": schedule_iso if intent != "draft" else None,
            "title": title,
            "bodyLen": len(body),
            "tags": tags,
            "videoPath": str(video_path),
            "durationSec": round(dur, 1),
            "coverV": str(cover_v) if cover_v else None,
            "coverH": str(cover_h) if cover_h else None,
            "projectId": pid,
            "creditsBefore": billing_before,
        }
        if args.dry_run:
            print(json.dumps({"dryRun": True, "ready": True, "plan": target_preview}, ensure_ascii=False, indent=2))
            return 0

        # 5. 正式推送素材与封面到 ChatCut 工程（skipTranscription=true，0 积分）
        run_db("update", "pub", args.publish_id, "备注=ChatCut 上传素材中", "--by", "AI")
        vid_res = cc.call("push_asset", {"projectId": pid, "filePath": str(video_path), "skipTranscription": True}, timeout=180.0)
        vid_asset_id = extract_asset_id(vid_res)
        if not vid_asset_id:
            print(f"push_asset 推送视频未返回 assetId：{vid_res}", file=sys.stderr)
            return 21

        cover_id = None
        vcover_id = None
        if prov == "douyin":
            # 抖音支持 coverAssetId(4:3横) + verticalCoverAssetId(3:4竖)
            main_cov = cover_h or cover_v
            if main_cov:
                cover_id = extract_asset_id(cc.call("push_asset", {"projectId": pid, "filePath": str(main_cov)}, timeout=60.0))
            if cover_h and cover_v and cover_id:
                vcover_id = extract_asset_id(cc.call("push_asset", {"projectId": pid, "filePath": str(cover_v)}, timeout=60.0))
        elif prov == "bilibili":
            main_cov = cover_h or cover_v
            if main_cov:
                cover_id = extract_asset_id(cc.call("push_asset", {"projectId": pid, "filePath": str(main_cov)}, timeout=60.0))
        else:
            main_cov = cover_v or cover_h
            if main_cov:
                cover_id = extract_asset_id(cc.call("push_asset", {"projectId": pid, "filePath": str(main_cov)}, timeout=60.0))

        target: dict = {
            "platform": prov,
            "localAccountId": acct["localAccountId"],
            "title": title,
            "body": body,
            "allowDuplicate": False,
        }
        if tags:
            target["tags"] = tags
        if cover_id:
            target["coverAssetId"] = cover_id
        if vcover_id:
            target["verticalCoverAssetId"] = vcover_id
        if schedule_iso and intent != "draft":
            target["scheduleAt"] = schedule_iso
        if prov == "bilibili":
            cats = spec.get("categoryOptions") or []
            target["category"] = "人工智能" if "人工智能" in cats else ("知识" if "知识" in cats else (cats[0] if cats else "知识"))
            decls = spec.get("contentDeclarationOptions") or []
            if "个人观点，仅供参考" in decls:
                target["contentDeclaration"] = "个人观点，仅供参考"
            elif "内容无需标注" in decls:
                target["contentDeclaration"] = "内容无需标注"
            # 预先过滤 B 站实测频繁拒收的标签，减少 tag_rejected 导致的 awaiting_user 中断
            if target.get("tags"):
                bili_bad = {"AI产品经理", "知识分享"}
                cleaned = [tg for tg in target["tags"] if tg not in bili_bad]
                if cleaned:
                    target["tags"] = cleaned

        # 6. Prepare（先确保 ChatCut Desktop 打开目标工程窗口，自动清理旧僵尸排队批次，再做查重 + 参数校验）
        run_db("update", "pub", args.publish_id, "备注=ChatCut 打开工程并校验表单中", "--by", "AI")
        cc.call("target_project", {"projectId": pid, "openWindow": True}, timeout=60.0)
        time.sleep(1.5)
        try:
            st_pre = cc.call("assisted_publish", {"action": "get_status", "projectId": pid}, timeout=30.0)
            for ob in (st_pre.get("batches") or []):
                oaid = ob.get("approvalId")
                ots = ob.get("targets") or []
                if oaid and ots and all(t.get("state") == "approved" and t.get("stage") == "queued" for t in ots):
                    cc.call("assisted_publish", {"action": "cancel", "projectId": pid, "approvalId": oaid}, timeout=20.0)
        except Exception:
            pass
        prep_args = {
            "action": "prepare",
            "projectId": pid,
            "videoAssetId": vid_asset_id,
            "intent": intent,
            "targets": [target],
        }
        try:
            prep = cc.call("assisted_publish", prep_args, timeout=120.0)
        except RuntimeError as e:
            if "DESKTOP_WINDOW_REQUIRED" in str(e):
                cc.call("target_project", {"projectId": pid, "openWindow": True}, timeout=60.0)
                time.sleep(3.0)
                prep = cc.call("assisted_publish", prep_args, timeout=120.0)
            else:
                raise
        prep_str = json.dumps(prep, ensure_ascii=False)
        if "duplicate" in prep_str.lower() and not prep.get("approvalId"):
            print(f"查重命中（严禁重传）：{prep_str[:600]}", file=sys.stderr)
            return 20
        approval_id = prep.get("approvalId")
        if not approval_id:
            print(f"prepare 未返回 approvalId（未提交）：{prep_str[:800]}", file=sys.stderr)
            return 21

        def poll_until_terminal(ap_id: str, req_id: str | None, dl: float) -> tuple[dict | None, dict]:
            t_hit = None
            last_st = {}
            TERMINAL_STATES = {"scheduled", "published", "succeeded", "completed", "draft", "draft_saved", "awaiting_user", "handoff_ready", "failed", "error", "cancelled", "needs_login", "duplicate"}
            while time.time() < dl:
                q_args = {"action": "get_status", "projectId": pid}
                if req_id:
                    q_args["requestId"] = req_id
                else:
                    q_args["approvalId"] = ap_id
                st = cc.call("assisted_publish", q_args, timeout=60.0)
                last_st = st
                _, tgt = find_target_status(st, ap_id, req_id)
                if tgt:
                    t_hit = tgt
                    if str(tgt.get("state") or "").lower() in TERMINAL_STATES:
                        break
                time.sleep(5)
            return t_hit, last_st

        # 7. Start 并精准按 approvalId/requestId 轮询 get_status（含自动自愈，尽量免人工介入）
        timeout_sec = int(cfg.get("发布单条超时分钟", 20)) * 60
        run_db("update", "pub", args.publish_id, f"备注=ChatCut 执行发布中({intent})", "--by", "AI")

        def _start_publish(ap_id: str) -> dict:
            return cc.call("assisted_publish", {"action": "start", "projectId": pid, "approvalId": ap_id}, timeout=120.0)

        try:
            started = _start_publish(approval_id)
        except RuntimeError as e:
            err_s = str(e)
            if "allowDuplicate" not in err_s and "submission receipt" not in err_s.lower():
                raise
            # 用户已在工作台确认后台无稿后重试：允许同导出再次提交
            run_db("update", "pub", args.publish_id, "备注=ChatCut 检测到历史提交回执,allowDuplicate 重试", "--by", "AI")
            try:
                cc.call("assisted_publish", {"action": "cancel", "projectId": pid, "approvalId": approval_id}, timeout=45.0)
            except Exception:
                pass
            dup_target = dict(target)
            dup_target["allowDuplicate"] = True
            dup_prep = cc.call("assisted_publish", {
                "action": "prepare",
                "projectId": pid,
                "videoAssetId": vid_asset_id,
                "intent": intent,
                "targets": [dup_target],
            }, timeout=120.0)
            approval_id = dup_prep.get("approvalId") or approval_id
            if not dup_prep.get("approvalId"):
                print(f"allowDuplicate prepare 未返回 approvalId：{json.dumps(dup_prep, ensure_ascii=False)[:800]}", file=sys.stderr)
                run_db("set", "pub", args.publish_id, "需人工", "--by", "AI", "--note", f"查重/回执冲突且无法重试：{err_s[:240]}")
                return 20
            started = _start_publish(approval_id)
        request_id = None
        for t_res in (started.get("targets") or started.get("requests") or []):
            if isinstance(t_res, dict) and t_res.get("requestId"):
                request_id = t_res["requestId"]
                break

        deadline = time.time() + timeout_sec
        final_target, final_status = poll_until_terminal(approval_id, request_id, deadline)
        cur_state = str((final_target or {}).get("state") or "").lower()

        # 自愈策略 A：定时已设好但仅因可选确认项(publish_manual/tag_rejected/content_declaration_manual)停在 awaiting_user -> 自动 publish_draft(ignoreChecklist=True)
        if intent == "publish" and cur_state in ("awaiting_user", "handoff_ready") and final_target:
            completed_steps = set(final_target.get("completedSteps") or [])
            step_issue_ids = {str(si.get("stepId") or "") for si in (final_target.get("stepIssues") or []) if isinstance(si, dict)}
            checklist_set = set(final_target.get("checklist") or [])
            sched_ok = ("schedule" in completed_steps) and ("schedule" not in step_issue_ids)
            req_cur = final_target.get("requestId") or request_id
            if sched_ok and req_cur and not (checklist_set & {"login_required", "captcha", "verification"}):
                run_db("update", "pub", args.publish_id, "备注=ChatCut 自动确认发布(忽略可选提示)", "--by", "AI")
                try:
                    pd = cc.call("assisted_publish", {"action": "publish_draft", "projectId": pid, "requestId": req_cur, "ignoreChecklist": True}, timeout=90.0)
                    new_ap = pd.get("approvalId") or approval_id
                    new_req = pd.get("requestId") or req_cur
                    final_target, final_status = poll_until_terminal(new_ap, new_req, min(deadline + 180, time.time() + 420))
                    cur_state = str((final_target or {}).get("state") or "").lower()
                except Exception as e:
                    print(f"publish_draft 自动自愈失败，尝试下一兜底：{e}", file=sys.stderr)

            # 自愈策略 B：平台原生定时控件失败(schedule_manual) -> 取消旧批次，自动降级用 ChatCut 本地定时 desktopPublishAt（绝不立即发）
            if cur_state in ("awaiting_user", "handoff_ready", "failed") and ("schedule_manual" in checklist_set or "schedule" in step_issue_ids) and schedule_iso:
                run_db("update", "pub", args.publish_id, "备注=平台原生定时失败,自动切ChatCut本地定时(desktopPublishAt)", "--by", "AI")
                try:
                    cc.call("assisted_publish", {"action": "cancel", "projectId": pid, "approvalId": approval_id}, timeout=45.0)
                except Exception:
                    pass
                fb_target = dict(target)
                fb_target.pop("scheduleAt", None)
                if final_target and final_target.get("rejectedTags") and fb_target.get("tags"):
                    rej = set(final_target["rejectedTags"])
                    fb_target["tags"] = [tg for tg in fb_target["tags"] if tg not in rej]
                try:
                    fb_prep = cc.call("assisted_publish", {
                        "action": "prepare",
                        "projectId": pid,
                        "videoAssetId": vid_asset_id,
                        "intent": "publish",
                        "desktopPublishAt": schedule_iso,
                        "targets": [fb_target],
                    }, timeout=120.0)
                    fb_ap = fb_prep.get("approvalId")
                    if fb_ap:
                        fb_st = cc.call("assisted_publish", {"action": "start", "projectId": pid, "approvalId": fb_ap}, timeout=120.0)
                        fb_req = next((x.get("requestId") for x in (fb_st.get("targets") or fb_st.get("requests") or []) if isinstance(x, dict) and x.get("requestId")), None)
                        if str(fb_st.get("status") or "").upper() == "SCHEDULED" or fb_st.get("scheduledTask"):
                            final_status = fb_st
                            final_target = (fb_st.get("targets") or [{}])[0] if isinstance(fb_st.get("targets"), list) and fb_st.get("targets") else {"state": "desktop_scheduled"}
                            final_target = {**final_target, "state": "desktop_scheduled"}
                            cur_state = "desktop_scheduled"
                        else:
                            final_target, final_status = poll_until_terminal(fb_ap, fb_req, time.time() + 180)
                            cur_state = str((final_target or {}).get("state") or "").lower()
                except Exception as e:
                    print(f"desktopPublishAt 兜底失败：{e}", file=sys.stderr)

            # 自愈策略 C：仅标签拒收导致未过 -> 自动剔除拒收标签并重试一次
            elif cur_state in ("awaiting_user", "handoff_ready", "failed") and final_target and final_target.get("rejectedTags") and target.get("tags"):
                rej = set(final_target["rejectedTags"])
                clean_tags = [tg for tg in target["tags"] if tg not in rej]
                if clean_tags != target["tags"]:
                    run_db("update", "pub", args.publish_id, f"备注=自动剔除拒收标签({','.join(rej)})后重试", "--by", "AI")
                    try:
                        cc.call("assisted_publish", {"action": "cancel", "projectId": pid, "approvalId": approval_id}, timeout=45.0)
                    except Exception:
                        pass
                    fb_target = dict(target)
                    if clean_tags:
                        fb_target["tags"] = clean_tags
                    else:
                        fb_target.pop("tags", None)
                    try:
                        fb_prep = cc.call("assisted_publish", {
                            "action": "prepare",
                            "projectId": pid,
                            "videoAssetId": vid_asset_id,
                            "intent": intent,
                            "targets": [fb_target],
                        }, timeout=120.0)
                        fb_ap = fb_prep.get("approvalId")
                        if fb_ap:
                            fb_st = cc.call("assisted_publish", {"action": "start", "projectId": pid, "approvalId": fb_ap}, timeout=120.0)
                            fb_req = next((x.get("requestId") for x in (fb_st.get("targets") or fb_st.get("requests") or []) if isinstance(x, dict) and x.get("requestId")), None)
                            final_target, final_status = poll_until_terminal(fb_ap, fb_req, time.time() + 300)
                            cur_state = str((final_target or {}).get("state") or "").lower()
                    except Exception as e:
                        print(f"剔除标签重试失败：{e}", file=sys.stderr)

        billing_after = get_credits(cc)
        if billing_before is not None and billing_after is not None and billing_after < billing_before:
            print(f"⚠️ 积分红线告警：发布前 {billing_before} -> 发布后 {billing_after}！请立即核查！", file=sys.stderr)

    cur_state = str((final_target or {}).get("state") or "").lower()
    issue_txt = format_target_issue(final_target or {})
    final_txt = json.dumps(final_target or final_status, ensure_ascii=False)

    if cur_state == "duplicate":
        print(f"查重命中：{final_txt[:500]}", file=sys.stderr)
        return 20
    if cur_state in ("needs_login", "signed_out"):
        run_db("set", "pub", args.publish_id, "需人工", "--by", "AI", "--note", f"{plat}在 ChatCut 登录失效，请扫码")
        print(f"平台登录失效：{final_txt[:500]}", file=sys.stderr)
        return 10
    if cur_state in ("scheduled", "desktop_scheduled", "published", "succeeded", "completed") and intent == "publish":
        actual_sched = (final_target or {}).get("platformScheduledAtLocal") or schedule_iso
        mmdd = sched_dt.strftime("%m-%d %H:%M") if sched_dt else ""
        run_db("checked", args.publish_id, f"ChatCut assisted_publish 已定时 {mmdd} ({cur_state})")
        if actual_sched:
            run_db("update", "pub", args.publish_id, f"发布时间={actual_sched}", "--by", "AI")
        run_db("set", "pub", args.publish_id, "已定时", "--by", "AI", "--note", f"ChatCut 定时 {mmdd};链接待发布后回填")
        print(f"✅ ChatCut 定时发布成功：{args.publish_id} ({mmdd})")
        return 0
    if cur_state in ("draft", "draft_saved") and intent == "draft":
        run_db("set", "pub", args.publish_id, "需人工", "--by", "AI", "--note", "ChatCut 仅草稿模式:已存草稿,请人工核对并提交")
        print(f"✅ ChatCut 已存草稿：{args.publish_id}")
        return 0
    if cur_state in ("awaiting_user", "handoff_ready"):
        note = f"ChatCut 已填好表单等待人工确认({issue_txt or '请在 ChatCut 工作台核对后点击发布'})"
        run_db("set", "pub", args.publish_id, "需人工", "--by", "AI", "--note", note)
        print(f"⚠️ {note}", file=sys.stderr)
        return 0 if intent == "handoff" else 21
    if cur_state in ("failed", "error", "cancelled"):
        note = f"ChatCut 发布失败({issue_txt or cur_state})"
        run_db("set", "pub", args.publish_id, "需人工", "--by", "AI", "--note", note)
        print(f"❌ {note}", file=sys.stderr)
        return 21

    # start 后仍处于 queued/running 超时未达终态：一律按铁律标半成功（退出码 30），严禁重传！
    run_db("set", "pub", args.publish_id, "半成功", "--by", "AI", "--note", f"ChatCut 提交后超时未达终态(当前 {cur_state or '未知'}),严禁重传,请先核对 ChatCut/平台后台")
    print(f"⚠️ 状态未明，已按铁律标「半成功」（禁止重传）：{final_txt[:600]}", file=sys.stderr)
    return 30


def _cc_main(argv=None):
    ap = argparse.ArgumentParser(description="ChatCut 连接器发布与数据同步桥接")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="查看国内 5 平台在 ChatCut 的连接状态与定时窗口")
    p_st.add_argument("--json", action="store_true")

    p_aud = sub.add_parser("audit", help="只读对账：列出 ChatCut 所有 assisted_publish 真实状态并与 sop.db 比对")
    p_aud.add_argument("--json", action="store_true")

    p_conn = sub.add_parser("connect", help="在 ChatCut Desktop 唤起某平台的本地扫码登录窗")
    p_conn.add_argument("platform", help="抖音 / B站 / 视频号 / 小红书 / 快手")

    p_sync = sub.add_parser("sync-metrics", help="通过 ChatCut 拉取已发布作品链接与数据指标，经 db.py 写入 sop.db")
    p_sync.add_argument("--refresh", action="store_true", help="触发国内已连接账号的实时同步（0 积分，带冷却保护）")
    p_sync.add_argument("--dry-run", action="store_true", help="只预览匹配与拟写入内容，不修改数据库")
    p_sync.add_argument("--max-pages", type=int, default=6, help="最多拉取分页数（每页 50 条）")
    p_sync.add_argument("--json", action="store_true")

    p_pub = sub.add_parser("publish", help="通过 ChatCut assisted_publish 单条定时发布")
    p_pub.add_argument("publish_id", help="例如 课-20261124-03@抖音")
    p_pub.add_argument("--mode", choices=("auto", "draft", "handoff"), help="覆盖配置.发布平台模式")
    p_pub.add_argument("--dry-run", action="store_true", help="只做全套校验并打印发布计划，不推送素材也不提交")

    args = ap.parse_args(argv)
    handlers = {
        "status": cmd_status,
        "audit": cmd_audit,
        "connect": cmd_connect,
        "sync-metrics": cmd_sync_metrics,
        "publish": cmd_publish,
    }
    sys.exit(handlers[args.cmd](args))





# ============================================================================
# 4. 素材整理与逐字稿工具 (intake / compact / segs)
# ============================================================================
QUIET_SECONDS = 600
DUR_TOLERANCE = 1.0

NAME_PATTERNS = [
    re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})[_\- T]?(\d{2})(\d{2})(\d{2})(?!\d)"),
    re.compile(r"(?<!\d)(20\d{2})-(\d{2})-(\d{2})[ _T-](\d{2})[-:.](\d{2})[-:.](\d{2})"),
    re.compile(r"(?<!\d)(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})(?!\d)"),
]


def _mt_load_cfg():
    p = ROOT / "配置.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _mt_folder(key, default):
    p = Path(os.path.expanduser(load_cfg().get(key, default)))
    return p if p.is_absolute() else ROOT / p


def remux_consistent(src_info, out_info):
    if src_info["video"] != out_info["video"] or src_info["audio"] != out_info["audio"]:
        return False, f"轨道不一致:源 {src_info} → 新 {out_info}"
    if src_info["duration"] <= 0:
        if out_info["duration"] <= 0:
            return False, f"源无时长元数据且转封装后仍无时长:源 {src_info} → 新 {out_info}"
        return True, f"源无时长元数据,已跳过时长比对(新时长 {out_info['duration']:.1f}s)"
    if abs(src_info["duration"] - out_info["duration"]) > DUR_TOLERANCE:
        return False, f"转封装后轨道或时长不一致:源 {src_info} → 新 {out_info}"
    return True, ""


def _mt__mt_probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:format_tags=creation_time:stream=index,codec_type,channels",
         "-of", "json", str(path)],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        raise RuntimeError("ffprobe 读不了这个文件: " + out.stderr.strip()[:200])
    d = json.loads(out.stdout)
    st = d.get("streams", [])
    return {
        "duration": float(d.get("format", {}).get("duration") or 0),
        "creation_time": (d.get("format", {}).get("tags") or {}).get("creation_time"),
        "video": sum(1 for s in st if s["codec_type"] == "video"),
        "audio": [s.get("channels") for s in st if s["codec_type"] == "audio"],
    }


def start_time(p, info):
    for i, pat in enumerate(NAME_PATTERNS):
        m = pat.search(p.stem)
        if not m:
            continue
        g = list(map(int, m.groups())) + [0, 0, 0]
        try:
            return datetime(*g[:6]), "文件名" if i < 2 else "文件名(只有日期)"
        except ValueError:
            pass
    ct = info.get("creation_time")
    if ct:
        try:
            t = datetime.fromisoformat(ct.replace("Z", "+00:00"))
            if t.year > 2000:
                return t.astimezone().replace(tzinfo=None), "视频内创建时间"
        except ValueError:
            pass
    mt = datetime.fromtimestamp(p.stat().st_mtime)
    return mt - timedelta(seconds=info.get("duration", 0)), "文件修改时间(不太可靠)"


def busy(p):
    if time.time() - p.stat().st_mtime < QUIET_SECONDS:
        return "10 分钟内仍有写入,可能还在录制"
    lsof = shutil.which("lsof") or ("/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else None)
    if not lsof:
        return None
    r = subprocess.run([lsof, "--", str(p)], capture_output=True, text=True)
    if r.returncode == 0 and r.stdout.strip():
        return "被程序占用,可能还在录制或复制"
    return None


def _cmd_intake(args):
    inbox = folder("待加工目录", "资源/内容/待加工")
    work = folder("工作区目录", "资源/内容/工作区")
    done = inbox / "已处理"

    if args.run:
        if not args.source_id or not args.files:
            sys.exit("--run 需要 --source-id 和至少一个文件名")
        sid = args.source_id
        if not re.fullmatch(r"[^\s/]+-\d{8}(-\d+)?", sid):
            sys.exit(f"素材 ID 格式不对:{sid}(应类似 课-20261124 或 直-20261124-2)")
        dst = work / sid / "转录文件"
        done_sid = done / sid
        bad = 0
        for n in args.files:
            src = inbox / Path(n).name
            if not src.is_file():
                print(f"  [失败] {n}:待加工文件夹里没有这个文件")
                bad += 1
                continue
            why = busy(src)
            if why:
                print(f"  [跳过] {n}:{why}")
                continue
            ext = src.suffix.lower()
            final_raw = done_sid / src.name
            final_mp4 = dst / (src.stem + (".mp4" if ext == ".mkv" else src.suffix))
            if final_raw.exists() or final_mp4.exists() or final_mp4.is_symlink():
                print(f"  [跳过] {n}:目标已存在,未覆盖")
                continue
            dst.mkdir(parents=True, exist_ok=True)
            done_sid.mkdir(parents=True, exist_ok=True)
            try:
                if ext == ".mkv":
                    tmp = dst / f".{src.stem}.partial.mp4"
                    tmp.unlink(missing_ok=True)
                    r = subprocess.run(
                        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(src), "-map", "0:v", "-map", "0:a?",
                         "-c", "copy", "-f", "mp4", str(tmp)],
                        capture_output=True, text=True,
                    )
                    if r.returncode != 0:
                        tmp.unlink(missing_ok=True)
                        raise RuntimeError("无损转封装失败(可能含 mp4 不支持的轨道),需要用户决定: " + r.stderr.strip()[:300])
                    ok, detail = remux_consistent(_mt_probe(src), _mt_probe(tmp))
                    if not ok:
                        tmp.unlink(missing_ok=True)
                        raise RuntimeError(detail)
                    os.rename(tmp, final_mp4)
                    os.rename(src, final_raw)
                    note = f"（{detail}）" if detail else ""
                    print(f"  [完成] {n}:已转成 {final_mp4.relative_to(ROOT)},原片在 {final_raw.relative_to(ROOT)}{note}")
                else:
                    os.rename(src, final_raw)
                    os.symlink(os.path.relpath(final_raw, dst), final_mp4)
                    print(f"  [完成] {n}:原片在 {final_raw.relative_to(ROOT)},已在 {final_mp4.relative_to(ROOT)} 建链接")
            except Exception as e:
                bad += 1
                print(f"  [失败] {n}:{e}")
        sys.exit(1 if bad else 0)

    items = []
    if inbox.is_dir():
        for p in sorted(inbox.iterdir()):
            if not p.is_file() or p.name.startswith(".") or p.suffix.lower() not in VIDEO_EXT:
                continue
            it = {"文件": p.name, "大小GB": round(p.stat().st_size / 1e9, 2)}
            why = busy(p)
            if why:
                it.update(状态="跳过", 原因=why)
                items.append(it)
                continue
            try:
                info = _mt_probe(p)
            except RuntimeError as e:
                it.update(状态="跳过", 原因=str(e))
                items.append(it)
                continue
            st, basis = start_time(p, info)
            it.update(状态="可处理", 时长分钟=round(info["duration"] / 60, 1), 开始=st.strftime("%Y-%m-%d %H:%M"),
                      日期=st.strftime("%Y-%m-%d"), 时间依据=basis, 视频轨=info["video"], 音轨=len(info["audio"]))
            if st.hour < 6:
                it["提醒"] = "开始于凌晨,可能属于前一天,请确认"
            items.append(it)

    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=1))
        return
    print(f"待加工文件夹: {inbox}")
    if not items:
        print("(没有待处理的录像)")
        return
    ok = [i for i in items if i["状态"] == "可处理"]
    days = {}
    for i in ok:
        days.setdefault(i["日期"], []).append(i)
    for d, lst in sorted(days.items()):
        print(f"\n【{d}】{len(lst)} 个文件(同一天的文件,如果是同一场分段录制,请归到同一个素材)")
        for i in sorted(lst, key=lambda x: x["开始"]):
            note = f"  ⚠ {i['提醒']}" if i.get("提醒") else ""
            print(f"  - {i['文件']}  {i['大小GB']} GB  {i['时长分钟']} 分钟  开始 {i['开始']}(依据:{i['时间依据']}){note}")
    sk = [i for i in items if i["状态"] == "跳过"]
    if sk:
        print(f"\n【跳过 {len(sk)} 个】")
        for i in sk:
            print(f"  - {i['文件']}:{i['原因']}")
    print("\n(仅计划,未改动任何文件。)")


def _cmd_compact(args):
    def ts(t):
        t = int(t)
        return f"{t//3600:01d}:{t%3600//60:02d}:{t%60:02d}"

    for f in args.files:
        d = json.loads(Path(f).read_text(encoding="utf-8"))
        segs = d["segments"]
        name = Path(f).stem
        out, gaps, buf = [f"##### FILE {name}"], [], []
        bstart, prev_end = None, 0
        for s in segs:
            if s["start"] - prev_end > 60:
                gaps.append((ts(prev_end), ts(s["start"])))
            prev_end = s["end"]
            if bstart is None:
                bstart = s["start"]
            buf.append(s["text"].strip())
            if s["end"] - bstart > 20:
                out.append(f"[{ts(bstart)}] " + " ".join(buf))
                buf, bstart = [], None
        if buf:
            out.append(f"[{ts(bstart)}] " + " ".join(buf))
        out.append(f"##### 静默>60s 区间: {gaps}")
        Path(f).with_suffix(".compact.txt").write_text("\n".join(out), encoding="utf-8")
        print(name, len(segs), "segs", "gaps:", len(gaps), gaps[:15])


def _cmd_segs(args):
    def hms(t):
        return f"{int(t)//3600}:{int(t)%3600//60:02d}:{t%60:05.2f}"

    def sec(s):
        p = [float(x) for x in s.split(":")]
        return p[0] * 3600 + p[1] * 60 + p[2]

    d = json.loads(Path(args.transcript).read_text(encoding="utf-8"))
    for rng in args.ranges:
        a, b = [sec(x) for x in rng.split("-")]
        print(f"=== {rng}")
        for s in d["segments"]:
            if s["end"] >= a - 8 and s["start"] <= b + 8:
                print(f"{hms(s['start'])}-{hms(s['end'])} {s['text']}")




# ============================================================================
# 5. 封面工具 (covers)
# ============================================================================
STYLES = {
    "a_矢量": "矢量扁平插画风格，干净色块、少渐变",
    "b_3D": "3D 立体渲染风格，有体积光与金属/塑料质感",
    "c_极简": "极简几何风格，大色块与简单几何形",
}


def _load_prompt_template(style_mode="text"):
    raw = TEMPLATES["cover_prompt.md"]
    m = re.search(rf"<!--\s*MODE:{re.escape(style_mode)}\s*-->(.*?)(?=<!--\s*MODE:|\Z)", raw, re.S)
    return m.group(1).strip() if m else raw.strip()


def _parse_cover_text(text: str):
    lines = [ln.strip() for ln in text.strip().split("\n") if ln.strip()]
    if len(lines) < 2:
        raise SystemExit(f"封面字需两行: {text!r}")

    def line_parts(ln: str):
        m = re.search(r"【([^】]+)】", ln)
        key = m.group(1) if m else ""
        plain = re.sub(r"【([^】]+)】", r"\1", ln)
        return plain, key

    line1, _ = line_parts(lines[0])
    line2, key2 = line_parts(lines[1])
    return line1, line2, key2 or ""


def _cmd_cover_prompt(argv):
    if len(argv) < 4:
        sys.exit("用法: covers.py prompt <vertical|horizontal> <封面字> <道具> <输出提示词路径> [候选名a_矢量|b_3D|c_极简] [竖版png路径]")
    mode, cover_text, prop, out_path = argv[0:4]
    line1, line2, key = _parse_cover_text(cover_text)
    cfg = json.loads((ROOT / "配置.json").read_text(encoding="utf-8"))
    tpl_mode = "person" if "人物" in str(cfg.get("封面风格", "")) else "text"
    template = _load_prompt_template(tpl_mode)
    ref_note = (
        "全局风格参考（只学排版层次、配色、光感，不抄题材）：深色底、超粗白字+金黄钩子词、"
        "电影感纵深与可读描边，见 标准/学习/封面风格.md。"
    )
    extra = argv[4:]
    if mode == "vertical":
        name = extra[0]
        out_png = Path(extra[1]).resolve()
        work_png = Path(out_path).parent / f"{name}.png"
        graphic_style = STYLES[name.replace(".png", "")]
        sizes = (
            f"1. 生成竖版封面一张，精确像素尺寸 1080×1440（3:4）。\n"
            f"2. 必须保存到当前工作目录（路径一字不差）：{work_png.resolve()}\n"
            f"   （完成后由人工挪到候选目录 {out_png}，不要写入候选目录。）\n"
        )
    elif mode == "horizontal":
        vert = Path(extra[0]).resolve()
        out_png = Path(out_path).parent / "4x3.png"
        sizes = (
            f"1. 生成横版封面一张，精确像素尺寸 1440×1080（4:3）。\n"
            f"2. 必须以附带的竖版参考图 {vert.name} 为「同一套设计」：同一图形意象、同一配色与字体风格，"
            f"重新排版为文字在画面左侧、主体图形在右侧。\n"
            f"3. 必须保存到：{out_png.resolve()}\n"
        )
        graphic_style = STYLES.get(vert.stem, "与竖版参考图完全一致")
        req = Path(vert).parents[1] / "要求.md"
        if req.is_file() and "出横版" in req.read_text(encoding="utf-8"):
            last = [ln for ln in req.read_text(encoding="utf-8").splitlines() if ln.strip()][-1]
            ref_note += f" 用户备注（出横版）：{last}"
    else:
        sys.exit(f"未知模式: {mode}")

    prompt = (
        template.replace("{SIZES}", sizes)
        .replace("{GRAPHIC_STYLE}", graphic_style)
        .replace("{PROP}", prop)
        .replace("{LINE1}", line1)
        .replace("{LINE2}", line2)
        .replace("{KEY}", key)
        .replace("{REF_NOTE}", ref_note)
    )
    if "{REF_NOTE}" not in template:
        lines = prompt.split("\n", 1)
        prompt = lines[0] + "\n\n" + ref_note + "\n\n" + (lines[1] if len(lines) > 1 else "")
    Path(out_path).write_text(prompt, encoding="utf-8")
    print(out_path)


def _cmd_cover_gen(argv):
    if len(argv) < 2:
        sys.exit("用法: covers.py gen <工作目录> <提示词文件> [参考图1 参考图2 ...]")
    work, prompt_file, refs = Path(argv[0]), Path(argv[1]), argv[2:]
    if not work.is_dir():
        sys.exit(f"工作目录不存在: {work}")
    if not prompt_file.is_file():
        sys.exit(f"提示词文件不存在: {prompt_file}")
    env = dict(os.environ)
    extra_path = [
        str(Path.home() / "Library/Application Support/OpenBot/provider-runtimes/codex/darwin-arm64/0.174.0/bin"),
        str(Path.home() / ".local/bin"),
        "/opt/homebrew/bin",
    ]
    env["PATH"] = os.pathsep.join(extra_path + [env.get("PATH", "")])
    proxy = env.get("COVER_PROXY") or json.loads((ROOT / "配置.json").read_text(encoding="utf-8")).get("代理", "")
    if proxy:
        env["HTTPS_PROXY"] = env["HTTP_PROXY"] = env["ALL_PROXY"] = proxy
    cmd = ["codex", "exec", "--skip-git-repo-check", "-C", str(work), "--sandbox", "workspace-write"]
    for r in refs:
        cmd += ["-i", r]
    with open(prompt_file, "rb") as fh:
        r = subprocess.run(cmd, stdin=fh, env=env)
    sys.exit(r.returncode)


def _cmd_cover_fallback(argv):
    if len(argv) < 1:
        sys.exit("用法: uv run --with pillow python3 框架/程序/脚本/covers.py fallback <copy.json>")
    from PIL import Image, ImageDraw, ImageFont, ImageFilter

    GOLD = (245, 190, 72)
    GOLD_BRIGHT = (254, 232, 148)
    CRIMSON = (220, 38, 38)
    CYAN = (56, 189, 248)
    WHITE = (255, 255, 255)
    INK = (18, 20, 26)
    PAPER = (246, 243, 236)
    BG_TOP, BG_BOT = (8, 11, 18), (18, 23, 36)
    FONT_BOLD = [("/System/Library/Fonts/PingFang.ttc", 8), ("/System/Library/Fonts/PingFang.ttc", 6),
                 ("/System/Library/Fonts/Hiragino Sans GB.ttc", 2), ("/System/Library/Fonts/STHeiti Medium.ttc", 0)]
    FONT_REG = [("/System/Library/Fonts/PingFang.ttc", 2), ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0),
                ("/System/Library/Fonts/STHeiti Light.ttc", 0)]
    RATIO_SIZES = {"3:4": (1080, 1440), "4:3": (1440, 1080), "9:16": (1080, 1920), "16:9": (1920, 1080)}

    def font(size, bold=True):
        for p, idx in (FONT_BOLD if bold else FONT_REG):
            if os.path.exists(p):
                try:
                    return ImageFont.truetype(p, size, index=idx)
                except Exception:
                    pass
        return ImageFont.load_default()

    def gradient(w, h, top=BG_TOP, bot=BG_BOT):
        im = Image.new("RGB", (w, h))
        d = ImageDraw.Draw(im)
        for y in range(h):
            t = y / max(1, h - 1)
            d.line([(0, y), (w, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
        return im

    def add_radial_glow(canvas, cx, cy, radius, rgb, max_alpha=95):
        w, h = canvas.size
        glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow)
        for i in range(18, 0, -1):
            r = int(radius * i / 18)
            a = int(max_alpha * ((1 - i / 18) ** 1.6))
            if a > 0:
                gd.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(*rgb, a))
        glow = glow.filter(ImageFilter.GaussianBlur(max(12, radius // 10)))
        canvas.paste(glow, (0, 0), glow)

    def segments(line, normal=WHITE, accent=GOLD):
        return [(p[1:-1], accent, True) if p.startswith("【") else (p, normal, False)
                for p in re.split(r"(【[^】]*】)", line) if p]

    def line_width(d, line, f):
        return sum(d.textlength(t, font=f) for t, _, _ in segments(line))

    def draw_title(canvas, lines, box, start_size, align="center", normal=WHITE, accent=GOLD, pill_accent=None, shadow_alpha=175):
        d = ImageDraw.Draw(canvas)
        x0, y0, x1, y1 = box
        s = start_size
        while s > 34 and max(line_width(d, l, font(s)) for l in lines) > (x1 - x0):
            s -= 4
        while s > 34 and int(s * 1.28) * len(lines) > (y1 - y0):
            s -= 4
        f, lh = font(s), int(s * 1.28)
        y_start = y0 + max(0, (y1 - y0 - lh * len(lines)) // 2)
        if shadow_alpha > 0:
            shadow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
            sd = ImageDraw.Draw(shadow)
            y = y_start
            for ln in lines:
                cx = x0 + ((x1 - x0 - line_width(d, ln, f)) / 2 if align == "center" else 0)
                for t, _, _ in segments(ln, normal, accent):
                    sd.text((cx + 3, y + 6), t, font=f, fill=(0, 0, 0, shadow_alpha))
                    cx += d.textlength(t, font=f)
                y += lh
            canvas.paste(shadow.filter(ImageFilter.GaussianBlur(10)), (0, 0), shadow.filter(ImageFilter.GaussianBlur(10)))
        y, d = y_start, ImageDraw.Draw(canvas)
        for ln in lines:
            x = x0 + ((x1 - x0 - line_width(d, ln, f)) / 2 if align == "center" else 0)
            for t, c, is_acc in segments(ln, normal, accent):
                tw = d.textlength(t, font=f)
                if is_acc and pill_accent:
                    pad_x, pad_y = int(s * 0.14), int(s * 0.08)
                    x += int(s * 0.1)
                    d.rounded_rectangle((x - pad_x // 2, y - pad_y, x + tw + pad_x // 2, y + int(s * 1.12) + pad_y),
                                        radius=max(10, s // 9), fill=pill_accent)
                    d.text((x, y), t, font=f, fill=WHITE, stroke_width=max(1, s // 56), stroke_fill=WHITE)
                    x += tw + int(s * 0.12)
                else:
                    d.text((x, y), t, font=f, fill=c, stroke_width=max(1, s // 56), stroke_fill=c)
                    x += tw
            y += lh

    def sub(canvas, xy_center_y, text, x0, x1, size=28, fill=(170, 175, 190)):
        if not text:
            return
        d = ImageDraw.Draw(canvas)
        f = font(size, False)
        spaced = " ".join(text) if len(text) <= 16 else text
        d.text((x0 + (x1 - x0 - d.textlength(spaced, font=f)) / 2, xy_center_y), spaced, font=f, fill=fill)

    def hairline(canvas, y, x0, x1, color=GOLD, bg=BG_BOT):
        d = ImageDraw.Draw(canvas)
        mid, span = (x0 + x1) / 2, max(1, (x1 - x0) / 2)
        for x in range(int(x0), int(x1)):
            a = max(0.0, 1 - abs(x - mid) / span)
            col = tuple(int(color[i] * a + bg[i] * (1 - a)) for i in range(3))
            d.point((x, y), fill=col)
            d.point((x, y + 1), fill=col)

    def photo_fit(img, w, h):
        r = max(w / img.width, h / img.height)
        im = img.resize((int(img.width * r + 1), int(img.height * r + 1)), Image.LANCZOS)
        l, t = (im.width - w) // 2, (im.height - h) // 2
        return im.crop((l, t, l + w, t + h))

    def render_style_a(w, h, lines):
        c = gradient(w, h, (7, 9, 15), (16, 20, 32))
        add_radial_glow(c, int(w * 0.5), int(h * 0.25), int(w * 0.62), GOLD, 80)
        add_radial_glow(c, int(w * 0.5), int(h * 0.78), int(w * 0.5), CYAN, 42)
        d = ImageDraw.Draw(c)
        pad = int(w * 0.055)
        d.rounded_rectangle((pad, pad, w - pad, h - pad), radius=34, outline=(56, 62, 82), width=2)
        d.rounded_rectangle((int(w * 0.36), pad + 42, int(w * 0.64), pad + 50), radius=4, fill=GOLD)
        draw_title(c, lines, (int(w * 0.08), int(h * 0.14), int(w * 0.92), int(h * 0.52)), int(w * 0.145), normal=WHITE, accent=GOLD_BRIGHT)
        hairline(c, int(h * 0.56), int(w * 0.14), int(w * 0.86), color=GOLD, bg=(12, 16, 26))
        cx, cy, R = w // 2, int(h * 0.76), int(min(w, h) * 0.185)
        d = ImageDraw.Draw(c)
        for rr, col, wd in ((R + 46, (38, 46, 66), 2), (R + 22, (74, 64, 42), 2), (R, GOLD, 5)):
            d.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), outline=col, width=wd)
        for k in range(12):
            a = k * math.pi / 6
            r1 = R - (24 if k % 3 == 0 else 14)
            d.line((cx + math.sin(a) * r1, cy - math.cos(a) * r1, cx + math.sin(a) * (R - 4), cy - math.cos(a) * (R - 4)), fill=GOLD, width=4)
        d.polygon(((cx, cy - int(R * 0.72)), (cx - int(R * 0.2), cy + int(R * 0.08)), (cx, cy - int(R * 0.04))), fill=GOLD_BRIGHT)
        d.polygon(((cx, cy - int(R * 0.72)), (cx + int(R * 0.2), cy + int(R * 0.08)), (cx, cy - int(R * 0.04))), fill=WHITE)
        d.polygon(((cx, cy + int(R * 0.72)), (cx - int(R * 0.2), cy + int(R * 0.08)), (cx, cy - int(R * 0.04)), (cx + int(R * 0.2), cy + int(R * 0.08))), fill=(82, 92, 114))
        d.ellipse((cx - 10, cy - 10, cx + 10, cy + 10), fill=GOLD)
        return c

    def render_style_b(w, h, lines):
        c = gradient(w, h, PAPER, (236, 231, 221))
        d = ImageDraw.Draw(c)
        d.rectangle((0, 0, w, 24), fill=CRIMSON)
        pad = int(w * 0.075)
        d.rectangle((pad, int(h * 0.11), pad + 128, int(h * 0.11) + 14), fill=CRIMSON)
        draw_title(c, lines, (pad, int(h * 0.16), w - pad, int(h * 0.58)), int(w * 0.145),
                   align="left", normal=INK, accent=CRIMSON, pill_accent=CRIMSON, shadow_alpha=0)
        d.rectangle((pad, int(h * 0.62), w - pad, int(h * 0.62) + 5), fill=INK)
        by, bh, bw = int(h * 0.68), int(h * 0.23), w - 2 * pad
        d.rounded_rectangle((pad, by, pad + int(bw * 0.56), by + bh), radius=24, fill=INK)
        ax0, ay0, ax1, ay1 = pad + 48, by + bh - 54, pad + int(bw * 0.56) - 56, by + 54
        d.line((ax0, ay0, ax1, ay1), fill=GOLD, width=14)
        d.polygon(((ax1, ay1), (ax1 - 54, ay1 + 4), (ax1 - 8, ay1 + 54)), fill=GOLD)
        rx0 = pad + int(bw * 0.61)
        d.rounded_rectangle((rx0, by, w - pad, by + bh), radius=24, outline=INK, width=5)
        rcx, rcy, rr = (rx0 + w - pad) // 2, by + bh // 2, int(min(bh, w - pad - rx0) * 0.34)
        d.ellipse((rcx - rr, rcy - rr, rcx + rr, rcy + rr), fill=CRIMSON)
        d.ellipse((rcx - rr // 2, rcy - rr // 2, rcx + rr // 2, rcy + rr // 2), fill=PAPER)
        return c

    def render_style_c(w, h, lines):
        c = gradient(w, h, (10, 16, 40), (26, 12, 48))
        add_radial_glow(c, int(w * 0.25), int(h * 0.22), int(w * 0.55), CYAN, 110)
        add_radial_glow(c, int(w * 0.8), int(h * 0.76), int(w * 0.58), (139, 92, 246), 115)
        pad = int(w * 0.075)
        glass = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ImageDraw.Draw(glass).rounded_rectangle((pad, int(h * 0.15), w - pad, int(h * 0.85)),
                                                radius=42, fill=(14, 19, 36, 175), outline=(56, 189, 248, 130), width=4)
        c.paste(glass, (0, 0), glass)
        draw_title(c, lines, (pad + 36, int(h * 0.22), w - pad - 36, int(h * 0.68)), int(w * 0.14), normal=WHITE, accent=CYAN, shadow_alpha=180)
        return c

    path = argv[0]
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    base = os.path.dirname(path)
    if data.get("mode") == "candidates":
        w, h = RATIO_SIZES.get(data.get("ratio", "3:4"), (1080, 1440))
        out = os.path.join(base, "..", "候选")
        os.makedirs(out, exist_ok=True)
        progress = os.path.join(base, "..", "进度.txt")
        lines = [ln.strip() for ln in str(data["cover_title"]).split("\n") if ln.strip()]
        specs = [("a_黑金电影", lambda: render_style_a(w, h, lines)),
                 ("b_瑞士亮白", lambda: render_style_b(w, h, lines)),
                 ("c_赛博玻璃", lambda: render_style_c(w, h, lines))]
        states = [n + " 等待制作" for n, _ in specs]
        for i, (name, fn) in enumerate(specs):
            target = os.path.join(out, name + ".png")
            states[i] = name + " 制作中"
            Path(progress).write_text("\n".join(states), encoding="utf-8")
            fn().save(target)
            states[i] = name + " 完成"
            Path(progress).write_text("\n".join(states), encoding="utf-8")
            print(target)
        return

    outdir = os.path.join(base, "covers")
    os.makedirs(outdir, exist_ok=True)
    for it in data["items"]:
        frame = Image.open(it["cover_frame"]).convert("RGB")
        lines = it["cover_title"].split("\n")
        res = {}
        c = gradient(1080, 1920)
        c.paste(photo_fit(frame, 1080, 668), (0, 420))
        hairline(c, 418, 40, 1040); hairline(c, 1088, 40, 1040)
        draw_title(c, lines, (64, 1130, 1016, 1480), 116)
        sub(c, 1500, it.get("cover_sub", ""), 0, 1080)
        p = f"{outdir}/{it['id']}_9x16.jpg"; c.save(p, quality=92); res["9x16"] = p
        c = gradient(1080, 1440)
        draw_title(c, lines, (64, 160, 1016, 520), 124)
        sub(c, 536, it.get("cover_sub", ""), 0, 1080, 26)
        c.paste(photo_fit(frame, 1080, 800), (0, 640))
        hairline(c, 638, 40, 1040)
        p = f"{outdir}/{it['id']}_3x4.jpg"; c.save(p, quality=92); res["3x4"] = p
        c = gradient(1920, 1080)
        c.paste(photo_fit(frame, 1080, 1080), (0, 0))
        fade = Image.new("L", (300, 1080))
        for x in range(300):
            ImageDraw.Draw(fade).line([(x, 0), (x, 1080)], fill=int(255 * x / 299))
        c.paste(gradient(300, 1080), (780, 0), fade)
        draw_title(c, lines, (1060, 290, 1860, 780), 126)
        sub(c, 800, it.get("cover_sub", ""), 1080, 1860, 26)
        p = f"{outdir}/{it['id']}_16x9.jpg"; c.save(p, quality=92); res["16x9"] = p
        it["covers"] = res
        print(it["id"], "ok")
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")





# ============================================================================
# 统一 CLI 入口
# ============================================================================
def _media_cli(cmd, argv):
    ap = argparse.ArgumentParser(prog=f"sop.py {cmd}")
    if cmd == "intake":
        ap.add_argument("files", nargs="*")
        ap.add_argument("--run", action="store_true")
        ap.add_argument("--source-id")
        ap.add_argument("--json", action="store_true")
        _cmd_intake(ap.parse_args(argv))
    elif cmd == "compact":
        ap.add_argument("files", nargs="+")
        _cmd_compact(ap.parse_args(argv))
    elif cmd == "segs":
        ap.add_argument("transcript")
        ap.add_argument("ranges", nargs="+")
        _cmd_segs(ap.parse_args(argv))


def _covers_cli(argv):
    if not argv or argv[0] not in ("prompt", "gen", "fallback"):
        sys.exit("用法: python3 框架/sop.py covers {prompt|gen|fallback} ...")
    {"prompt": _cmd_cover_prompt, "gen": _cmd_cover_gen, "fallback": _cmd_cover_fallback}[argv[0]](argv[1:])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    rest = sys.argv[2:]
    if cmd == "watch":
        _watch_main(rest)
    elif cmd == "chatcut":
        raise SystemExit(_cc_main(rest))
    elif cmd in ("intake", "compact", "segs"):
        _media_cli(cmd, rest)
    elif cmd == "covers":
        _covers_cli(rest)
    elif cmd == "transcribe":
        _transcribe_main(rest)
    elif cmd == "run-ai":
        _run_ai_main(rest)
    elif cmd == "export-templates":
        _export_templates_main(rest)
    elif cmd == "check":
        _check_main(rest)
    elif cmd == "verify":
        _verify_main(rest)
    elif cmd == "autorun":
        _autorun_main(rest)
    else:
        _db_main()
