#!/usr/bin/env python3
"""本地网页工作台:看待办、看复盘、挑切片、看片、选封面、授权发布、看数据。

用法(在项目根目录):
  python3 3-工具/工作台/server.py            启动并自动打开浏览器(端口取 配置.工作台端口,默认 8765)
  python3 3-工具/工作台/server.py --port 9000 --no-open
  python3 3-工具/工作台/server.py --bind 0.0.0.0 --no-open  # 局域网(必须先设密码)

同一台电脑上有两份项目时(比如一份开发、一份正式),在其中一份的 配置.json 里改 "工作台端口",
并写一句 "环境提醒"(例如"开发环境"):工作台顶部会一直显示这句红字,标题也会带上它,免得点错。
配置.json 不进 GitHub,这两项只影响本机这一份。

安全:
  - 默认只监听本机 127.0.0.1。配置「工作台局域网」为 true 或传 --bind 0.0.0.0 时对局域网开放。
  - 局域网模式必须有 HTTP Basic 密码(钥匙串 video-clip-sop/workbench-password,或环境变量)。
  - 只读项目文件夹里的文件;写操作只走 3-工具/db.py(状态规则、人工关卡、留痕都由它把关)。
  - 工作台里点的按钮,一律记为 --by 人工,备注"工作台"。
只用 Python 标准库。
"""
import argparse, base64, hashlib, json, mimetypes, os, re, secrets, shutil, signal, socket, sqlite3, subprocess, sys, threading, time, webbrowser
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote, quote

os.environ["PATH"] = os.pathsep.join([str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", os.environ.get("PATH", "")])

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DBPY = ROOT / "3-工具" / "db.py"
sys.path.insert(0, str(ROOT / "3-工具"))
import db  # noqa: E402

IMG_EXT = {".png", ".jpg", ".jpeg", ".webp"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv"}
SEC = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2}(?:\.\d+)?)$")

# 运行时由 main() 填:密码、允许的 Host、是否局域网
WB_PASSWORD = None
WB_ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
WB_LAN = False
AUTH_REALM = "SOP-Workbench"  # HTTP 头必须是 latin-1,不能用中文
KEYCHAIN_SERVICE = "video-clip-sop"
KEYCHAIN_ACCOUNT = "workbench-password"


def load_cfg():
    p = ROOT / "配置.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def lan_ips():
    """本机非回环 IPv4,给局域网 Host / Origin 白名单用。"""
    out = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127."):
                out.add(ip)
    except Exception:
        pass
    # 兜底:连 UDP 探默认出口地址(不真正发包)
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            out.add(ip)
    except Exception:
        pass
    return out


def load_password():
    """密码不入库。优先级:环境变量 → 密码文件 → macOS 钥匙串。"""
    env = (os.environ.get("VIDEO_CLIP_SOP_WORKBENCH_PASSWORD") or "").strip()
    if env:
        return env
    fpath = (os.environ.get("VIDEO_CLIP_SOP_WORKBENCH_PASSWORD_FILE") or "").strip()
    if fpath:
        try:
            return Path(fpath).expanduser().read_text(encoding="utf-8").strip()
        except Exception:
            return None
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0:
            return (r.stdout or "").strip() or None
    except Exception:
        pass
    return None


def is_private_host(host):
    if not host:
        return False
    if host in ("127.0.0.1", "localhost"):
        return True
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)\.(\d+)$", host)
    if not m:
        return False
    a, b = int(m[1]), int(m[2])
    if a == 10:
        return True
    if a == 172 and 16 <= b <= 31:
        return True
    if a == 192 and b == 168:
        return True
    return False


# ---------------- 读 ----------------
def rows(c, sql, *a):
    return [dict(r) for r in c.execute(sql, a)]


def rel(p):
    """项目内路径 → 相对路径字符串;项目外或不存在返回 None。"""
    if not p:
        return None
    q = Path(os.path.expanduser(p))
    q = q if q.is_absolute() else ROOT / q
    try:
        q.resolve().relative_to(ROOT.resolve())
    except ValueError:
        try:
            q.relative_to(ROOT)          # 链接本身在项目内也行(指向 待加工/已处理)
        except ValueError:
            return None
    return str(q.relative_to(ROOT)) if q.exists() else None


def secs(t):
    m = SEC.match(t or "")
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else None


def source_files(sid):
    d = ROOT / "工作区" / sid
    out = {"视频": [], "文档": []}
    if (d / "转录文件").is_dir():
        out["视频"] = sorted(str(p.relative_to(ROOT)) for p in (d / "转录文件").iterdir() if p.suffix.lower() in VIDEO_EXT)
    if (d / "复盘").is_dir():
        out["文档"] = sorted(str(p.relative_to(ROOT)) for p in (d / "复盘").glob("*.md"))
    return out


SRC_IN_NOTE = re.compile(r"来源文件[:\uff1a]\s*(.+?)(?:\.(?:json|mp4|mov|m4v|mkv|srt|txt)\b|[;\uff1b,\uff0c\u3001\uff09)\n]|$)")


def preview_file(k):
    """片段出自哪个视频:先看 来源文件 字段,老数据再从 理由 里找"来源文件:..."(文件名可能带空格)。
    一场只有一段录像时直接用它;有多段却对不上时不猜,返回原因。"""
    files = source_files(k["source_id"])["视频"]
    if not files:
        return None, "找不到这场录像的视频文件(工作区/" + k["source_id"] + "/转录文件/)"
    want = (k.get("来源文件") or "").strip()
    if not want:
        m = SRC_IN_NOTE.search(k.get("理由") or "")
        want = m[1].strip() if m else ""
    want = Path(want).stem if want else ""
    if want:
        hit = [f for f in files if Path(f).stem == want] or [f for f in files if want in Path(f).stem]
        if len(hit) == 1:
            return hit[0], None
    if len(files) == 1:
        return files[0], None
    return None, (f"这场有 {len(files)} 段录像,对不上片段出自哪一段" + (f"(记录里写的是「{want}」)" if want else "(记录里没写来源文件)"))


def cover_candidates(folder):
    if not folder:
        return []
    d = ROOT / folder / "封面" / "候选"
    if not d.is_dir():
        return []
    return sorted(str(p.relative_to(ROOT)) for p in d.iterdir() if p.suffix.lower() in IMG_EXT)


def clip_videos(folder, primary_rel):
    """列出该成片文件夹里所有可播放成片(含主成片与 Remotion 动效版等变体)。"""
    out, seen = [], set()
    if primary_rel:
        seen.add(primary_rel)
        lbl = "Remotion 动效版" if "remotion" in primary_rel.lower() else "主成片"
        out.append({"名称": lbl, "路径": primary_rel, "默认": True})
    if folder:
        d = ROOT / os.path.expanduser(folder)
        try:
            d.resolve().relative_to(ROOT.resolve())
        except ValueError:
            d = None
        if d and d.is_dir():
            for p in sorted(d.iterdir()):
                if not p.is_file() or p.name.startswith(".") or p.suffix.lower() not in VIDEO_EXT:
                    continue
                rp = rel(str(p))
                if not rp or rp in seen:
                    continue
                seen.add(rp)
                lbl = "Remotion 动效版" if "remotion" in p.name.lower() else p.stem[-18:]
                out.append({"名称": lbl, "路径": rp, "默认": False})
    return out


def _cover_dir(folder, sub):
    if not folder:
        return None
    d = ROOT / os.path.expanduser(folder) / "封面" / sub
    try:
        d.resolve().relative_to(ROOT.resolve())
    except ValueError:
        return None
    return d


def cover_refs(folder):
    d = _cover_dir(folder, "参考")
    return sorted(str(p.relative_to(ROOT)) for p in d.iterdir() if p.suffix.lower() in IMG_EXT) if d and d.is_dir() else []


def cover_notes(folder):
    d = _cover_dir(folder, "")
    f = d / "要求.md" if d else None
    return f.read_text()[-2000:] if f and f.exists() else ""


def cover_progress(folder):
    d = _cover_dir(folder, "")
    f = d / "进度.txt" if d else None
    if not f or not f.exists() or time.time() - f.stat().st_mtime > 3 * 3600:
        return []
    return [l.strip() for l in f.read_text(errors="ignore").splitlines() if l.strip()][:6]


def cover_rounds(folder):
    d = _cover_dir(folder, "历史")
    return len([p for p in d.iterdir() if p.is_dir()]) if d and d.is_dir() else 0


FOLDERS = [  # (键, 显示名, 相对路径, 说明)
    ("待加工", "待加工", "待加工", "把要处理的长录像放这里(课程、直播、访谈都行),AI 会自动整理"),
    ("成片", "成片", "成片", "剪好的视频:每条一个文件夹,里面有视频、字幕、文案、封面"),
    ("参考封面", "参考封面", "参考/封面", "放你喜欢的封面截图,AI 会学它的风格"),
    ("参考视频", "参考视频", "参考/视频风格", "放你喜欢的短视频,AI 会学它的节奏和包装"),
    ("学习", "学习", "学习", "AI 从参考里总结的风格档案,你确认后才生效"),
]


def folder_info():
    out = []
    for key, name, relp, note in FOLDERS:
        d = ROOT / relp
        items = [p for p in d.iterdir() if not p.name.startswith(".") and p.name != "README.md"] if d.is_dir() else []
        if key == "待加工":
            items = [p for p in items if p.is_file() and p.suffix.lower() in VIDEO_EXT]
        out.append({"键": key, "名称": name, "路径": str(d), "说明": note, "数量": len(items),
                    "示例": [p.name for p in sorted(items, key=lambda x: -x.stat().st_mtime)[:3]]})
    return out


def last_line(note):
    ls = [l for l in (note or "").splitlines() if l.strip()]
    return ls[-1] if ls else ""


def before_help(c, kind, oid):
    """'需人工'之前是什么状态(决定卡片留在哪一列、"重试"回到哪)。"""
    r = c.execute("select 旧值 from events where 对象=? and 对象ID=? and 新值='需人工' and 动作 in ('改状态','看片打回') "
                  "order by id desc limit 1", (kind, oid)).fetchone()
    return r[0] if r else None


def watch_state():
    try:
        st = json.loads((ROOT / "data" / ".watch_state.json").read_text())
    except Exception:
        return {}
    out = {}
    for stage, m in (st.get("失败时间") or {}).items():
        m = m if isinstance(m, dict) else {"*": m}
        for o, t in m.items():
            if time.time() - t < 3600:
                out.setdefault(o, {})["冷却"] = {"环节": stage, "重试时间": time.strftime("%H:%M", time.localtime(t + 3600))}
    for o, r in (st.get("最近结果") or {}).items():
        out.setdefault(o, {})["最近结果"] = {**r, "时间": time.strftime("%m-%d %H:%M", time.localtime(r.get("时间", 0)))}
    return out


_PROBE_CACHE = {}


def _probe_video(p):
    """快速读取视频时长与分辨率并做内存缓存,供工作台卡片显示封面与规格。"""
    try:
        st = p.stat()
    except OSError:
        return {"时长秒": 0, "分辨率": ""}
    key = (str(p), st.st_size, int(st.st_mtime))
    if key in _PROBE_CACHE:
        return _PROBE_CACHE[key]
    meta = {"时长秒": 0, "分辨率": ""}
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-show_entries", "stream=codec_type,width,height", "-of", "json", str(p)],
            capture_output=True, text=True, timeout=8
        )
        if r.returncode == 0:
            d = json.loads(r.stdout or "{}")
            dur = float((d.get("format") or {}).get("duration") or 0)
            v = next((s for s in (d.get("streams") or []) if s.get("codec_type") == "video"), {})
            w, h = v.get("width"), v.get("height")
            meta = {"时长秒": round(dur), "分辨率": f"{w}×{h}" if w and h else ""}
    except Exception:
        pass
    _PROBE_CACHE[key] = meta
    return meta


