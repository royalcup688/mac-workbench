"""从本地只读文件汇总任务。网页只读快照，磁盘扫描和远端读取各自定时运行。"""
import hashlib
import json
import logging
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from 工作台文件 import display_name, reply_items, waiting_fields

DAY = 86400
EDGE = 384 * 1024
ACTIVE_WINDOW = 15 * 60
SESSION_CACHE = {}
SNAPSHOT = {}
REMOTE = {}
STATE_LOCK = threading.Lock()
log = logging.getLogger(__name__)


def timestamp(value):
    if isinstance(value, (int, float)):
        return value / 1000 if value > 10**11 else value
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return 0


def sentence(value):
    for line in str(value or "").splitlines():
        line = line.strip().lstrip("# ").strip()
        if line:
            return re.split(r"[。！？]|(?<=[.!?])\s", line, maxsplit=1)[0][:180]
    return ""


def task_summary(value, cwd):
    if not isinstance(value, str) or value.lstrip().startswith(("# AGENTS.md", "<environment_context", "<INSTRUCTIONS")):
        return ""
    reference = None
    for line in value.splitlines():
        line = line.strip()
        line = re.sub(r"^(?:请)?(?:先)?(?:读|阅读)[^。！？!?\n]*?(?:规则|规矩|AGENTS\.md)[^。！？!?\n]*?(?:照做|遵守)[。.!！，, ]*", "", line, flags=re.I).strip()
        if not line:
            continue
        ref = re.match(r"^(?:请)?(?:先)?(?:读|阅读)\s*[`「\"]?(.+?\.(?:md|txt))[`」\"]?\s*[，,。 ]*(?:并|然后)?照做[。.!！ ]*$", line, re.I)
        if not ref:   # “再读 某某任务.md，照里面写的做……”：用那份任务单的标题
            ref = re.match(r"^(?:再|然后)\s*(?:读|阅读)\s*[`「\"]?(.+?\.(?:md|txt))[`」\"]?\s*[，,]\s*(?:照|[按依]\s*(?:里面|它|任务单))", line, re.I)
        if not ref:
            ref = re.fullmatch(r'(?:请)?(?:读|阅读)?\s*["「]?([^\n"「」]+?\.(?:md|txt))["」]?[。 ]*', line, re.I)
        if ref:
            reference = Path(cwd) / ref[1].strip()
            continue
        return sentence(line)
    if reference and reference.is_file():
        try:
            with reference.open("rb") as f:
                lines = f.read(16384).decode("utf-8", "replace").splitlines()
            title = next((s for s in lines if s.startswith("# ")), "")
            if title:
                return sentence(title)
        except OSError:
            pass
    return reference.stem if reference else ""



def events(path, size):
    with path.open("rb") as f:
        if size <= 2 * EDGE:
            blocks = [f.read(2 * EDGE)]
        else:
            head = f.read(EDGE).rsplit(b"\n", 1)[0]
            f.seek(-EDGE, 2)
            tail = f.read(EDGE).partition(b"\n")[2]
            blocks = [head, tail]
        for block in blocks:
            for line in block.splitlines():
                try:
                    event = json.loads(line)
                    if isinstance(event, dict) and isinstance(event.get("payload"), dict):
                        yield event
                except (UnicodeError, ValueError):
                    continue


def permission(payload):
    policy = payload.get("sandbox_policy") or payload.get("sandbox_mode") or {}
    mode = policy.get("type") if isinstance(policy, dict) else policy
    if mode in ("workspace-write", "danger-full-access"):
        return "可写"
    if mode == "read-only":
        return "只读"
    profile = payload.get("permission_profile") or {}
    if profile.get("type") == "disabled":
        return "可写"
    entries = (profile.get("file_system") or {}).get("entries")
    if isinstance(entries, list):
        return "可写" if any(x.get("access") == "write" for x in entries) else "只读"
    return ""


