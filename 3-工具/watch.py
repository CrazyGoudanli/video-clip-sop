#!/usr/bin/env python3
"""监测数据库状态变化,决定要不要启动 AI 去做下一个环节。

原理:每隔 N 秒(配置.json 的 监测间隔秒)跑一次 db.py 的待办检查。
- 只有 AI 能做的待办(ACTION)才会触发;人工待办(看片、审核等)只提示,写进 data/待办.md。
- 同一时间只跑一个任务(锁文件 data/.watch.lock)。
- 待办内容没有变化就不重复触发;失败的对象 60 分钟内不重试(按对象算,不拖累同环节的其他对象);
  除「6-发布」外,同一环节一天最多触发 3 次;「6-发布」不限次数,但每次只串行投 1 条(禁止并行)。
  用户在工作台处理过的对象(data/.watch_clear.json)会立即解除冷却。
- 一步做完立刻检查下一步,连续做到需要人工的关卡或没有活为止(每轮最多 8 步)。
- 「1-复盘选片」开工前,转写由本脚本直接跑(固定命令,不需要 AI;也避开 Codex 沙箱用不了 GPU 的问题)。
- 配置.json 里 自动执行=false 时,只提示不启动(默认,首次使用建议保持)。
- 「6-发布」单条超时默认 12 分钟(配置.发布单条超时分钟);额度类失败不计入今日次数、文案单独标明。
- 驱动命令是模板,{prompt} 会被替换成给 AI 的指令。例:
    Claude Code: "zsh 3-工具/脚本/run_claude.sh {prompt}"(Codex / Cursor CLI / Pi 分别用 run_codex.sh / run_cursor.sh / run_pi.sh)
    Codex CLI:   "codex exec {prompt}"
    其他 AI:     任何能接收一段文字指令、在本项目目录里执行的命令行。

用法(在项目根目录):
  python3 3-工具/watch.py --once      检查一次就退出(适合交给系统定时器 / OpenBot 例行任务)
  python3 3-工具/watch.py             持续监测(Ctrl+C 停止)
  python3 3-工具/watch.py --once --dry-run   只显示会做什么,不启动 AI
"""
import argparse, hashlib, json, os, pathlib, re, shlex, subprocess, sys, time
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "3-工具"))
import db  # noqa: E402

TZ = timezone(timedelta(hours=8))
STATE = ROOT / "data" / ".watch_state.json"
LOCK = ROOT / "data" / ".watch.lock"
TODO_MD = ROOT / "data" / "待办.md"
LOGDIR = ROOT / "data" / "运行日志"
ORDER = ["0-整理", "1-复盘选片", "代审-挑选", "2-剪辑", "代审-看片", "4-文案", "5-封面", "代审-选封面", "代审-发布",
         "6-发布", "7-数据复盘", "8-偏好复盘"]
CLEAR = ROOT / "data" / ".watch_clear.json"
COOL = 3600
MAX_CHAIN = 8
# 注意:Cursor agent 日志常带 permissionMode,不能用裸 "permission" 去匹配,否则会误判成卡权限
STUCK_WORDS = ("需要权限", "需要批准", "等待批准", "权限被拒", "permission prompt",
               "requires approval", "not allowed", "permission denied", "位置权限")
QUOTA_WORDS = ("actionrequirederror", "weekly usage", "buy credits", "not included in your weekly",
               "usage limit", "rate limit", "quota")
# 可自动翻回待发布的备注关键字(扫码/验证码/登录失效绝不自动翻)
RETRY_OK = ("上传超时", "时间与库不一致", "时间点错", "封面未完成", "封面未生效", "假死", "没有找到结束行",
            "超过", "未结束", "压缩失败", "压临时")
RETRY_BLOCK = ("扫码", "验证码", "登录已失效", "风控", "权限", "需人工确认")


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


def prompt_for(stage, ids):
    serial = ""
    if stage == "6-发布":
        serial = ("【铁律-禁止并行+单窗口+压副本】同一时间只处理对象列表里的这一条;"
                  "整场发布只用一个 ego TaskSpace(推荐 sop-publish-serial),禁止为重试再开新空间;"
                  "大成片先 zsh 3-工具/脚本/compress_for_upload.sh 压临时副本再上传,禁止直传原片;"
                  "定时时间只键盘写入并与库内发布时间核对。")
    return (f"你在执行项目「视频剪辑SOP」(当前目录)。先读 AGENTS.md,然后只执行一个环节:{stage}。"
            f"对象:{', '.join(ids[:20])}。{serial}按 3-工具/环节/{stage}.md 的步骤做,所有状态修改只用 3-工具/db.py。"
            "人工关卡(挑选、看片、选封面、审核发布、同意改标准)绝不代做;只有环节名以「代审-」开头时,才按该环节文件代用户决定,并用 --by AI代审。最后一行按 AGENTS.md 的格式输出结束行。")