def inbox_files():
    """待加工根目录里还没整理的录像:录制/拷贝中、排队、整理中,附带缩略图与视频规格。"""
    inbox = db.folder("待加工目录", "待加工")
    lock = ROOT / "data" / ".watch.lock"
    busy = []
    if lock.exists():
        try:
            info = json.loads(lock.read_text().splitlines()[1])
            if info.get("环节") == "0-整理":
                busy = info.get("对象", [])
        except (IndexError, ValueError):
            pass
    out = []
    if inbox.is_dir():
        for f in sorted(inbox.iterdir()):
            if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in VIDEO_EXT:
                st = f.stat()
                age = time.time() - st.st_mtime
                rel_p = rel(str(f)) or f"待加工/{f.name}"
                meta = _probe_video(f)
                dur = meta["时长秒"]
                at = round(min(3.0, max(0.5, dur * 0.08)), 1) if dur > 1 else 0
                out.append({
                    "文件": f.name,
                    "路径": rel_p,
                    "大小MB": round(st.st_size / 1e6, 1) if st.st_size < 10_000_000 else round(st.st_size / 1e6),
                    "时长秒": dur,
                    "分辨率": meta["分辨率"],
                    "缩略图": f"/thumb?path={quote(rel_p)}&at={at}",
                    "状态": "整理中" if f.name in busy else ("还在写入" if age < 600 else "排队"),
                    "可开始秒": max(0, int(600 - age)),
                })
    return out


def compute_next_slots(c, pubs):
    """按 配置.发布排期 预估每条未定发布时间的草稿/待发布记录的下一次定时槽位('YYYY-MM-DD HH:MM')。"""
    s = db.CFG.get("发布排期") or {"时间点": ["10:00", "12:00"], "最少提前小时": 2, "最多天数": 14}
    times = s.get("时间点") or ["10:00", "12:00"]
    min_h = int(s.get("最少提前小时", 2))
    max_d = int(s.get("最多天数", 14))
    t = datetime.now(db.TZ)
    earliest, latest = t + timedelta(hours=min_h), t + timedelta(days=max_d)
    taken = {}
    for p in pubs:
        if p.get("状态") in ("已定时", "已发布") and p.get("发布时间"):
            pt = db.parse_t(p["发布时间"])
            if pt:
                taken.setdefault(p["平台"], set()).add(pt.strftime("%Y-%m-%d %H:%M"))
    est = {}
    ordered = sorted(
        [p for p in pubs if p.get("状态") in ("待发布", "草稿", "需人工")],
        key=lambda x: (0 if x.get("状态") == "待发布" else 1, x.get("更新时间") or "", x.get("publish_id") or "")
    )
    for p in ordered:
        pid, plat = p["publish_id"], p["平台"]
        pt = db.parse_t(p.get("发布时间"))
        if pt and earliest <= pt <= latest:
            k = pt.strftime("%Y-%m-%d %H:%M")
            est[pid] = k
            taken.setdefault(plat, set()).add(k)
            continue
        got = ""
        for day in range(max_d + 1):
            for hm in times:
                try:
                    h, m = map(int, str(hm).split(":"))
                except ValueError:
                    continue
                cand = (t + timedelta(days=day)).replace(hour=h, minute=m, second=0, microsecond=0)
                k = cand.strftime("%Y-%m-%d %H:%M")
                if earliest <= cand <= latest and k not in taken.get(plat, set()):
                    got = k
                    break
            if got:
                break
        if got:
            est[pid] = got
            taken.setdefault(plat, set()).add(got)
    return est


def state():
    c = db.conn()
    todo = db.pending(c)
    ws = watch_state()
    ov = db.overlaps(c)
    sources = rows(c, "select * from sources order by 日期 desc, source_id desc")
    for s in sources:
        s["文件"] = source_files(s["source_id"])
        v0 = (s["文件"]["视频"] or [None])[0]
        s["缩略图"] = f"/thumb?path={quote(v0)}&at=3" if v0 else None
        s["原因"] = last_line(s.get("备注"))
        s["之前"] = before_help(c, "source", s["source_id"]) if s["状态"] == "需人工" else None
        s["监测"] = ws.get(s["source_id"])
    clips = rows(c, "select * from clips order by source_id desc, clip_id")
    for k in clips:
        src, err = preview_file(k)
        s0 = secs(k["起始"])
        k["预览"] = {"文件": src, "起": s0, "止": secs(k["结束"]), "错误": err}
        k["成片"] = rel(k.get("成片文件"))
        k["成片版本"] = clip_videos(k.get("本地文件夹"), k["成片"])
        if k["成片"]:
            k["视频缩略图"] = f"/thumb?path={quote(k['成片'])}&at=2"
        elif src:
            k["视频缩略图"] = f"/thumb?path={quote(src)}&at={round((s0 or 0) + 2, 1)}"
        else:
            k["视频缩略图"] = None
        k["封面候选"] = cover_candidates(k.get("本地文件夹"))
        k["封面参考"] = cover_refs(k.get("本地文件夹"))
        k["封面要求"] = cover_notes(k.get("本地文件夹"))
        k["封面重做"] = cover_rounds(k.get("本地文件夹"))
        k["封面进度"] = cover_progress(k.get("本地文件夹"))
        k["重叠"] = ov.get(k["clip_id"], [])
        k["原因"] = last_line(k.get("备注"))
        k["之前"] = before_help(c, "clip", k["clip_id"]) if k["状态"] == "需人工" else None
        k["监测"] = ws.get(k["clip_id"])
    pubs = rows(c, "select * from publishes order by 更新时间 desc")
    met = {}
    for m in rows(c, "select * from metrics"):
        met.setdefault(m["publish_id"], {})[m["时间档"]] = m
    est_slots = compute_next_slots(c, pubs)
    acct_map = db.CFG.get("发布账号") or {}
    for p in pubs:
        p["封面竖文件"], p["封面横文件"] = rel(p.get("封面竖")), rel(p.get("封面横"))
        try:
            p["候选标题列表"] = json.loads(p.get("候选标题") or "[]")
        except ValueError:
            p["候选标题列表"] = []
        p["数据"] = met.get(p["publish_id"], {})
        p["后台链接"] = p.get("后台链接") or db.ADMIN_URL.get(p["平台"])
        p["登录链接"] = db.LOGIN_URL.get(p["平台"])
        p["原因"] = last_line(p.get("备注"))
        p["之前"] = before_help(c, "pub", p["publish_id"]) if p["状态"] == "需人工" else None
        p["监测"] = ws.get(p["publish_id"])
        p["预计排期"] = est_slots.get(p["publish_id"]) or ""
        p["目标账号"] = acct_map.get(p["平台"]) or ""
    events = rows(c, "select * from events order by id desc limit 30")
    groups = {}
    for dim in ("标题句式", "封面类型", "选题类型", "钩子类型"):
        groups[dim] = rows(c, f"select coalesce({dim},'未标注') 分组, count(*) 条数, round(avg(播放)) 平均播放, "
                              f"round(avg(完播率),4) 平均完播率, round(avg(涨粉),1) 平均涨粉 from v_performance "
                              f"where 时间档 in ('72h','7d') group by 1 order by 平均播放 desc")
    pref = prefs(c)
    busy = stuck_marks(c, sources, clips, pubs)
    c.close()
    return {"文件夹": folder_info(), "项目路径": str(ROOT), "待办": todo, "素材": sources, "切片": clips, "发布": pubs, "最近操作": events, "分组": groups,
            "收件": inbox_files(), "偏好": pref, "环境提醒": db.CFG.get("环境提醒") or "", "AI在做": sorted(busy),
            "配置": {k: db.CFG.get(k) for k in (
                "发布平台", "成片时长", "驱动AI", "剪辑工具", "动效包装", "发布账号", "发布浏览器",
                "自动执行", "封面图形风格", "发布排期", "AI代审", "重剪上限",
                "Claude模型", "Cursor模型", "Codex模型", "Pi模型")},
            "可选设置": settings_options(), "动效选项": motion_options(), "自动处理": auto_status()}


# ---------------- 我的偏好 ----------------
def prefs(c):
    try:
        ds = rows(c, "select * from decisions order by id desc limit 500")
    except sqlite3.OperationalError:
        ds = []
    gates = {}
    tags, good = {}, {}
    for d in ds:
        g = gates.setdefault(d["关卡"], {"次数": 0, "采纳": 0, "否定": 0, "批注": 0})
        g["次数"] += 1
        g["采纳"] += 1 if d["采纳"] else 0
        g["否定"] += 1 if d["否定"] else 0
        g["批注"] += 1 if (d["备注"] or "").strip() else 0
        bucket = good if d["采纳"] else tags      # 有采纳:标签说的是选中的好在哪;只有否定:标签是不要的原因
        for t in (d["标签"] or "").replace("\uff0c", ",").split(","):
            if t.strip():
                bucket.setdefault(d["关卡"], {}).setdefault(t.strip(), 0)
                bucket[d["关卡"]][t.strip()] += 1
    # 挑片段:按选题类型/钩子类型/优先级看你选中的比例(只算已经挑过的)
    pick = {}
    for dim in ("选题类型", "钩子类型", "优先级"):
        pick[dim] = rows(c, f"select coalesce({dim},'未标注') 分组, count(*) 条数, "
                            f"sum(case when 状态 not in ('候选','放弃') then 1 else 0 end) 选中 "
                            f"from clips where 状态!='候选' group by 1 order by 条数 desc")
    hi = rows(c, "select count(*) n, sum(case when 状态 not in ('候选','放弃') then 1 else 0 end) y from clips "
                 "where 状态!='候选' and 优先级='高'")[0]
    props = []
    for d in (ROOT / "学习" / "提案", ROOT / "data" / "数据复盘"):
        if d.is_dir():
            props += [str(p.relative_to(ROOT)) for p in sorted(d.glob("*.md"), key=lambda x: -x.stat().st_mtime)[:10]]
    return {"关卡": gates, "标签": tags, "优点": good, "挑片": pick, "高优先级": hi, "最近": ds[:30], "提案": props,
            "偏好文件": "学习/我的偏好.md" if (ROOT / "学习" / "我的偏好.md").exists() else None}


PREF_MARK = "<!-- 以下是你自己写的偏好:工作台不会覆盖,AI 会一起读 -->"


def write_pref_file():
    """短期偏好:把最近的采纳/否定例子写进 学习/我的偏好.md,下一次 AI 生成时照着来。不改标准。"""
    c = db.conn()
    try:
        ds = rows(c, "select * from decisions order by id desc limit 60")
    except sqlite3.OperationalError:
        ds = []
    title = {r["clip_id"]: r["标题"] for r in rows(c, "select clip_id,标题 from clips")}
    title.update({r["source_id"]: r["标题"] for r in rows(c, "select source_id,标题 from sources")})
    c.close()
    f = ROOT / "学习" / "我的偏好.md"
    f.parent.mkdir(exist_ok=True)
    mine = f.read_text().split(PREF_MARK, 1)[1] if f.exists() and PREF_MARK in f.read_text() else "\n(在这里写,例如:不想露脸的片段别选;标题别用感叹号)\n"
    name = lambda i: f"{i}《{title.get(i.split('@')[0], '')}》" if title.get(i.split("@")[0]) else i
    out = ["# 我的偏好(工作台自动整理,最近 60 次决定)", "",
           "> AI 做挑片段、剪辑、文案、封面前先读这份:照着用户最近的采纳/否定来。这里只是例子,不是标准;",
           "> 同一规律反复出现,才在「8-偏好复盘」里提标准修改提案,用户同意后才改 2-标准/。", ""]
    for g in db.GATE_NAMES:
        items = [d for d in ds if d["关卡"] == g][:15]
        if not items:
            continue
        out.append(f"## {g}")
        for d in items:
            bits = []
            if d["采纳"]:
                bits.append("✅ 采纳 " + "、".join(name(x) for x in d["采纳"].split("|")))
            if d["否定"]:
                bits.append("❌ 否定 " + "、".join(name(x) for x in d["否定"].split("|")))
            if d["标签"]:
                bits.append(("好在:" if d["采纳"] else "原因:") + d["标签"])
            if d["备注"]:
                bits.append("批注:" + d["备注"].replace("\n", " ")[:200])
            out.append(f"- {d['时间'][5:16].replace('T', ' ')} " + ";".join(bits))
        out.append("")
    f.write_text("\n".join(out) + "\n" + PREF_MARK + mine)