def parse_session(path, stat):
    task = {"kind": "Codex", "cwd": "", "summary": "", "effort": "", "access": "", "start": 0}
    is_exec = False
    usage = {}
    finished = []
    last_reply = ""
    for event in events(path, stat.st_size):
        kind, p = event.get("type"), event["payload"]
        at, event_type = timestamp(event.get("timestamp")), p.get("type")
        if kind == "session_meta":
            is_exec = p.get("originator") == "codex_exec"
            task["cwd"] = p.get("cwd") or ""
            task["sid"] = p.get("id") or ""
        elif kind == "turn_context":
            task.update(cwd=p.get("cwd") or task["cwd"], effort=p.get("effort") or task["effort"],
                        access=permission(p) or task["access"])
        elif kind == "event_msg" and event_type == "token_count":
            limits = p.get("rate_limits") or {}
            for key in ("secondary", "primary"):
                window = limits.get(key) or {}
                if window.get("window_minutes", 10080 if key == "secondary" else 0) == 10080 and isinstance(window.get("used_percent"), (int, float)):
                    usage = {"percent": window["used_percent"], "reset": timestamp(window.get("resets_at")) or None, "checked": at}
                    break
        elif kind == "event_msg" and event_type == "task_started":
            task.update(start=timestamp(p.get("started_at")) or at, summary="")
            last_reply = ""
        elif (kind == "response_item" and event_type == "message" and p.get("role") in ("user", "assistant")):
            content = "\n".join(x.get("text", "") for x in p.get("content", []) if isinstance(x, dict))
            if p["role"] == "user" and not task["summary"]:
                task["summary"] = task_summary(content, task["cwd"])
            elif p["role"] == "assistant":
                last_reply = sentence(content)
        elif kind == "event_msg" and event_type == "user_message" and not task["summary"]:
            task["summary"] = task_summary(p.get("message"), task["cwd"])
        elif kind == "event_msg" and event_type == "item_completed":
            item = p.get("item") or {}
            if item.get("type")=="UserMessage" and not task["summary"]:
                content = "\n".join(c["text"] for c in item.get("content",[]) if isinstance(c.get("text"),str))
                task["summary"] = task_summary(content,task["cwd"])
        elif kind == "event_msg" and event_type == "task_complete":
            end = timestamp(p.get("completed_at")) or at
            start = timestamp(p.get("started_at")) or task["start"]
            finished.append(dict(task, start=start, end=end, duration=max(0, end-start) if start else None,
                                 reply=sentence(p.get("last_agent_message")) or last_reply,
                                 detail=str(p.get("last_agent_message") or "")[:2000]))
            task.update(start=0)
        elif kind == "event_msg" and event_type == "turn_aborted":
            task.update(start=0)
    return task if is_exec and task["start"] else None, finished if is_exec else [], usage


def codex_sessions(directory, now):
    running, done, latest, seen = [], [], {}, set()
    for path in directory.glob("*/*/*/*.jsonl"):
        try:
            st = path.stat()
            if st.st_mtime < now - 3 * DAY:
                continue
            seen.add(path)
            stamp = (st.st_mtime_ns, st.st_size)
            if path not in SESSION_CACHE or SESSION_CACHE[path][0] != stamp:
                SESSION_CACHE[path] = (stamp, parse_session(path, st))
            task, finished, usage = SESSION_CACHE[path][1]
            if task and st.st_mtime >= now - ACTIVE_WINDOW:
                running.append(dict(task, duration=max(0, now-task["start"])))
            done.extend(dict(item) for item in finished if item["end"] >= now - DAY)
            if usage.get("checked", 0) > latest.get("checked", 0):
                latest = usage
        except (OSError, ValueError, TypeError):
            log.exception("读取会话失败 %s", path)
    for path in SESSION_CACHE.keys() - seen:
        del SESSION_CACHE[path]
    return running, done, latest


def owner_task(flows, cwd, at):
    """Codex 的活是帮哪件任务干的：同一个项目里，活开始那一刻正在办的那件（有几件就取开始最晚的）。"""
    if not cwd or not at:
        return None
    here, best = Path(cwd), None
    for project, data in flows:
        if here != project and project not in here.parents:
            continue
        for t in [data.get("当前任务"), *data.get("待续任务", []), *data.get("以往任务", [])]:
            if t and t.get("开始") and t["开始"] <= at <= (t.get("结束") or float("inf")) and (not best or t["开始"] > best["开始"]):
                best = t
    return best