def auto_retry_publish():
    """配置.发布自动重试=true 时:把可恢复类「需人工」翻回「待发布」(扫码/验证码除外)。"""
    if not db.CFG.get("发布自动重试"):
        return 0
    c = db.conn()
    rows = c.execute("select publish_id,备注 from publishes where 状态='需人工'").fetchall()
    c.close()
    n = 0
    for r in rows:
        note = r["备注"] or ""
        if any(w in note for w in RETRY_BLOCK):
            continue
        if not any(w in note for w in RETRY_OK):
            continue
        subprocess.run([sys.executable, "-I", str(ROOT / "3-工具/db.py"), "set", "pub", r["publish_id"],
                        "待发布", "--by", "监测", "--note", "监测:可恢复类失败,自动翻回待发布"],
                       cwd=ROOT, capture_output=True)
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
    src = ROOT / "工作区" / sid / "转录文件"
    out = ROOT / "工作区" / sid / "复盘" / "transcript"
    if not src.is_dir():
        return False
    vids = [p for p in src.iterdir() if p.suffix.lower() in db.VIDEO_EXT]
    return any(not (out / (p.stem + ".json")).exists() for p in vids)


def pre_transcribe(ids, st):
    """在启动 AI 之前,由监测脚本直接转写(沙箱外、能用 GPU)。返回转写失败的素材。"""
    bad = []
    for sid in ids:
        if not need_transcribe(sid):
            continue
        LOGDIR.mkdir(exist_ok=True)
        logf = LOGDIR / f"{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}_转写_{sid}.log"
        LOCK.write_text(f"1-复盘选片 {stamp()} pid={os.getpid()}\n" + json.dumps(
            {"环节": "1-复盘选片", "步骤": "转写", "对象": [sid], "开始": datetime.now(TZ).isoformat(timespec="seconds"),
             "日志": logf.name, "pid": os.getpid()}, ensure_ascii=False))
        print(f"[{stamp()}] ▶ 转写 {sid}(本机,不交给 AI)")
        try:
            with open(logf, "w") as lf:
                rc = subprocess.run(["zsh", str(ROOT / "3-工具/脚本/transcribe.sh"), f"工作区/{sid}/转录文件", f"工作区/{sid}/复盘"],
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
            subprocess.run([sys.executable, "-I", str(ROOT / "3-工具/db.py"), "set", "source", sid, "需人工", "--by", "AI",
                            "--note", why[:300]], cwd=ROOT, capture_output=True)
            note_result(st, [sid], "1-复盘选片", "失败", why)
            bad.append(sid)
        else:
            print(f"[{stamp()}] ✅ 转写 {sid} 完成")
    return bad


def run_once(dry, force=False, manual=False):
    """检查一次;做了一步并且成功返回 True(调用方会接着检查下一步)。"""
    if not dry:
        auto_retry_publish()
    c = db.conn()
    todo = db.pending(c)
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

    cmd_tpl = db.CFG.get("驱动命令", "")
    auto = db.CFG.get("自动执行", False) or manual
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
    LOGDIR.mkdir(exist_ok=True)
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
        timeout = int(float(db.CFG.get("发布单条超时分钟") or 12) * 60)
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
                subprocess.run([sys.executable, "-I", str(ROOT / "3-工具/db.py"), "set", "pub", i, "需人工",
                                "--by", "AI", "--note", f"单条超时{mins}分钟未已定时"],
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


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--once", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true", help="忽略'没变化/失败冷却/次数上限',立即触发(调试用)")
    p.add_argument("--manual", action="store_true", help="工作台手动点击立即运行(不受 自动执行=false 限制)")
    a = p.parse_args()
    if a.once:
        chain(a.dry_run, a.force or a.manual, a.manual)
        return
    gap = int(db.CFG.get("监测间隔秒", 300))
    print(f"开始监测,每 {gap} 秒检查一次。Ctrl+C 停止。")
    while True:
        try:
            chain(a.dry_run, a.force)
        except SystemExit:
            pass
        except Exception as e:
            print(f"[{stamp()}] 监测出错:{e}")
        time.sleep(gap)


if __name__ == "__main__":
    main()