def decide(gate, oid, adopt="", reject="", tags="", note="", files=""):
    ok, out = run_db("decide", "--关卡", gate, "--对象", oid, "--采纳", adopt, "--否定", reject, "--标签", tags,
                     "--备注", note, "--附件", files, "--by", "人工")
    if ok:
        try:
            write_pref_file()
        except Exception:
            pass
    return ok


def clear_cooldown(ids):
    """用户在工作台处理过这些对象:解除冷却,并立刻强制跑一轮监测(不必干等 5 分钟间隔)。"""
    ids = [i for i in ids if i]
    if not ids:
        return
    f = ROOT / "data" / ".watch_clear.json"
    try:
        have = json.loads(f.read_text()).get("对象", [])
    except Exception:
        have = []
    f.write_text(json.dumps({"对象": sorted(set(have) | set(ids))}, ensure_ascii=False))
    # 人工确认后必须马上接 AI:强制绕过「今日次数/指纹相同」,并在当前任务结束后再踢
    kick(force=True, urgent=True)


_last_kick = [0.0]


def kick(force=False, urgent=False, manual=False):
    """自动处理开着时(或用户在工作台点'立即运行'时),马上跑一次检查(不用等下一个监测间隔)。

    force: 带 --force,忽略今日次数上限与「待办指纹相同」。
    urgent: 人工确认等场景;不受 30 秒节流;若此刻有任务在跑,等锁释放后再踢。
    manual: 工作台手动点击立即运行(带 --manual,不受 自动执行=false 限制)。
    """
    if not manual and (not db.CFG.get("自动执行") or os.environ.get("SOP_NO_KICK")):
        return False, "未满足自动触发条件"
    if not manual and not urgent and time.time() - _last_kick[0] < 30:
        return False, "未满足自动触发条件"
    log = ROOT / "data" / "运行日志" / "autorun.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    lock = ROOT / "data" / ".watch.lock"
    args = [sys.executable, str(ROOT / "3-工具" / "watch.py"), "--once"]
    if force:
        args.append("--force")
    if manual:
        args.append("--manual")

    if lock.exists():
        alive = time.time() - lock.stat().st_mtime < 4 * 3600
        if alive:
            try:
                m = re.search(r"pid=(\d+)", lock.read_text(errors="ignore"))
                if m:
                    os.kill(int(m.group(1)), 0)
            except ProcessLookupError:
                alive = False
                lock.unlink(missing_ok=True)
            except Exception:
                pass
        else:
            lock.unlink(missing_ok=True)
        if alive:
            if not urgent:
                return False, "当前已有 AI 任务正在运行中"
            # 当前 AI 还在干:后台等到锁消失再强制跑,避免人工确认后还要空等下一轮 5 分钟
            waiter = (
                "import pathlib,subprocess,sys,time\n"
                f"root=pathlib.Path({str(ROOT)!r})\n"
                "lock=root/'data'/'.watch.lock'\n"
                "for _ in range(7200):\n"  # 最多等 2 小时
                "  if not lock.exists(): break\n"
                "  time.sleep(2)\n"
                f"log=open(root/'data'/'运行日志'/'autorun.log','a')\n"
                f"subprocess.Popen({args!r},cwd=str(root),stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)\n"
            )
            _last_kick[0] = time.time()
            subprocess.Popen([sys.executable, "-c", waiter], cwd=ROOT, stdin=subprocess.DEVNULL, start_new_session=True)
            return True, "当前任务结束后将自动接续执行"

    _last_kick[0] = time.time()
    subprocess.Popen(args, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=open(log, "a"), stderr=subprocess.STDOUT, start_new_session=True)
    return True, "已启动本机 AI 执行下一步"


def run_now():
    """工作台点击'立即运行 AI':对刚放进待加工且未被程序占用的视频解除 10 分钟静默等待,并立刻拉起 watch.py --once --manual。"""
    inbox = db.folder("待加工目录", "待加工")
    lsof = shutil.which("lsof") or ("/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else None)
    if inbox.is_dir():
        for f in inbox.iterdir():
            if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in VIDEO_EXT:
                if time.time() - f.stat().st_mtime < 600:
                    in_use = False
                    if lsof:
                        r = subprocess.run([lsof, "--", str(f)], capture_output=True, text=True)
                        in_use = (r.returncode == 0 and bool(r.stdout.strip()))
                    if not in_use:
                        t = time.time() - 605
                        os.utime(f, (t, t))
    return kick(manual=True)


# ---------------- 写:只通过 db.py ----------------
CLIP_STATES = {"待剪", "放弃", "候选"}
PUB_STATES = {"待发布", "已废弃", "草稿"}
PUB_FIELDS = {"标题", "简介", "标签", "选用", "发布时间"}
ID_RE = re.compile(r"^[^\s/\\]{3,80}$")


def remove_inbox(a):
    """把误拖入待加工的视频移到 待加工/已移出/(遵守绝不删除原始录像红线)。"""
    name = Path(str(a.get("文件") or "")).name
    inbox = db.folder("待加工目录", "待加工")
    src = inbox / name
    if not name or not src.is_file() or src.suffix.lower() not in VIDEO_EXT:
        return False, "找不到该待加工视频"
    out_dir = inbox / "已移出"
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / f"{time.strftime('%m%d-%H%M%S')}_{name}"
    os.rename(src, dst)
    return True, f"已移出队列(原文件保留在 待加工/已移出/{dst.name})"


def paste_clipboard_video(a):
    """支持用户在访达 Command+C 复制视频文件后,在工作台直接 Command+V 秒级导入本地 待加工/ 目录。"""
    raw = str(a.get("路径") or "").strip()
    paths = []
    if raw:
        for line in raw.splitlines():
            p = line.strip().strip('"').strip("'")
            if p.startswith("file://"):
                p = unquote(urlparse(p).path)
            if p:
                paths.append(Path(os.path.expanduser(p)))
    else:
        # 从 macOS 剪贴板读取访达复制的文件 URL(支持单文件或多文件)
        script = (
            'try\n'
            '  set p to POSIX path of (the clipboard as «class furl»)\n'
            '  return p\n'
            'on error\n'
            '  try\n'
            '    return (the clipboard as text)\n'
            '  on error\n'
            '    return ""\n'
            '  end try\n'
            'end try'
        )
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=5)
        for line in (r.stdout or "").splitlines():
            p = line.strip().strip('"').strip("'")
            if p.startswith("file://"):
                p = unquote(urlparse(p).path)
            if p:
                paths.append(Path(os.path.expanduser(p)))
    valid = [p for p in paths if p.is_file() and p.suffix.lower() in VIDEO_EXT]
    if not valid:
        return False, "剪贴板里没有检测到 mp4 / mov / mkv / m4v 视频文件（请先在访达里复制视频文件再按 ⌘V）"
    inbox = db.folder("待加工目录", "待加工")
    inbox.mkdir(parents=True, exist_ok=True)
    added = []
    for src in valid:
        safe = re.sub(r"[^\w.\-\u4e00-\u9fff ]", "_", src.name).strip()
        dest = inbox / safe
        if dest.exists():
            dest = inbox / f"{dest.stem}_{time.strftime('%H%M%S')}{dest.suffix}"
        part = inbox / f".uploading_{dest.name}"
        try:
            shutil.copy2(src, part)
            os.rename(part, dest)
            t = time.time() - 605
            os.utime(dest, (t, t))
            added.append(dest.name)
        except Exception as e:
            part.unlink(missing_ok=True)
            return False, f"导入 {src.name} 失败:{e}"
    return True, f"已从剪贴板导入：{', '.join(added)}"


def run_db(*args):
    r = subprocess.run([sys.executable, "-I", str(DBPY), *args], cwd=ROOT, capture_output=True, text=True, timeout=60)
    out = (r.stdout + r.stderr).strip()
    return r.returncode == 0, out


def action(a):
    kind, oid = a.get("动作"), a.get("id", "")
    if kind == "打开":
        return open_path(a)
    if kind == "打开平台":
        return open_platform(a)
    if kind == "设置":
        return change_setting(a)
    if kind == "动效开关":
        return toggle_motion(a)
    if kind == "保存账号":
        return save_account(a)
    if kind == "终止任务":
        return abort_task()
    if kind == "代审":
        return set_gate(a)
    if kind == "自动处理":
        return set_auto(bool(a.get("开启")))
    if kind == "立即执行":
        return run_now()
    if kind == "移出待加工":
        return remove_inbox(a)
    if kind == "粘贴剪贴板视频":
        return paste_clipboard_video(a)
    if kind == "批量切片状态":
        a = {**a, "动作": "挑片段", "items": [{"id": i} for i in (a.get("ids") or [])]}
        kind = "挑片段"
    if kind == "挑片段":
        return pick_clips(a)
    if kind == "其余不剪":
        return rest_off(a)
    if kind in ("整场不剪", "重新复盘"):
        return source_action(kind, a)
    if kind == "整场改回":
        return restore({"对象": "source", "id": oid})
    if kind == "不做了":
        return ai_close(a)
    if kind == "改回":
        return restore(a)
    if kind == "成片不要了":
        return drop_cut(a)
    if kind == "恢复":
        return resume(a)
    if kind == "删除记录":
        return delete_record(a)
    if kind == "现在重试":
        ids = [i for i in (a.get("对象") or []) if ID_RE.match(i)]
        clear_cooldown(ids)
        return True, "已解除等待,下一次检查就会重试"
    if kind == "封面重做":
        return cover_redo(a)
    if kind == "保存自定义封面":
        return save_custom_cover(a)
    if kind == "上传参考":
        return upload_ref(a)
    if not ID_RE.match(oid):
        return False, "ID 不合法"
    note = "工作台:" + (a.get("备注") or "").strip()
    if kind == "切片状态":
        if a.get("状态") not in CLIP_STATES:
            return False, "不支持的状态"
        if a["状态"] in ("待剪", "放弃") and clip_state(oid) == "候选":
            return pick_clips({**a, "items": [{"id": oid, "剪辑要求": a.get("剪辑要求", "")}]})
        ok, out = run_db("set", "clip", oid, a["状态"], "--by", "人工", "--note", note)
        clear_cooldown([oid])
        return ok, out
    if kind == "看片":
        res = a.get("结论")
        if res not in ("通过", "打回"):
            return False, "结论只能是通过或打回"
        tags = [t for t in (a.get("标签") or []) if isinstance(t, str)][:10]
        reason = (("【" + "、".join(tags) + "】") if tags else "") + (a.get("原因") or "").strip()
        args = ["review", oid, res, "--by", "人工", "--reviewer", "工作台"]
        if reason:
            args += ["--reason", reason]
        ok, out = run_db(*args)
        if ok:
            decide("看片", oid, oid if res == "通过" else "", oid if res == "打回" else "", ",".join(tags), (a.get("原因") or "").strip())
            clear_cooldown([oid])
        return ok, out
    if kind == "发布状态":
        if a.get("状态") not in PUB_STATES:
            return False, "不支持的状态"
        tags, memo = tags_of(a), (a.get("批注") or "").strip()[:1000]
        if a["状态"] == "已废弃" and not (tags or memo):
            return False, "不发的话,点个原因或写一句为什么"
        ok, out = run_db("set", "pub", oid, a["状态"], "--by", "人工", "--note", note + reason_text(tags, memo))
        if ok and a["状态"] in ("待发布", "已废弃"):
            decide("确认发布", oid, oid if a["状态"] == "待发布" else "", oid if a["状态"] == "已废弃" else "",
                   ",".join(tags), ";".join(x for x in (memo, pub_edit_note(oid)) if x))
        if ok:
            clear_cooldown([oid])
        return ok, out
    if kind == "改文案":
        fields = dict(a.get("字段") or {})
        if "发布时间" in fields:
            raw_t = str(fields["发布时间"] or "").strip()
            if raw_t:
                norm_t = raw_t.replace(" ", "T")
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", norm_t):
                    norm_t += ":00+08:00"
                pt = db.parse_t(norm_t)
                if not pt:
                    return False, "定时发布时间格式不对（应为 YYYY-MM-DD HH:MM）"
                sched = db.CFG.get("发布排期") or {"最少提前小时": 2, "最多天数": 14}
                now_dt = datetime.now(db.TZ)
                if pt < now_dt + timedelta(hours=int(sched.get("最少提前小时", 2))):
                    return False, f"定时发布时间至少要提前 {sched.get('最少提前小时', 2)} 小时"
                if pt > now_dt + timedelta(days=int(sched.get("最多天数", 14))):
                    return False, f"定时发布时间不能超过 {sched.get('最多天数', 14)} 天"
                fields["发布时间"] = pt.strftime("%Y-%m-%dT%H:%M:00+08:00")
            else:
                fields["发布时间"] = ""
        pairs = [f"{k}={v}" for k, v in fields.items() if k in PUB_FIELDS]
        if not pairs:
            return False, "没有可改的字段"
        return run_db("update", "pub", oid, *pairs, "--by", "人工")
    if kind == "选封面":
        return pick_cover(a, oid)
    if kind == "打开":
        return open_path(a)
    return False, "未知动作"