def name_rows(doing, done, flows, codex_names=None):
    """清单里的名字和「项目」页对上：对话办着某件任务就用任务名；Codex 帮某件任务干的活归到那件任务，做完不再单列。"""
    bound = {}
    for _, data in flows:
        for t in [data.get("当前任务"), *data.get("待续任务", [])]:
            if t and t.get("状态") != "完成" and t.get("Claude对话"):
                bound[t["Claude对话"]] = t
    for row in doing:
        if row["kind"] == "Claude" and row.get("sid") in bound:
            t = bound[row["sid"]]
            row.update(summary=t["名称"], tid=t.get("任务编号") or "")
        elif row["kind"] == "Codex":
            if codex_names and row.get("sid") in codex_names:
                row["summary"] = "Codex 帮忙：" + codex_names[row["sid"]]
                continue
            t = owner_task(flows, row.get("cwd"), row.get("start"))
            row.update(summary="Codex 帮忙：" + t["名称"] if t else "Codex：" + (row.get("summary") or "没写任务名的活"))
    kept = []
    for row in done:
        if row["kind"] == "Codex":
            if owner_task(flows, row.get("cwd"), row.get("start") or row.get("end")):
                continue      # 它那件任务自己会显示，不再单列一条
            if codex_names and row.get("sid") in codex_names:
                row["summary"] = "Codex 帮忙：" + codex_names[row["sid"]]
            else:
                row["summary"] = "Codex：" + (row.get("summary") or "没写任务名的活")
        kept.append(row)
    done[:] = kept


def task_target(project, task):
    return {"path":str(project), "key":task.get("任务编号") or str(task["开始"])+":"+task["名称"]}


def codex_target(project, task):
    if task.get("对话归属待核"):
        return {"chatReason":"工作台认不准这件事是哪条 Codex 对话，不能在这里回复。请到 Codex 里回复。"}
    if not task.get("Codex对话"):
        return {"chatReason":"工作台还没认出这件事是哪条 Codex 对话，暂时不能在这里看和回。"}
    return {"chatTarget":task_target(project,task)}


def collect(projects, host, data_dir, sessions, claude, now=None, label=None, assistant="Claude", codex_status=None):
    now = time.time() if now is None else now
    doing, done, codex = codex_sessions(sessions, now)
    waiting = []
    for c in claude:
        if c.get("busy") or c.get("waiting"):
            row = dict(kind="Claude", cwd=c["cwd"], sid=c.get("id", ""), name=c["name"],
                       summary=c["name"], note=c.get("waiting") or "")
            if c.get("start"):
                row["start"] = c["start"]
            if c.get("due"):
                row["due"] = c["due"]           # 定好的时间：清单里写“约多久后接着做”
            doing.append(row)
    flows = []
    incomplete = False
    for project in projects:
        f = Path(project) / "流程进度.json"
        try:
            data = json.loads(f.read_text("utf-8"))
        except FileNotFoundError:
            incomplete |= f.is_symlink()
            continue
        except (OSError, ValueError):
            incomplete = True
            continue
        flows.append((Path(project), data))
        for t in [data.get("当前任务"), *data.get("待续任务", []), *data.get("以往任务", [])]:
            if not t:
                continue
            row = dict(kind="流程", cwd=str(project), summary=t["名称"], start=t.get("开始"), tid=t.get("任务编号") or "")
            if assistant=="Codex":
                row.update(codex_target(project,t))
            if t["状态"] == "完成" and (t.get("结束") or 0) >= now - DAY:
                done.append(dict(row, end=t["结束"], card=t.get("结果卡") or {}))
            elif t["状态"] != "完成":
                sid = t.get("Claude对话") or ""
                items = reply_items(t, now, assistant)
                thread = t.get("Codex对话")
                state = codex_status(thread) if assistant=="Codex" and not items and thread and codex_status else None
                # 流程自己仍在办，暂时核实不了对话时保留任务和原因。
                uncertain = (t is data.get("当前任务") and t["状态"]=="进行中" and
                             (not thread or t.get("对话归属待核") or state in ("unavailable","unknown","missing")))
                if assistant=="Codex" and not items and (state=="busy" or uncertain):
                    step = (t.get("步骤") or {}).get(str(t.get("当前步骤"))) or {}
                    doing.append(dict(row, start=step.get("开始") or row["start"]))
                for item, prompt in items:
                    waiting.append(dict(row, prompt=prompt, sid=sid, ready=bool(item and item["类型"] != "决定"),
                                        **waiting_fields(t, item)))
    codex_names = {}
    if assistant=="Codex":
        by_thread = {}
        for project, data in flows:
            for task in [data.get("当前任务"), *data.get("待续任务",[]), *data.get("以往任务",[])]:
                if task and task.get("Codex对话"):
                    by_thread.setdefault(task["Codex对话"],[]).append((project,task))
        for row in doing + done:
            if row["kind"]!="Codex":
                continue
            sid = row.get("sid")
            matches = by_thread.get(sid,[])
            if len(matches)==1:
                row.update(codex_target(*matches[0]))
                if "chatTarget" in row:
                    codex_names[sid] = matches[0][1]["名称"]
            elif incomplete or matches or owner_task(flows,row.get("cwd"),row.get("start")):
                row["chatReason"]="工作台认不准这条对话是在办哪件事，不能在这里回复。请到 Codex 里回复。"
            elif sid:
                key = hashlib.sha256(("now-row:"+sid+":"+str(row.get("start"))).encode()).hexdigest()
                row["chatTarget"]={"row":key}
            else:
                row["chatReason"]="工作台认不出这条对话，不能在这里回复。请到 Codex 里回复。"
    name_rows(doing, done, flows, codex_names)
    try:
        usage = json.loads((data_dir / "Claude用量.json").read_text("utf-8"))
        usage["stale"] = now - usage["核对时间"] > 7200
    except (OSError, ValueError, KeyError, TypeError):
        usage = {}
    return {"host": host, "label": display_name(host, label), "checked": now, "doing": doing, "waiting": waiting, "done": done,
            "claudeUsage": usage, "codexUsage": codex}


