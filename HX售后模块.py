"""Mac16 工作台内的 HX 界面。业务操作只交给已有客户端命令。"""
import fcntl
import json
import os
import re
import subprocess
import threading
from pathlib import Path

ROOT = Path.home() / "Library/Application Support/HXAfterSales/runtime"
BATCH = re.compile(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{8}")
LABELS = {"preview": "立即核对", "check-source": "检查来源", "login-wps": "登录 WPS",
          "refresh-status": "刷新源表状态", "apply": "提交已审核计划", "schedule-set": "保存时间",
          "schedule-pause": "暂停定时", "schedule-enable": "启用定时"}
CONFIRM = {"apply", "refresh-status", "schedule-set", "schedule-enable", "schedule-pause"}
CSVS = ("details.csv", "target-plan.csv", "target-comparison.csv")
GUARD = threading.RLock()
process = None
job = {"action": "", "message": "", "loginReady": False, "failed": False}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def available():
    return all((ROOT / name).is_file() for name in
               ("bin/desktop-bridge.py", ".venv/bin/python", "config.json", "工作台内页.html"))


def business_busy():
    lock = ROOT.parent / "run.lock"
    if lock.exists():
        with lock.open("rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    return False


def report_dir(key):
    if key == "latest":
        folder = ROOT / "data/latest"
    elif isinstance(key, str) and BATCH.fullmatch(key):
        folder = ROOT / "data/runs" / key
    else:
        raise ValueError("报告编号有误，请重新打开核对记录。")
    if folder.resolve() != folder:
        raise ValueError("报告位置已变动，请核对保存位置。")
    return folder


def current_report(state):
    batch = state.get("last_run")
    if not batch:
        return "", {}
    for key in (batch, "latest"):
        folder = report_dir(key)
        if (folder / "report.json").is_file():
            report = read_json(folder / "report.json")
            if report.get("批次号") == batch:
                return key, report
    return "", {}


def review(state):
    key, report = current_report(state)
    if not (key and key != "latest" and report.get("模式") == "preview"
            and not report.get("失败代码") and report.get("来源快照", {}).get("fresh_online")):
        return {}
    path = report_dir(key) / "plan.json"
    if not path.is_file():
        return {}
    plan = read_json(path)
    sha = plan.get("plan_sha256", "")
    if not plan.get("changes") or not re.fullmatch("[a-f0-9]{64}", sha) or sha != report.get("计划指纹"):
        return {}
    rows = [[c["before"]["shop"], c["before"]["original_no"], c["record_id"],
             c["before"]["check_date"], c["desired"]["check_date"], c["before"]["status"], c["desired"]["status"]]
            for c in plan["changes"]]
    return {"batch": key, "hash": sha, "rows": rows}


def state_data():
    if not available():
        raise ValueError("HX 运行文件不齐，请检查本机的售后核对安装目录。")
    s = read_json(ROOT / "data/state.json") if (ROOT / "data/state.json").exists() else {}
    key, r = current_report(s)
    schedule = read_json(ROOT / "config.json")["schedule"]
    with GUARD:
        progress = dict(job)
    loaded = subprocess.run(["/bin/launchctl", "print", f"gui/{os.getuid()}/local.hx-aftersales.sync"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4).returncode == 0
    return {"report": key, "batch": s.get("last_run"), "result": s.get("last_result"),
            "stats": r.get("核对统计", {}), "comparison": r.get("两表对照", {}).get("counts", {}),
            "sourceTime": s.get("last_online_source_success"), "syncTime": s.get("last_successful_sync"),
            "wpsTime": s.get("last_source_status_success"), "schedule": {k: schedule[k] for k in ("enabled", "mode", "times")}, "loaded": loaded,
            "reviewable": bool(key and key != "latest" and r.get("模式") == "preview" and not r.get("失败代码")
                               and r.get("来源快照", {}).get("fresh_online")
                               and r.get("核对统计", {}).get("planned_target_records") and (report_dir(key) / "plan.json").is_file()),
            "busy": business_busy(), "job": progress}


def history():
    rows, seen = [], set()
    runs = ROOT / "data/runs"
    keys = (["latest"] + sorted((p.name for p in runs.iterdir() if BATCH.fullmatch(p.name)), reverse=True)
            if runs.is_dir() else ["latest"])
    for key in keys:
        path = report_dir(key) / "report.json"
        if path.is_file():
            r = read_json(path)
            if r["批次号"] not in seen:
                seen.add(r["批次号"])
                rows.append({"key": key, "batch": r["批次号"], "time": r.get("开始时间"), "status": r["状态"],
                             "updated": r.get("已更新目标数"), "verified": r.get("回读通过数")})
    return sorted(rows, key=lambda r: r["batch"], reverse=True)


def watch(proc, action):
    global process
    tail = b""
    prompt = "登录完成且能看到指定表格后".encode()
    while True:
        chunk = os.read(proc.stdout.fileno(), 4096)
        if not chunk:
            break
        tail = (tail + chunk)[-65536:]
        if action == "login-wps" and prompt in tail:
            with GUARD:
                if not proc.stdin.closed:
                    job["loginReady"] = True
            tail = b""
    code = proc.wait()
    msg = LABELS[action] + "已完成。"
    if code:
        msg = LABELS[action] + "未完成，请查看最近报告。"
        if b"BUSY" in tail:
            msg = "已有核对任务在运行，请等它结束。"
        elif action == "login-wps":
            msg = "WPS 登录未完成或已取消，可重新登录。"
        elif action.startswith("schedule-"):
            msg = "定时设置未完成，请检查时间和当前定时状态。"
    with GUARD:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
        proc.stdout.close()
        job.update(action="", loginReady=False, message=msg, failed=bool(code))
        process = None


def action(body):
    global process
    name = body.get("action")
    with GUARD:
        if name in ("login-done", "login-cancel"):
            if process is None or job["action"] != "login-wps" or process.stdin.closed:
                raise ValueError("当前没有等待确认的登录。")
            if name == "login-done":
                if not job["loginReady"]:
                    raise ValueError("请等待 WPS 登录窗口准备好。")
                process.stdin.write(b"\n")
                process.stdin.flush()
            process.stdin.close()
            job["loginReady"] = False
            return
        if name not in LABELS:
            raise ValueError("无法识别这项操作，请重新进入售后核对。")
        if process is not None or business_busy():
            raise ValueError("已有核对任务在运行，请等它结束。")
        if name in CONFIRM and body.get("confirmed") is not True:
            raise ValueError("请先核对并确认本次操作。")
        args = []
        if name == "apply":
            plan = review(read_json(ROOT / "data/state.json"))
            if not plan or (plan["hash"], plan["batch"]) != (body.get("hash"), body.get("batch")):
                raise ValueError("本次计划已变化，请重新核对并审核。")
            args = ["--plan", plan["hash"]]
        if name == "schedule-set":
            times = body.get("times")
            if (not isinstance(times, list) or not 1 <= len(times) <= 8
                or not all(isinstance(t, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t) for t in times)
                or len(times) != len(set(times))):
                raise ValueError("每天可设置 1 至 8 个不重复的时间，例如 02:00 14:00。")
            args = ["--times", *times]
        process = subprocess.Popen([str(ROOT / ".venv/bin/python"), "-Bu", str(ROOT / "bin/desktop-bridge.py"),
                                    name, *args], cwd=ROOT, stdin=subprocess.PIPE if name == "login-wps" else subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                                   env={**os.environ, "TZ": "Asia/Shanghai"})
        job.update(action=name, message="正在" + LABELS[name] + "…", loginReady=False, failed=False)
        threading.Thread(target=watch, args=(process, name), daemon=True).start()


def dispatch(body, checked_open):
    op = body.get("op")
    try:
        if op == "state":
            return {"ok": True, **state_data()}
        if op == "history":
            return {"ok": True, "rows": history()}
        if op == "review":
            plan = review(read_json(ROOT / "data/state.json"))
            if not plan:
                raise ValueError("当前没有可提交的在线核对计划。")
            return {"ok": True, **plan}
        if op == "folder":
            return checked_open([str(ROOT / "data")])
        if op == "help":
            return {"ok": True, "html": (ROOT / "docs/桌面客户端使用说明.html").read_text(), "files": []}
        if op in ("report", "csv"):
            folder = report_dir(body.get("key"))
            metadata = read_json(folder / "report.json")
            if metadata["批次号"] != body.get("batch"):
                raise ValueError("这份报告已更新，请返回核对记录重新打开。")
            if op == "report":
                return {"ok": True, "html": (folder / "report.html").read_text(),
                        "files": [f for f in CSVS if (folder / f).is_file()]}
            name = body.get("file")
            if name not in CSVS or not (folder / name).is_file():
                raise ValueError("这份报告没有该表格。")
            return checked_open(["-R", str(folder / name)])
        if op == "action":
            action(body)
            return {"ok": True}
        raise ValueError("无法识别这项操作。")
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        msg = str(exc) if type(exc) is ValueError else "无法读取或执行这项操作，请核对 HX 运行文件及最近报告。"
        return {"ok": False, "msg": msg}