def clip_state(cid):
    c = db.conn()
    r = c.execute("select 状态 from clips where clip_id=?", (cid,)).fetchone()
    c.close()
    return r[0] if r else None


def clip_row(cid):
    c = db.conn()
    r = c.execute("select * from clips where clip_id=?", (cid,)).fetchone()
    pubs = rows(c, "select * from publishes where clip_id=?", cid)
    c.close()
    return (dict(r) if r else None), pubs


def tags_of(a):
    return [t.strip() for t in (a.get("标签") or []) if isinstance(t, str) and t.strip()][:10]


def reason_text(tags, memo):
    return (("【" + "、".join(tags) + "】") if tags else "") + memo


def pick_clips(a):
    """挑片段:剪/不剪。剪的可带"给 AI 的剪辑要求"(教这一条怎么剪)和优点标签+批注(教以后多挑这类);
    不剪的带原因标签+批注。一次不剪好几条时,原因必填。每条都记一条挑选决策。"""
    st = a.get("状态")
    if st not in ("待剪", "放弃"):
        return False, "状态只能是待剪或放弃"
    items = [x for x in (a.get("items") or []) if isinstance(x, dict) and ID_RE.match(str(x.get("id", "")))]
    if not items:
        return False, "没有选中的片段"
    tags, memo = tags_of(a), (a.get("批注") or a.get("备注") or "").strip()[:1000]
    if st == "放弃" and len(items) > 1 and not (tags or memo):
        return False, "一次不剪好几条时,点个原因或写一句为什么"
    outs, ok = [], True
    for it in items:
        cid, req = it["id"], (it.get("剪辑要求") or "").strip()[:1000]
        if st == "待剪" and req:
            o, t = run_db("update", "clip", cid, f"剪辑要求={req}", "--by", "人工")
            ok &= o
            outs.append(t)
        why = reason_text(tags, memo)
        o, t = run_db("set", "clip", cid, st, "--by", "人工", "--note", "工作台:" + (";".join(
            x for x in (why and ("优点:" if st == "待剪" else "不剪:") + why, req and "剪辑要求:" + req) if x) or "挑选"))
        ok &= o
        outs.append(t)
        if o:
            decide("挑选", cid, cid if st == "待剪" else "", cid if st == "放弃" else "", ",".join(tags),
                   ";".join(x for x in (memo, req and "剪辑要求:" + req) if x))
    clear_cooldown([x["id"] for x in items])
    return ok, "\n".join(outs)


def rest_off(a):
    """这一场录像挑完了:没勾的候选都记为不剪,原因必填,以后分析偏好时能分清"不要"和"还没看"。"""
    sid = a.get("source_id", "")
    if not ID_RE.match(sid):
        return False, "素材 ID 不合法"
    tags, memo = tags_of(a), (a.get("批注") or "").strip()[:1000]
    if not (tags or memo):
        return False, "点个原因或写一句为什么剩下的都不剪"
    c = db.conn()
    ids = [r[0] for r in c.execute("select clip_id from clips where source_id=? and 状态='候选'", (sid,))]
    c.close()
    if not ids:
        return True, "这场录像没有剩下的候选"
    return pick_clips({"状态": "放弃", "items": [{"id": i} for i in ids], "标签": tags, "批注": memo or "挑完这场时剩下的"})


def source_action(kind, a):
    """整场录像:整场不剪(原因必填,剩下的候选一起不剪)/ 让 AI 重新复盘 / 从「不做了」改回。"""
    sid = a.get("id", "")
    if not ID_RE.match(sid):
        return False, "素材 ID 不合法"
    c = db.conn()
    r = c.execute("select 状态 from sources where source_id=?", (sid,)).fetchone()
    ks = rows(c, "select clip_id,状态 from clips where source_id=?", sid)
    c.close()
    if not r:
        return False, "找不到这场录像"
    tags, memo = tags_of(a), (a.get("批注") or "").strip()[:1000]
    why = reason_text(tags, memo)
    if kind == "整场不剪":
        if not why:
            return False, "整场不剪要写原因:点个原因或写一句为什么"
        busy = [k["clip_id"] for k in ks if k["状态"] not in ("候选", "放弃")]
        if busy:
            return False, f"这场已经有 {len(busy)} 条片段在剪或已剪好({'、'.join(busy[:3])}),不能整场不剪;请单条处理"
        cand = [k["clip_id"] for k in ks if k["状态"] == "候选"]
        if cand:
            ok, out = pick_clips({"状态": "放弃", "items": [{"id": i} for i in cand], "标签": tags, "批注": memo or "整场不剪"})
            if not ok:
                return ok, out
        ok, out = run_db("set", "source", sid, "已废弃", "--by", "人工", "--note", "工作台:整场不剪:" + why)
        if ok:
            decide("整场录像", sid, "", sid, ",".join(tags), memo)
        return ok, out
    if kind == "重新复盘":
        if ks:
            return False, "这场已经有片段了,重新复盘会重复挑;要重来请先在「不做了」里处理那些片段"
        ok, out = run_db("set", "source", sid, "已整理", "--by", "人工", "--note", "工作台:让 AI 重新复盘" + (":" + why if why else ""))
        if ok:
            decide("整场录像", sid, sid, "", ",".join(tags), "重新复盘" + (":" + memo if memo else ""))
            clear_cooldown([sid])
        return ok, out
    return False, "未知动作"


def drop_cut(a):
    """成片剪好了但不要了(看片时):不再重剪,原因必填。"""
    cid = a.get("id", "")
    if not ID_RE.match(cid):
        return False, "ID 不合法"
    tags, memo = tags_of(a), (a.get("批注") or "").strip()[:1000]
    if not (tags or memo):
        return False, "点个原因或写一句为什么这条不要了"
    ok, out = run_db("set", "clip", cid, "放弃", "--by", "人工", "--note", "工作台:成片不要了:" + reason_text(tags, memo))
    if ok:
        decide("看片", cid, "", cid, ",".join(tags), "成片不要了" + (":" + memo if memo else ""))
        clear_cooldown([cid])
    return ok, out


def lock_info():
    """AI 此刻在做的环节、对象、开始时间(data/.watch.lock);进程已经不在了就当没在做。"""
    lock = ROOT / "data" / ".watch.lock"
    if not lock.exists():
        return {}
    lines = lock.read_text(errors="ignore").splitlines()
    try:
        info = json.loads(lines[1]) if len(lines) > 1 else {}
    except ValueError:
        info = {}
    pid = info.get("pid") or (re.search(r"pid=(\d+)", lines[0] if lines else "") or [None, None])[1]
    if pid:
        try:
            os.kill(int(pid), 0)
        except (OSError, ValueError):
            return {}
    return info


CLOSE_GATE = {"AI 出问题": db.FAULT_GATE, "不想要了": "中途不做"}
CLOSABLE = {"source": {"待整理": "整理录像", "已整理": "转写复盘", "需人工": "出错待处理"},
            "clip": {"待剪": "剪辑", "剪辑中": "剪辑", "已通过": "写文案/做封面", "需人工": "出错待处理"}}


def ai_close(a):
    """AI 环节里手动关掉(不做了)。AI 正在做的不能关;原因必填,分两类:
    AI 出问题(记进「AI 故障」,不算口味)/ 不想要了(记进「中途不做」,算口味)。"""
    kind, oid, why_kind = a.get("对象"), a.get("id", ""), a.get("类别")
    if kind not in CLOSABLE or not ID_RE.match(oid):
        return False, "参数不对"
    gate = CLOSE_GATE.get(why_kind)
    if not gate:
        return False, "要说清是「AI 出问题」还是「不想要了」"
    tags, memo = tags_of(a), (a.get("批注") or "").strip()[:1000]
    if not (tags or memo):
        return False, "关掉要写原因:点个原因或写一句为什么"
    c = db.conn()
    table, key = ("sources", "source_id") if kind == "source" else ("clips", "clip_id")
    r = c.execute(f"select 状态 from {table} where {key}=?", (oid,)).fetchone()
    ks = rows(c, "select clip_id,状态 from clips where source_id=?", oid) if kind == "source" else []
    ps = rows(c, "select publish_id,平台,状态 from publishes where clip_id=?", oid) if kind == "clip" else []
    c.close()
    if not r:
        return False, "找不到记录"
    stage = CLOSABLE[kind].get(r[0])
    if not stage:
        return False, f"现在是「{r[0]}」,这一步不在 AI 手上,请用卡片上的按钮处理"
    busy = set(lock_info().get("对象") or [])
    if busy & ({oid} | {k["clip_id"] for k in ks} | {p["publish_id"] for p in ps}):
        return False, "AI 正在做这一条,现在关会和它写回的结果打架;等它做完或出错后再关"
    if any(k["状态"] not in ("候选", "放弃") for k in ks):
        return False, "这场已经有片段在剪或剪好了,请单条处理那些片段"
    live = [p["平台"] for p in ps if p["状态"] in ("待发布", "已定时", "已发布")]
    if live:
        return False, f"{'、'.join(live)} 已经授权或发出,要先撤回,才能整条关掉"
    note = f"工作台:不做了({why_kind}·{stage}):" + reason_text(tags, memo)
    for k in ks:
        if k["状态"] == "候选":
            run_db("set", "clip", k["clip_id"], "放弃", "--by", "人工", "--note", note)
    for p in ps:
        if p["状态"] in ("草稿", "需人工"):
            run_db("set", "pub", p["publish_id"], "已废弃", "--by", "人工", "--note", note)
    ok, out = run_db("set", kind, oid, "已废弃" if kind == "source" else "放弃", "--by", "人工", "--note", note)
    if ok:
        decide(gate, oid, "", oid, ",".join(tags), stage + (":" + memo if memo else ""))
        clear_cooldown([oid])
    return ok, out


RESTORE_TO = {"source": ("已废弃", {"待整理", "已整理", "已复盘"}, "已复盘"),
              "clip": ("放弃", {"候选", "待剪", "已剪辑", "已通过"}, "候选")}


def state_before(c, kind, oid, cur):
    """关掉(cur)之前在哪一步;中间隔着「需人工」就再往前找,「剪辑中」算回「待剪」。"""
    evs = c.execute("select 旧值,新值 from events where 对象=? and 对象ID=? and 动作 in ('改状态','看片打回') "
                    "order by id desc", (kind, oid)).fetchall()
    want = cur
    for old, new in evs:
        if new != want:
            continue
        if old == "需人工":
            want = "需人工"
            continue
        return "待剪" if old == "剪辑中" else old
    return None