def snapshot_defaults(data):
    snapshot = dict(data, label=data.get("label") or display_name(data.get("host")),
                    waiting=[{"tid": "", "iid": "", "round": "", "advice": [], **row} for row in data["waiting"]])
    for key in ("doing", "done"):
        snapshot[key] = [{"tid": "", **row} if row.get("kind") == "流程" else row for row in data.get(key, [])]
    usage = data.get("codexUsage")
    if usage and not usage.get("reset"):
        snapshot["codexUsage"] = dict(usage, reset=None)
    return snapshot


def read_peer(peer, fresh=False):
    host = peer["ssh主机名"]
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", host):
        raise ValueError("主机名无效")
    prefix = "WORKBENCH_FRESH_NOW=1 " if fresh else ""
    cmd = f'cd "$HOME/本机工作台" && {prefix}/bin/bash 启动器.sh --现在'
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o",
                             "StrictHostKeyChecking=yes", host, cmd], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=18, check=True)
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not all(isinstance(data.get(k), list) for k in ("doing", "waiting", "done")):
        raise ValueError("远端数据不完整")
    return snapshot_defaults(data)


def refresh_peer(peer, fresh=False):
    with STATE_LOCK:
        if REMOTE.get("peer") != peer:
            REMOTE.clear()
            REMOTE["peer"] = peer
        request = object()
        REMOTE["request"] = request
    if not peer:
        return
    try:
        data = read_peer(peer, fresh=True) if fresh else read_peer(peer)
        with STATE_LOCK:
            previous = REMOTE.get("data") or {}
            if REMOTE.get("peer") != peer or data.get("checked", 0) < previous.get("checked", 0):
                return
            name = peer.get("名字") or peer["ssh主机名"]
            REMOTE.update(data=dict(data, host=name, local=False, label=display_name(name, peer.get("显示名"))),
                          success=time.time(), offline=False)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        log.exception("另一台工作台暂时连不上")
        with STATE_LOCK:
            # 发完回复后的那次补读读不到不算连不上：平常每分钟那一次才说了算
            if not fresh and REMOTE.get("request") is request:
                REMOTE["offline"] = True


def start(local, peer):
    def loop(action, interval):
        while True:
            try:
                action()
            except Exception:
                log.exception("更新现在栏失败")
            time.sleep(interval)
    for action, seconds in ((local, 10), (lambda: refresh_peer(peer()), 60)):
        threading.Thread(target=loop, args=(action, seconds), daemon=True).start()


def combined():
    with STATE_LOCK:
        sources = [dict(SNAPSHOT)] if SNAPSHOT else []
        if REMOTE.get("data"):
            sources.append(dict(REMOTE["data"], stale=REMOTE.get("offline", False)))
        newest = max((s["codexUsage"] for s in sources if s.get("codexUsage")),
                     key=lambda u:u["checked"], default={})
        return {"computers": sources, "codexUsage": newest, "offline": (REMOTE.get("peer") or {}).get("名字") if REMOTE.get("offline") else None,
                "lastConnected": REMOTE.get("success"),
                "usageRefresh": bool(SNAPSHOT and (SNAPSHOT.get("claudeUsage") or {}).get("核对时间"))}   # 本机记着 Claude 额度，才给「立即更新」