def restore(a):
    """从「不做了」改回:回到关掉之前那一步。整条关掉时一起废弃的平台草稿也恢复。"""
    kind, oid = a.get("对象"), a.get("id", "")
    if kind not in RESTORE_TO or not ID_RE.match(oid):
        return False, "参数不对"
    off, ok_to, default = RESTORE_TO[kind]
    c = db.conn()
    table, key = ("sources", "source_id") if kind == "source" else ("clips", "clip_id")
    r = c.execute(f"select 状态 from {table} where {key}=?", (oid,)).fetchone()
    if not r or r[0] != off:
        c.close()
        return False, "这条不在「不做了」里"
    to = state_before(c, kind, oid, off)
    to = to if to in ok_to else default
    pubs = [x[0] for x in c.execute("select publish_id from publishes p where clip_id=? and 状态='已废弃' and exists "
                                    "(select 1 from events e where e.对象='pub' and e.对象ID=p.publish_id and e.新值='已废弃' "
                                    "and e.备注 like '%不做了(%')", (oid,))] if kind == "clip" and to == "已通过" else []
    c.close()
    ok, out = run_db("set", kind, oid, to, "--by", "人工", "--note", "工作台:从「不做了」改回")
    if ok:
        for pid in pubs:
            run_db("set", "pub", pid, "草稿", "--by", "人工", "--note", "工作台:随片段一起改回")
        clear_cooldown([oid])
    return ok, out


def stuck_marks(c, sources, clips, pubs):
    """AI 环节卡住提醒:正在做的超过「运行分钟」、排队超过「排队小时」、剪到一半中断。只提醒,不改状态。"""
    from datetime import datetime
    cfg = db.CFG.get("卡住提醒") or {}
    run_min, queue_h = float(cfg.get("运行分钟", 60)), float(cfg.get("排队小时", 12))
    li = lock_info()
    busy = set(li.get("对象") or [])
    now = datetime.now(db.TZ)

    def age_h(ts):
        try:
            return (now - datetime.fromisoformat(ts)).total_seconds() / 3600
        except (TypeError, ValueError):
            return None
    started = age_h(li.get("开始")) if li else None
    auto = bool(db.CFG.get("自动执行"))

    ws = watch_state()

    def last_note(oids):
        for o in oids:
            r = (ws.get(o) or {}).get("最近结果") or {}
            if r.get("说明"):
                return f"{r.get('结果') or ''} {r['说明']}".strip()
        return ""

    def mark(oids, st, ts):
        note = last_note(oids)
        # 额度失败优先展示,别笼统写成「可能卡住了」
        if note and ("额度" in note or "weekly usage" in note.lower() or "Buy credits" in note):
            return "驱动模型额度不足:" + note
        if busy & set(oids):
            step = (li.get("步骤") or "").strip()
            step_bit = f"[{step}] " if step else ""
            if started is not None and started * 60 > run_min:
                base = f"{step_bit}AI 已经做了 {int(started * 60)} 分钟,超过 {int(run_min)} 分钟的提醒线;可中断后重试"
                return base + (f"；最近:{note}" if note else "")
            return None
        h = age_h(ts)
        if h is None:
            return None
        if st == "剪辑中" and h > 0.2:
            return "上次剪到一半中断了(AI 没在做它);可以现在重试,或者关掉" + (f"；最近:{note}" if note else "")
        if auto and h > queue_h:
            base = f"在这一步停了 {int(h)} 小时还没往下走(提醒线 {int(queue_h)} 小时)"
            return base + (f"；最近:{note}" if note else "") + ";可以现在重试,或者关掉"
        return None
    for s in sources:
        s["卡住"] = mark([s["source_id"]], s["状态"], s.get("更新时间")) if s["状态"] in ("待整理", "已整理") else None
    by_clip = {}
    for p in pubs:
        by_clip.setdefault(p["clip_id"], []).append(p)
    plats = db.CFG.get("发布平台") or []
    for k in clips:
        ps = by_clip.get(k["clip_id"], [])
        ai_pubs = [p for p in ps if p["状态"] == "待发布" or (p["状态"] == "草稿" and not (p["封面竖"] or p.get("封面")) and not k["封面候选"])
                   or (p["状态"] == "草稿" and (p["封面竖"] or p.get("封面")) and not p["封面横"])]
        copy = k["状态"] == "已通过" and any(pl not in {p["平台"] for p in ps} for pl in plats)
        if k["状态"] in ("待剪", "剪辑中"):
            k["卡住"] = mark([k["clip_id"]], k["状态"], k.get("更新时间"))
        elif k["状态"] == "已通过" and (copy or ai_pubs):
            ts = max([k.get("更新时间") or ""] + [p.get("更新时间") or "" for p in ps]) or None
            k["卡住"] = mark([k["clip_id"]] + [p["publish_id"] for p in ps], "", ts)
        else:
            k["卡住"] = None
        k["可关"] = k["状态"] in CLOSABLE["clip"] and not any(p["状态"] in ("待发布", "已定时", "已发布") for p in ps)
        if k["状态"] == "放弃":
            to = state_before(c, "clip", k["clip_id"], "放弃")
            k["改回到"] = to if to in RESTORE_TO["clip"][1] else "候选"
    for s in sources:
        if s["状态"] == "已废弃":
            to = state_before(c, "source", s["source_id"], "已废弃")
            s["改回到"] = to if to in RESTORE_TO["source"][1] else "已复盘"
    return busy


RESUME = {  # (对象, 当前状态) -> 允许的去向 {目标状态: 按钮说明}
    ("source", "需人工"): {"待整理": "重新整理", "已整理": "重新转写复盘", "已复盘": "我处理好了(复盘已写好)"},
    ("clip", "需人工"): {"待剪": "让 AI 重剪", "已剪辑": "我处理好了,去看片", "候选": "退回候选", "放弃": "不剪了"},
    ("pub", "需人工"): {"待发布": "让 AI 重试发布", "已定时": "我已在平台设好定时", "已发布": "已经发出去了",
                     "草稿": "退回草稿", "已废弃": "这个平台不发了"},
}


def resume(a):
    k, oid, to = a.get("对象"), a.get("id", ""), a.get("状态")
    cur = {"source": "sources", "clip": "clips", "pub": "publishes"}.get(k)
    if not cur or not ID_RE.match(oid):
        return False, "参数不对"
    key = {"source": "source_id", "clip": "clip_id", "pub": "publish_id"}[k]
    c = db.conn()
    r = c.execute(f"select 状态 from {cur} where {key}=?", (oid,)).fetchone()
    c.close()
    if not r:
        return False, "找不到记录"
    allowed = RESUME.get((k, r[0]), {})
    if to not in allowed:
        return False, f"现在是「{r[0]}」,不能直接改成「{to}」"
    ok, out = run_db("set", k, oid, to, "--by", "人工", "--note", "工作台:" + allowed[to] + ((":" + a["备注"]) if a.get("备注") else ""))
    if ok:
        clear_cooldown([oid])
    return ok, out


def delete_record(a):
    k, oid = a.get("对象"), a.get("id", "")
    if k not in ("source", "clip", "pub") or not ID_RE.match(oid):
        return False, "参数不对"
    note = "工作台:" + ((a.get("备注") or "").strip() or "人工移除不合格或不需要的记录")
    ok, out = run_db("delete", k, oid, "--by", "人工", "--note", note)
    if ok:
        clear_cooldown([oid])
    return ok, out


def pub_edit_note(pid):
    """确认发布时,标题和 AI 推荐的有没有不同(改动本身是最强的偏好信号)。"""
    c = db.conn()
    r = c.execute("select 标题,推荐,候选标题 from publishes where publish_id=?", (pid,)).fetchone()
    c.close()
    if not r:
        return ""
    try:
        cands = {x.split("|")[0]: x.split("|")[-1] for x in json.loads(r["候选标题"] or "[]")}
    except ValueError:
        cands = {}
    rec = cands.get(r["推荐"] or "")
    if rec and rec != r["标题"]:
        used = next((k for k, v in cands.items() if v == r["标题"]), None)
        return f"标题没用推荐:推荐「{rec}」→ 用了" + (f"候选 {used}" if used else "自己改的") + f"「{r['标题']}」"
    return ""


def pick_cover(a, oid):
    """选封面:同一条视频的所有平台草稿一起用这张竖版;可带备注(出横版时照着微调)。"""
    p = rel(a.get("文件"))
    if not p or Path(p).suffix.lower() not in IMG_EXT or "/封面/候选/" not in "/" + p:
        return False, "只能选 封面/候选/ 里的图片"
    c = db.conn()
    r = c.execute("select clip_id from publishes where publish_id=?", (oid,)).fetchone() if "@" in oid else None
    cid = r[0] if r else oid
    targets = [x[0] for x in c.execute("select publish_id from publishes where clip_id=? and 状态='草稿' "
                                       "and coalesce(封面竖,'')=''", (cid,))] or ([oid] if "@" in oid else [])
    k = c.execute("select 本地文件夹 from clips where clip_id=?", (cid,)).fetchone()
    c.close()
    if not targets:
        return False, "这条视频没有等选封面的草稿"
    note = (a.get("备注") or "").strip()[:1000]
    outs, ok = [], True
    for pid in targets:
        o, t = run_db("update", "pub", pid, f"封面竖={p}", "封面横=", f"备注=工作台选定封面 {Path(p).name}" + (f";要求:{note}" if note else ""), "--by", "人工")
        ok &= o
        outs.append(t)
    others = [x for x in cover_candidates(k[0] if k else None) if x != p]
    if note and k:
        add_cover_note(k[0], f"选了 {Path(p).name},出横版时照这个改:{note}")
    decide("选封面", cid, p, "|".join(others), ",".join(a.get("标签") or []), note)
    clear_cooldown([cid, *targets])
    return ok, "\n".join(outs)


def add_cover_note(folder, text):
    d = _cover_dir(folder, "")
    if not d:
        return
    d.mkdir(parents=True, exist_ok=True)
    f = d / "要求.md"
    head = "" if f.exists() else "# 你对这条封面的要求(AI 做封面前先读)\n\n"
    with open(f, "a") as fh:
        fh.write(head + f"- {time.strftime('%m-%d %H:%M')} {text}\n")


def save_custom_cover(a):
    """接收封面工坊 Canvas 导出的高清封面(竖版 + 可选同步导出的横版),保存到 封面/ 并通过 db.py 登记。"""
    cid = a.get("id", "")
    if not ID_RE.match(cid):
        return False, "切片 ID 不合法"
    k, pubs = clip_row(cid)
    if not k or not k.get("本地文件夹"):
        return False, "找不到这条视频的文件夹"
    v_b64 = (a.get("竖版数据") or "").strip()
    h_b64 = (a.get("横版数据") or "").strip()
    ratio = str(a.get("比例") or "3:4")
    if not v_b64:
        return False, "缺少封面图片数据"
    try:
        v_bytes = base64.b64decode(v_b64.split(",")[-1], validate=True)
        h_bytes = base64.b64decode(h_b64.split(",")[-1], validate=True) if h_b64 else None
    except ValueError:
        return False, "封面图片编码无效"
    if len(v_bytes) > 12_000_000 or (h_bytes and len(h_bytes) > 12_000_000):
        return False, "封面图片体积不能超过 12 MB"

    cdir = _cover_dir(k["本地文件夹"], "")
    if not cdir:
        return False, "封面目录不合法"
    cdir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%H%M%S")
    safe_r = ratio.replace(":", "x")
    v_file = cdir / f"封面工坊_{safe_r}_{ts}.png"
    v_file.write_bytes(v_bytes)
    v_rel = str(v_file.relative_to(ROOT))
    h_rel = ""
    if h_bytes:
        h_file = cdir / f"封面工坊_横4x3_{ts}.png"
        h_file.write_bytes(h_bytes)
        h_rel = str(h_file.relative_to(ROOT))

    # 同步登记到所有草稿状态的发布记录
    targets = [p["publish_id"] for p in pubs if p["状态"] == "草稿"]
    if not targets:
        return True, f"已保存高清封面到 {v_rel}"
    outs, ok = [], True
    style_note = str(a.get("备注") or f"封面工坊自制({ratio})")[:200]
    for pid in targets:
        pairs = [f"封面竖={v_rel}", f"备注=工作台封面工坊:{style_note}"]
        if h_rel:
            pairs.append(f"封面横={h_rel}")
        else:
            pairs.append("封面横=")
        o, t = run_db("update", "pub", pid, *pairs, "--by", "人工")
        ok &= o
        outs.append(t)
    decide("选封面", cid, v_rel, "", f"封面工坊,{ratio}", style_note)
    clear_cooldown([cid, *targets])
    return ok, ("已保存高清竖版+横版封面，可直接进入确认发布" if h_rel else f"已保存高清封面 ({ratio})")


def cover_redo(a):
    """都不满意:按备注/参考图重做三张候选。旧候选挪到 封面/历史/第N轮/(不删)。"""
    cid = a.get("id", "")
    k, pubs = clip_row(cid)
    if not k or not k.get("本地文件夹"):
        return False, "找不到这条视频的文件夹"
    note = (a.get("备注") or "").strip()[:1000]
    refs = cover_refs(k["本地文件夹"])
    if not note and not refs:
        return False, "写一下想怎么改,或者先上传一张参考图"
    cand = _cover_dir(k["本地文件夹"], "候选")
    old = cover_candidates(k["本地文件夹"])
    n = cover_rounds(k["本地文件夹"]) + 1
    if cand and cand.is_dir():
        hist = _cover_dir(k["本地文件夹"], "历史") / f"第{n}轮"
        hist.mkdir(parents=True, exist_ok=True)
        for f in cand.iterdir():
            if f.is_file():
                shutil.move(str(f), str(hist / f.name))
    add_cover_note(k["本地文件夹"], f"第 {n} 次重做三张候选:" + (note or "按参考图的风格") +
                   (f"(参考图:{', '.join(Path(r).name for r in refs)})" if refs else ""))
    decide("选封面", cid, "", "|".join(old), ",".join(a.get("标签") or []), note, "|".join(refs))
    clear_cooldown([cid, *[p["publish_id"] for p in pubs]])
    return True, f"已送回 AI 重做(第 {n} 次),旧候选放在 封面/历史/第{n}轮/"


def upload_ref(a):
    """上传参考图:存到 <成片文件夹>/封面/参考/;勾了"以后都学这个"再复制一份到全局 参考/封面/。"""
    cid = a.get("id", "")
    k, _ = clip_row(cid)
    if not k or not k.get("本地文件夹"):
        return False, "找不到这条视频的文件夹"
    name = re.sub(r"[^\w.\-\u4e00-\u9fff]", "_", Path(a.get("文件名") or "参考.png").name)[-60:]
    if Path(name).suffix.lower() not in IMG_EXT:
        return False, "只支持 png / jpg / webp 图片"
    try:
        data = base64.b64decode((a.get("数据") or "").split(",")[-1], validate=True)
    except ValueError:
        return False, "图片数据不对"
    if not data or len(data) > 10_000_000:
        return False, "图片不能超过 10 MB"
    d = _cover_dir(k["本地文件夹"], "参考")
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{time.strftime('%m%d-%H%M%S')}_{name}"
    f.write_bytes(data)
    msg = f"已上传参考图:{f.name}"
    if a.get("全局"):
        g = ROOT / "参考" / "封面"
        g.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, g / f.name)
        msg += ",也放进了全局「参考/封面」"
    return True, msg


# 左下角设置:基础驱动与剪辑工具为互斥单选;模型按当前驱动另表(DRIVER_MODELS);动效包装(如 Remotion)为独立可叠加多选
SETTINGS = {
    "驱动AI": {"Claude Code": {"驱动命令": "zsh 3-工具/脚本/run_claude.sh {prompt}"},
               "Codex": {"驱动命令": "zsh 3-工具/脚本/run_codex.sh {prompt}"},
               "Cursor CLI": {"驱动命令": "zsh 3-工具/脚本/run_cursor.sh {prompt}"},
               "Pi": {"驱动命令": "zsh 3-工具/脚本/run_pi.sh {prompt}"}},
    "剪辑工具": {"ffmpeg": {}, "ChatCut": {}},
}

MOTION_ENGINES = {
    "Remotion": "叠加在基础剪辑之上的动效包装：流光标题栏、弹簧金句卡、逐字高亮字幕与留存进度条",
}
# 各驱动对应的配置字段与可选模型(界面显示在「驱动 AI」正下方)
MODEL_KEY_BY_DRIVER = {
    "Claude Code": "Claude模型",
    "Cursor CLI": "Cursor模型",
    "Codex": "Codex模型",
    "Pi": "Pi模型",
}
DRIVER_MODELS = {
    "Claude Code": {"sonnet": {"说明": "默认推荐"}, "opus": {"说明": "更强,更吃额度"}, "haiku": {"说明": "更快更省"}},
    "Cursor CLI": {"composer-2.5": {"说明": "默认推荐;额度用尽可换 grok"},
                   "composer-2": {"说明": "Cursor Composer"},
                   "grok": {"说明": "额度不够时的备选"}},
    "Codex": {"gpt-5.1-codex": {"说明": "Codex 默认档"}, "o3": {"说明": "更强"}, "o4-mini": {"说明": "更快更省"}},
    "Pi": {},  # Pi 模型在自身 /login 里设,工作台不代选
}
MODEL_SETTINGS = {MODEL_KEY_BY_DRIVER[d]: opts for d, opts in DRIVER_MODELS.items() if opts}


def _remotion_ready():
    return bool(shutil.which("node")) and (ROOT / "3-工具" / "渲染引擎" / "remotion-studio" / "node_modules" / "remotion").exists()


def settings_options():
    os.environ["PATH"] = os.pathsep.join([str(Path.home() / ".local/bin"), "/opt/homebrew/bin", os.environ.get("PATH", "")])
    have = {"Claude Code": bool(shutil.which("claude")), "Codex": bool(shutil.which("codex")),
            "Cursor CLI": bool(shutil.which("cursor-agent") or shutil.which("agent")), "Pi": bool(shutil.which("pi")),
            "ChatCut": Path("/Applications/ChatCut.app").exists(), "ffmpeg": bool(shutil.which("ffmpeg"))}
    note = {"Claude Code": "推荐，原生流式执行进度", "Codex": "支持流式思考与命令输出", "Cursor CLI": "用 Cursor 账号额度",
            "Pi": "开源，自带模型账号；已启用 JSON 实时流式进度",
            "ChatCut": "商业桌面剪辑器，自带标题栏与金句卡包装", "ffmpeg": "免费轻量，负责切片、裁剪、硬字幕与混音（可叠加 Remotion 动效）"}
    out = {k: [{"值": v, "已安装": have.get(v, True), "说明": note.get(v, "")} for v in opts]
           for k, opts in SETTINGS.items()}
    # 驱动 → 模型列表;前端按当前驱动 AI 渲染在其下方
    out["驱动模型"] = {
        d: [{"值": m, "已安装": True, "说明": meta.get("说明", "")} for m, meta in opts.items()]
        for d, opts in DRIVER_MODELS.items()
    }
    out["驱动模型键"] = dict(MODEL_KEY_BY_DRIVER)
    return out


def motion_options():
    os.environ["PATH"] = os.pathsep.join([str(Path.home() / ".local/bin"), "/opt/homebrew/bin", os.environ.get("PATH", "")])
    active = list(db.CFG.get("动效包装") or [])
    if db.CFG.get("剪辑工具") == "Remotion" and "Remotion" not in active:
        active.append("Remotion")
    have = {"Remotion": _remotion_ready()}
    return [{"值": k, "已安装": have.get(k, False), "开启": k in active, "说明": desc} for k, desc in MOTION_ENGINES.items()]


def change_setting(a):
    key, val = a.get("项"), a.get("值")
    table = SETTINGS if key in SETTINGS else MODEL_SETTINGS if key in MODEL_SETTINGS else None
    if not table or val not in table[key]:
        return False, "不支持的设置"
    cfg_path = ROOT / "配置.json"
    if not cfg_path.exists():
        return False, "还没有 配置.json,先让 AI 按启动问卷生成"
    cfg = json.loads(cfg_path.read_text())
    old = cfg.get(key)
    cfg[key] = val
    # 模型项只有说明、无额外配置字段;驱动/剪辑才 merge 旁路字段
    extra_cfg = table[key][val]
    cfg.update({k: v for k, v in extra_cfg.items() if k != "说明"})
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=1) + "\n")
    db.CFG.clear()
    db.CFG.update(cfg)
    if key == "剪辑工具":
        extra = "(只对之后新剪的视频生效)"
    elif key in MODEL_SETTINGS:
        extra = "(下次启动 AI 时生效;只作用于对应驱动)"
    else:
        extra = "(下次启动 AI 时生效)"
    return True, f"{key}:{old} → {val} {extra}"


def toggle_motion(a):
    val = str(a.get("值") or "")
    on = bool(a.get("开启"))
    if val not in MOTION_ENGINES:
        return False, "不支持的动效包装引擎"
    cfg_path = ROOT / "配置.json"
    if not cfg_path.exists():
        return False, "还没有 配置.json"
    cfg = json.loads(cfg_path.read_text())
    cur = [x for x in (cfg.get("动效包装") or []) if x in MOTION_ENGINES]
    if on and val not in cur:
        cur.append(val)
    elif not on and val in cur:
        cur.remove(val)
    cfg["动效包装"] = cur
    if cfg.get("剪辑工具") == val:
        cfg["剪辑工具"] = "ffmpeg"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=1) + "\n")
    db.CFG.clear()
    db.CFG.update(cfg)
    return True, f"{val} 动效包装已{'开启（将叠加在基础剪辑之上）' if on else '关闭'}"


def save_account(a):
    plat = str(a.get("平台") or "").strip()
    name = str(a.get("账号") or "").strip()[:60]
    if not plat or plat not in (set(db.ADMIN_URL) | set(db.CFG.get("发布平台") or [])):
        return False, "不支持的平台"
    cfg_path = ROOT / "配置.json"
    if not cfg_path.exists():
        return False, "还没有 配置.json"
    cfg = json.loads(cfg_path.read_text())
    accts = dict(cfg.get("发布账号") or {})
    if name:
        accts[plat] = name
    else:
        accts.pop(plat, None)
    cfg["发布账号"] = accts
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=1) + "\n")
    db.CFG.clear()
    db.CFG.update(cfg)
    return True, (f"已标注 {plat} 发布账号：{name}" if name else f"已清除 {plat} 账号标注")


def abort_task():
    """强制终止当前正在运行或疑似卡住的后台 AI 任务并释放锁文件。"""
    lock = ROOT / "data" / ".watch.lock"
    if not lock.exists():
        return True, "当前没有运行中的任务"
    raw = lock.read_text(errors="ignore")
    m = re.search(r"pid=(\d+)", raw)
    pid = int(m.group(1)) if m else None
    killed = False
    if pid:
        for sig in (signal.SIGTERM,):
            try:
                os.killpg(pid, sig)
                killed = True
            except Exception:
                try:
                    os.kill(pid, sig)
                    killed = True
                except ProcessLookupError:
                    killed = True
                except Exception:
                    pass
    lock.unlink(missing_ok=True)
    try:
        al = ROOT / "data" / "运行日志" / "autorun.log"
        al.parent.mkdir(parents=True, exist_ok=True)
        with open(al, "a") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] ⚠️ 人工终止 结束(返回码 143):工作台手动中止当前任务\n")
    except Exception:
        pass
    return True, "已终止当前任务并释放队列" if killed or not pid else "已清理任务锁"


AUTORUN = ROOT / "3-工具" / "脚本" / "autorun.sh"


def auto_status():
    """自动处理开关的实际状态:由工作台内置巡检线程或系统定时任务驱动。"""
    on = bool(db.CFG.get("自动执行"))
    lock = ROOT / "data" / ".watch.lock"
    busy = lock.read_text().split(" ")[0] if lock.exists() else ""
    logs = sorted((ROOT / "data" / "运行日志").glob("*.log"), key=lambda p: p.stat().st_mtime) if (ROOT / "data" / "运行日志").is_dir() else []
    last = [p for p in logs if p.name != "autorun.log"]
    return {"开启": on, "配置": on, "定时任务": on, "间隔秒": db.CFG.get("监测间隔秒", 300),
            "正在做": busy, "最近一次": last[-1].name if last else ""}


STAGE_NAME = {"8-偏好复盘": "总结你的偏好", "0-整理": "整理录像", "1-复盘选片": "转写、复盘、挑片段", "2-剪辑": "剪辑成片", "4-文案": "写标题文案",
              "5-封面": "做封面", "6-发布": "在平台设定时发布", "7-数据复盘": "看数据、回填链接",
              "代审-挑选": "代你挑片段", "代审-看片": "代你看成片", "代审-选封面": "代你选封面", "代审-发布": "代你确认发布"}


def _tail_lines(path, n=400_000):
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - n))
        return f.read().decode("utf-8", "ignore").splitlines()


def _fmt_tool_action(name, args):
    name = str(name or "").replace("mcp__chatcut_desktop__", "ChatCut·").replace("chatcut_desktop-", "ChatCut·")
    args = args if isinstance(args, dict) else {}
    low = name.lower()
    if low in ("read", "view_file"):
        p = str(args.get("path") or args.get("file_path") or "")
        return f"读取 {Path(p).name or p}" if p else "读取文件"
    if low in ("bash", "shell", "run_command"):
        cmd = re.sub(r"\s+", " ", str(args.get("command") or args.get("cmd") or "")).strip()
        return f"执行 {cmd[:96]}" if cmd else "执行命令"
    if low in ("edit", "write", "write_file", "edit_file"):
        p = str(args.get("path") or args.get("file_path") or "")
        return f"更新 {Path(p).name or p}" if p else "写入文件"
    desc = args.get("description") or args.get("command") or args.get("path") or args.get("file_path") or args.get("pattern") or ""
    return f"{name} {desc}".strip()


def _steps(logf, k=6):
    """从 AI 的运行日志里挑最近几步,翻成人话。兼容 Pi(--mode json) / Claude Code / Codex / Cursor CLI 及纯文本进度。"""
    out = []
    live_kind = None
    live_think = ""
    live_text = ""
    live_tool_name = ""
    live_tool_args = ""
    raw_lines = _tail_lines(logf)
    for ln in raw_lines:
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        dt = d.get("type")
        if dt == "assistant":                                  # Claude Code
            for c in d.get("message", {}).get("content", []):
                ct = c.get("type")
                if ct == "thinking" and (c.get("thinking") or "").strip():
                    out.append(("想", c["thinking"].strip()))
                elif ct == "text" and (c.get("text") or "").strip():
                    out.append(("说", c["text"].strip()))
                elif ct == "tool_use":
                    out.append(("做", _fmt_tool_action(c.get("name"), c.get("input"))))
        elif dt == "tool_call" and d.get("subtype") == "started":   # Cursor CLI
            tc = d.get("tool_call") or {}
            kind = next(iter(tc), "")
            args = (tc.get(kind) or {}).get("args") or {}
            if kind == "mcpToolCall":
                out.append(("做", _fmt_tool_action(args.get("name"), args)))
            elif kind != "getMcpToolsToolCall":
                out.append(("做", _fmt_tool_action(kind.replace("ToolCall", ""), args)))
        elif dt == "message_update":                           # Pi --mode json 流式增量
            ev = d.get("assistantMessageEvent") or {}
            et = ev.get("type") or ""
            if et in ("thinking_start", "thinking_delta"):
                if et == "thinking_start":
                    live_think = ""
                live_kind = "想"
                live_think += str(ev.get("delta") or "")
            elif et in ("toolcall_start", "toolcall_delta"):
                live_kind = "做"
                if et == "toolcall_start":
                    live_tool_args = ""
                    part_c = (ev.get("partial") or {}).get("content") or []
                    for c in reversed(part_c):
                        if isinstance(c, dict) and c.get("type") == "toolCall":
                            live_tool_name = c.get("name") or ""
                            break
                live_tool_args += str(ev.get("delta") or "")
            elif et in ("text_start", "text_delta"):
                if et == "text_start":
                    live_text = ""
                live_kind = "说"
                live_text += str(ev.get("delta") or "")
        elif dt in ("message_end", "turn_end"):                # Pi --mode json 回合落盘
            live_kind = None
            live_think = live_text = live_tool_name = live_tool_args = ""
            if dt == "message_end":
                msg = d.get("message") if isinstance(d.get("message"), dict) else {}
                if msg.get("role") == "assistant":
                    for c in (msg.get("content") or []):
                        if not isinstance(c, dict):
                            continue
                        ct = c.get("type")
                        if ct == "thinking" and (c.get("thinking") or "").strip():
                            out.append(("想", c["thinking"].strip()))
                        elif ct == "toolCall":
                            out.append(("做", _fmt_tool_action(c.get("name"), c.get("arguments"))))
                        elif ct == "text" and (c.get("text") or "").strip():
                            out.append(("说", c["text"].strip()))
        item = d.get("item") if isinstance(d.get("item"), dict) else None   # Codex
        if item:
            it = item.get("type")
            if it == "reasoning" and (item.get("text") or "").strip():
                out.append(("想", item["text"].strip()))
            elif it == "agent_message" and (item.get("text") or "").strip():
                out.append(("说", item["text"].strip()))
            elif it == "command_execution":
                out.append(("做", _fmt_tool_action("bash", {"command": item.get("command", "")})))
    # 如果 AI 正处于半句话/思考中/拼装工具参数的实时流中,追加一条进行中动态
    if live_kind == "想":
        snippet = re.sub(r"\s+", " ", live_think).strip()
        out.append(("想", ("思考中：" + snippet[-110:]) if snippet else "正在深度思考与分析…"))
    elif live_kind == "做":
        hint = ""
        m = re.search(r'"(?:command|path|file_path)"\s*:\s*"([^"]{1,90})', live_tool_args)
        if m:
            hint = m.group(1)
        out.append(("做", f"准备调用 {live_tool_name or '工具'} {hint}".strip() + "…"))
    elif live_kind == "说" and live_text.strip():
        out.append(("说", re.sub(r"\s+", " ", live_text).strip()[-120:]))
    # 若日志是纯文本(如本机转写 / ffmpeg 脚本),抽取最后几行可读输出
    if not out:
        for ln in raw_lines[-20:]:
            clean = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", ln.split("\r")[-1]).strip()
            if clean and not clean.startswith("{") and len(clean) > 2:
                out.append(("做", clean))
    # 去掉相邻完全重复的行
    dedup = []
    for t, x in out:
        cx = re.sub(r"\s+", " ", x).strip()[:160]
        if cx and (not dedup or dedup[-1] != (t, cx)):
            dedup.append((t, cx))
    return [{"类型": t, "内容": x} for t, x in dedup[-k:]]


def live():
    """左下角实时状态:AI 在不在干活、在做哪一步、最近几步、活跃心跳、上次结果、下次检查时间。"""
    lock = ROOT / "data" / ".watch.lock"
    logdir = ROOT / "data" / "运行日志"
    res = {"在干活": False, "开启": bool(db.CFG.get("自动执行")), "间隔秒": int(db.CFG.get("监测间隔秒", 300))}
    if lock.exists():
        lines = lock.read_text(errors="ignore").splitlines()
        info = {}
        if len(lines) > 1:
            try:
                info = json.loads(lines[1])
            except ValueError:
                pass
        stage = info.get("环节") or (lines[0].split(" ")[0] if lines else "")
        pid = info.get("pid") or (re.search(r"pid=(\d+)", lines[0] or "") or [None, None])[1]
        alive = True
        if pid:
            try:
                os.kill(int(pid), 0)
            except (OSError, ValueError):
                alive = False
        if alive:
            res.update(在干活=True, 环节=stage, 说明="本机转写(不用 AI)" if info.get("步骤") == "转写" else STAGE_NAME.get(stage, stage),
                       对象=info.get("对象", []), 开始=info.get("开始"))
            lf = logdir / info["日志"] if info.get("日志") else None
            if lf and lf.exists():
                steps = _steps(lf, k=6)
                res["最近几步"] = steps
                res["日志"] = str(lf.relative_to(ROOT))
                res["距上次活动秒"] = max(0, int(time.time() - lf.stat().st_mtime))
                # 同时读取纯文本/进度条最后一行(如本机转写下载进度),若无则回退至最新结构化步骤
                raw_tail = _tail_lines(lf, 12000)
                prog = ""
                for ln in reversed(raw_tail):
                    clean = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", ln.split("\r")[-1]).strip()
                    if clean and not clean.startswith("{") and len(clean) > 2:
                        prog = clean[:140]
                        break
                if prog:
                    res["实时进度"] = prog
                elif steps:
                    res["实时进度"] = steps[-1]["内容"]
            else:
                res["距上次活动秒"] = max(0, int(time.time() - lock.stat().st_mtime))
    al = logdir / "autorun.log"
    if al.exists():
        rows = [l for l in _tail_lines(al, 20000) if l.startswith("[")]
        ends = [l for l in rows if " 结束" in l or "超过 3 小时" in l]
        if ends:
            m = re.match(r"\[(.+?)\] (\S+) (\S+) 结束\(返回码 (\d+)\):(.*)", ends[-1])
            res["上次"] = {"时间": m[1][5:16], "结果": m[2], "环节": STAGE_NAME.get(m[3], m[3]), "说明": m[5][:200]} if m \
                else {"说明": ends[-1][:200]}
        if rows:
            t0 = re.match(r"\[(.+?)\]", rows[-1])
            try:
                last = datetime.strptime(t0[1], "%Y-%m-%d %H:%M:%S")
                nxt = last + timedelta(seconds=res["间隔秒"])
                res["上次检查"] = last.strftime("%H:%M")
                res["下次检查秒"] = max(0, int((nxt - datetime.now()).total_seconds()))
            except (TypeError, ValueError):
                pass
            res["最近一句"] = re.sub(r"^\[.+?\] ", "", rows[-1])[:200]
    res["下一步"] = next_up()
    return res


def next_up():
    """监测脚本下一次会做什么(去掉冷却中的对象):给左下角和卡片写"下一步:谁、大约何时"。"""
    try:
        c = db.conn()
        todo = db.pending(c)
        c.close()
    except SystemExit:
        return None
    ws = watch_state()
    order = ["0-整理", "1-复盘选片", "代审-挑选", "2-剪辑", "代审-看片", "4-文案", "5-封面", "代审-选封面", "代审-发布",
             "6-发布", "7-数据复盘", "8-偏好复盘"]
    ai = sorted([x for x in todo if x["执行者"] == "AI"], key=lambda x: order.index(x["环节"]) if x["环节"] in order else 99)
    for x in ai:
        live = [i for i in x["对象"] if not (ws.get(i) or {}).get("冷却")]
        if live:
            return {"环节": x["环节"], "说明": STAGE_NAME.get(x["环节"], x["环节"]), "对象": live[:5], "共": len(live)}
    return None


def set_auto(on):
    cfg_path = ROOT / "配置.json"
    if not cfg_path.exists():
        return False, "还没有 配置.json,先让 AI 按启动问卷生成"
    cfg = json.loads(cfg_path.read_text())
    if on and not cfg.get("驱动命令"):
        return False, "还没设置驱动 AI,先在设置里选一个"
    cfg["自动执行"] = bool(on)
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=1) + "\n")
    db.CFG.clear()
    db.CFG.update(cfg)
    if on:
        kick(force=True)  # 打开后马上跑一轮,不用干等监测间隔
    return True, ("自动处理已开启:已立即检查一次,之后每 %s 秒再看" % cfg.get("监测间隔秒", 300)) if on else "自动处理已关闭"


def set_gate(a):
    g, on = a.get("关卡"), bool(a.get("开启"))
    if g not in db.GATES:
        return False, "未知关卡"
    cfg_path = ROOT / "配置.json"
    if not cfg_path.exists():
        return False, "还没有 配置.json"
    cfg = json.loads(cfg_path.read_text())
    gates = {k: False for k in db.GATES}
    gates.update(cfg.get("AI代审") or {})
    gates[g] = on
    cfg["AI代审"] = gates
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=1) + "\n")
    db.CFG.clear()
    db.CFG.update(cfg)
    c = db.conn()
    db.log(c, "config", "AI代审", f"{'打开' if on else '关闭'} {g}", None, str(on), "人工", "工作台")
    c.commit()
    c.close()
    return True, f"AI 代审·{g} 已{'打开:之后这一步由 AI 替你决定' if on else '关闭:这一步回到由你决定'}"


def open_platform(a):
    """在发布用的浏览器里打开平台的登录页/作品管理页(登录态要留在 AI 发布用的那个浏览器里)。只认内置的网址。"""
    plat, which = a.get("平台"), a.get("页面")
    url = (db.LOGIN_URL if which == "登录" else db.ADMIN_URL).get(plat)
    if not url:
        return False, "未知平台"
    what = "登录页" if which == "登录" else "作品管理页"
    app = {"ego lite": "ego lite"}.get(db.CFG.get("发布浏览器") or "")
    if app and Path(f"/Applications/{app}.app").exists():
        subprocess.run(["open", "-a", app, url])
        return True, f"已在 {app} 里打开{plat}{what}"
    subprocess.run(["open", url])
    return True, f"已打开{plat}{what}"


def open_path(a):
    """在访达里打开项目内的文件夹,或在访达里选中某个文件。只认项目里的路径。"""
    key = a.get("文件夹")
    if key:
        hit = next((f for f in FOLDERS if f[0] == key), None)
        if not hit:
            return False, "未知文件夹"
        d = ROOT / hit[2]
        d.mkdir(parents=True, exist_ok=True)
        subprocess.run(["open", str(d)])
        return True, f"已在访达打开:{hit[1]}"
    p = rel(a.get("路径"))
    if not p:
        return False, "路径不在项目里或不存在"
    full = ROOT / p
    subprocess.run(["open", str(full)] if full.is_dir() else ["open", "-R", str(full)])
    return True, "已在访达打开"


# ---------------- HTTP ----------------
class H(BaseHTTPRequestHandler):
    server_version = "SOP-Workbench"

    def log_message(self, *a):
        pass

    def _req_host(self):
        return (self.headers.get("Host") or "").split(":")[0].strip().lower()

    def _ok_host(self):
        host = self._req_host()
        if host in WB_ALLOWED_HOSTS:
            return True
        # 局域网模式下允许私网 IP(密码已拦);避免 DHCP 换 IP 后 Host 对不上白名单
        return WB_LAN and is_private_host(host)

    def _ok_origin(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True
        h = (urlparse(origin).hostname or "").lower()
        if h in WB_ALLOWED_HOSTS:
            return True
        return WB_LAN and is_private_host(h)

    def _check_auth(self):
        if not WB_PASSWORD:
            return True
        auth = self.headers.get("Authorization") or ""
        if not auth.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(auth[6:].strip()).decode("utf-8", "replace")
            _user, pw = raw.split(":", 1)
        except Exception:
            return False
        return secrets.compare_digest(pw, WB_PASSWORD)

    def _need_auth(self):
        if self._check_auth():
            return False
        body = '{"错误":"需要密码"}'.encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate", f'Basic realm="{AUTH_REALM}", charset="UTF-8"')
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
        return True

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._ok_host():
            return self._send(403, {"错误": "只允许本机或局域网访问"})
        if self._need_auth():
            return
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                return self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            if u.path == "/api/live":
                return self._send(200, live())
            if u.path == "/api/state":
                return self._send(200, state())
            if u.path == "/file":
                return self._file(unquote(q.get("path", [""])[0]))
            if u.path == "/thumb":
                return self._thumb(unquote(q.get("path", [""])[0]), (q.get("at") or ["1"])[0])
        except SystemExit:
            return self._send(500, {"错误": "数据库不可用,先运行 python3 3-工具/db.py init"})
        except Exception as e:
            return self._send(500, {"错误": str(e)})
        self._send(404, {"错误": "没有这个页面"})

    def do_POST(self):
        if not self._ok_host():
            return self._send(403, {"错误": "只允许本机或局域网访问"})
        if self._need_auth():
            return
        if not self._ok_origin():
            return self._send(403, {"错误": "来源不允许"})
        u = urlparse(self.path)
        if u.path == "/api/upload":
            return self._upload(parse_qs(u.query))
        if u.path != "/api/action" or "json" not in (self.headers.get("Content-Type") or ""):
            return self._send(400, {"错误": "请求不合法"})
        n = int(self.headers.get("Content-Length") or 0)
        try:
            if n > 15_000_000:
                return self._send(413, {"错误": "太大了"})
            a = json.loads(self.rfile.read(n) or b"{}")
            ok, out = action(a)
        except Exception as e:
            ok, out = False, str(e)
        self._send(200 if ok else 400, {"成功": ok, "输出": out})

    def _upload(self, q):
        """流式接收浏览器拖入/选中的视频文件,直接写入本地 待加工/ 目录,不占内存。"""
        raw_name = unquote((q.get("name") or [""])[0]).strip()
        safe = re.sub(r"[^\w.\-\u4e00-\u9fff ]", "_", Path(raw_name).name).strip()
        if not safe or Path(safe).suffix.lower() not in VIDEO_EXT:
            return self._send(400, {"成功": False, "输出": "只支持 mp4 / mov / mkv / m4v 视频文件"})
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return self._send(400, {"成功": False, "输出": "视频文件为空"})
        inbox = db.folder("待加工目录", "待加工")
        inbox.mkdir(parents=True, exist_ok=True)
        dest = inbox / safe
        if dest.exists():
            stem, suf = dest.stem, dest.suffix
            dest = inbox / f"{stem}_{time.strftime('%H%M%S')}{suf}"
        part = inbox / f".uploading_{dest.name}"
        left = n
        try:
            with open(part, "wb") as fh:
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    fh.write(chunk)
                    left -= len(chunk)
            if left > 0:
                part.unlink(missing_ok=True)
                return self._send(400, {"成功": False, "输出": "上传中断,未保存残缺文件"})
            os.rename(part, dest)
            t = time.time() - 605
            os.utime(dest, (t, t))
            return self._send(200, {"成功": True, "输出": f"已存入待加工/{dest.name}", "文件": dest.name})
        except Exception as e:
            part.unlink(missing_ok=True)
            return self._send(500, {"成功": False, "输出": f"写入失败:{e}"})

    def _thumb(self, p, at_str):
        """用 ffmpeg 截取视频指定秒数的缩略帧并落盘缓存到 data/.thumbs/。"""
        r = rel(p)
        if not r:
            return self._send(404, {"错误": "视频不存在"})
        f = (ROOT / r).resolve()
        if f.suffix.lower() not in VIDEO_EXT or not f.is_file():
            return self._send(400, {"错误": "不是受支持的视频文件"})
        try:
            at = max(0.0, float(at_str or 0))
        except ValueError:
            at = 1.0
        st = f.stat()
        tdir = ROOT / "data" / ".thumbs"
        tdir.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha1(f"{r}:{st.st_size}:{int(st.st_mtime)}:{at:.1f}".encode()).hexdigest()[:20]
        jpg = tdir / f"{key}.jpg"
        if not jpg.exists():
            tmp = tdir / f".{key}.{os.getpid()}.jpg"
            for seek in (at, 0.0):
                cmd = ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{seek:.2f}", "-i", str(f),
                       "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "3", "-y", str(tmp)]
                subprocess.run(cmd, capture_output=True, timeout=15)
                if tmp.exists() and tmp.stat().st_size > 0:
                    os.replace(tmp, jpg)
                    break
            tmp.unlink(missing_ok=True)
        if not jpg.exists():
            return self._send(404, {"错误": "无法生成缩略图"})
        data = jpg.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(data)

    def _file(self, p):
        r = rel(p)
        if not r:
            return self._send(404, {"错误": "文件不在项目里或不存在"})
        f = (ROOT / r).resolve()
        ext = f.suffix.lower()
        if ext not in IMG_EXT | VIDEO_EXT | {".md", ".srt", ".txt", ".json"}:
            return self._send(403, {"错误": "不支持的文件类型"})
        size = f.stat().st_size
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        if ext in {".md", ".srt", ".txt", ".json"}:
            ctype = "text/plain; charset=utf-8"
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
        if m:
            if m[1]:
                start = int(m[1])
                end = int(m[2]) if m[2] else min(size - 1, start + 8 * 1024 * 1024)
            elif m[2]:
                start = max(0, size - int(m[2]))
        end = min(end, size - 1)
        if start > end:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if m:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(f, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(1 << 20, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)


def _patrol_loop():
    """内置后台巡检线程(避免项目放在 ~/Desktop 时 macOS launchd 被 TCC 拦截)。"""
    while True:
        time.sleep(15)
        try:
            if db.CFG.get("自动执行"):
                gap = max(30, int(db.CFG.get("监测间隔秒", 300)))
                if time.time() - _last_kick[0] >= gap:
                    kick()
        except Exception:
            pass


def main():
    global WB_PASSWORD, WB_ALLOWED_HOSTS, WB_LAN
    cfg = load_cfg()
    ap = argparse.ArgumentParser(description="视频剪辑 SOP 本地工作台")
    ap.add_argument("--port", type=int, default=int(cfg.get("工作台端口") or 8765))
    ap.add_argument("--bind", default="", help="监听地址;局域网填 0.0.0.0")
    ap.add_argument("--no-open", action="store_true")
    a = ap.parse_args()
    if not db.DB.exists():
        sys.exit("还没有数据库,先运行:python3 3-工具/db.py init")
    want_lan = bool(cfg.get("工作台局域网")) or (a.bind in ("0.0.0.0", "::"))
    bind = a.bind or ("0.0.0.0" if want_lan else "127.0.0.1")
    WB_LAN = bind not in ("127.0.0.1", "::1")
    WB_PASSWORD = load_password()
    if WB_LAN and not WB_PASSWORD:
        sys.exit(
            "局域网模式必须先设密码。任选其一:\n"
            "  security add-generic-password -s video-clip-sop -a workbench-password -w\n"
            "  或设置环境变量 VIDEO_CLIP_SOP_WORKBENCH_PASSWORD / VIDEO_CLIP_SOP_WORKBENCH_PASSWORD_FILE"
        )

    ips = lan_ips()
    WB_ALLOWED_HOSTS = {"127.0.0.1", "localhost"} | ips
    threading.Thread(target=_patrol_loop, daemon=True).start()
    srv = ThreadingHTTPServer((bind, a.port), H)
    local_url = f"http://127.0.0.1:{a.port}/"
    lan_urls = [f"http://{ip}:{a.port}/" for ip in sorted(ips)]
    print(f"工作台已启动:{local_url}  bind={bind}  密码={'开' if WB_PASSWORD else '关'}  (Ctrl+C 停止)")
    if WB_LAN and lan_urls:
        print("局域网访问:" + "  ".join(lan_urls) + "  (浏览器会要用户名/密码;用户名随意,密码为所设工作台密码)")
    if not a.no_open:
        threading.Timer(0.8, lambda: webbrowser.open(local_url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
