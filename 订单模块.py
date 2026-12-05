"""为本机工作台读取订单后台摘要。订单操作始终由原工作台处理。"""
import json
import logging
import re
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

NAME = "订单写出工作台"
PROJECT = Path.home() / "Developer/Core" / NAME
BASE = "http://127.0.0.1:18868"
LOCK = threading.Lock()
cached = None
checked = 0
refreshing = False


def registration(settings):
    return next((entry for entry in settings.get("本机模块", [])
                 if isinstance(entry, dict) and (entry.get("root") == str(PROJECT) or entry.get("name") == NAME)), None)


def available():
    return (PROJECT / "工作台模块.json").is_file() and (PROJECT / (NAME + ".app")).is_dir()


def add(settings):
    if not available():
        return False
    if registration(settings) is None:
        settings.setdefault("本机模块", []).append(dict(root=str(PROJECT), name=NAME, icon="📦",
            statusHash="59b92139920c6860b644b434fd54df1769f4c4ecde506d03e36e51dce8e600c6"))
    return True


def run_summary(key, task, schedule):
    started = task.get("lastRunAt")
    finished = task.get("lastFinishedAt")
    state = task.get("lastStatus")
    active = (schedule.get("active") or {}).get("key") == key
    counts = {}
    # The scheduler stores its verified per-run totals in lastMessage.
    # A new start resets the message but may retain the previous finish time.
    if active or state == "running":
        result = "running"
    elif "lastRunAt" in task and started is None and state is None:
        result = "never"
    else:
        result = "unknown"
        if (isinstance(started, int) and isinstance(finished, int) and finished >= started > 0
                and isinstance(task.get("lastMessage"), str)):
            message = task["lastMessage"]
            if key == "bobo" and state == "completed":
                match = re.match(r"^本轮新增 ([0-9]+) 条，已有编号跳过 ", message)
                if match:
                    counts = {"created": int(match[1])}
            elif key == "shipping" and state in ("completed", "failed", "uncertain", "partial"):
                match = re.fullmatch(r"本轮回填 ([0-9]+) 条，处理失败 ([0-9]+) 条，待复核 ([0-9]+) 条", message)
                if match:
                    counts = dict(zip(("written", "failed", "review"), map(int, match.groups())))
        if counts:
            result = "reported"
    summary = {"startedAt": started, "result": result, "counts": counts}
    if key == "bobo":
        summary.update(enabled=task.get("enabled"), nextRunAt=task.get("nextRunAt"),
                       queued=any(job.get("key") == key for job in schedule.get("queue") or []),
                       quietHours=schedule.get("quietHours"))
    return summary


def read_status():
    client = build_opener(ProxyHandler({}))

    def read(url, headers=None):
        with client.open(Request(url, headers=headers or {}), timeout=2) as result:
            return json.load(result)

    bootstrap = read(BASE + "/api/bootstrap")
    if bootstrap.get("applicationId") != "local-shipping-sync":
        raise ValueError("订单后台身份不符")
    schedules = read(BASE + "/api/schedules", {"X-Local-Token": bootstrap["token"]})
    tasks = schedules["tasks"]
    warnings = []
    try:
        if read("http://127.0.0.1:17838/health").get("app") != "shanghai-bobo-local":
            raise ValueError("登记后台身份不符")
    except (OSError, URLError, ValueError):
        logging.exception("波波仓登记后台未连接")
        warnings.append(dict(task="bobo-health", text="波波仓登记后台未连接，请打开详情恢复后台。"))
    titles = {"bobo": "波波仓登记", "shipping": "发货单号同步"}
    for key, title in titles.items():
        if tasks[key].get("lastStatus") in {"failed", "uncertain", "interrupted", "partial"}:
            warnings.append(dict(task=key, startedAt=tasks[key].get("lastRunAt"), text=title + "未完成，请打开详情核对本轮记录。", raw=tasks[key].get("lastMessage") or ""))
    if schedules.get("error") and not warnings:
        warnings.append(dict(text="订单定时任务未完成，请打开详情查看本轮记录。", raw=str(schedules["error"])))
    busy = (schedules.get("active") or {}).get("key")
    if busy in titles:
        label = titles[busy] + "运行中"
    elif schedules.get("queue"):
        label = "有任务排队"
    else:
        count = sum(tasks[key]["enabled"] is True for key in titles)
        label = ["两项定时已暂停", "已启用一项定时", "两项定时已启用"][count]
    runs = {key: run_summary(key, tasks[key], schedules) for key in titles}
    return {"label": label, "warnings": warnings, "online": True, "runs": runs}


def update():
    global cached, checked, refreshing
    try:
        result = read_status()
    except HTTPError as exc:
        logging.exception("订单后台拒绝读取状态")
        reason = "订单状态读取未完成，授权已失效。请打开详情重新登录或授权，再刷新。" if exc.code in (401, 403) else "订单状态读取未完成，请打开详情检查后台连接。"
        result = {"label": "状态读取失败", "warnings": [reason], "online": False}
    except (OSError, URLError, KeyError, TypeError, ValueError):
        logging.exception("读取订单状态失败")
        result = {"label": "状态读取失败", "warnings": ["读不到订单后台，请打开详情重试连接。"], "online": False}
    finally:
        with LOCK:
            if 'result' in locals():
                result["lastSuccess"] = time.time() if result["online"] else (cached or {}).get("lastSuccess")
                cached = result
            checked = time.monotonic()
            refreshing = False


def info(settings):
    global refreshing
    added = registration(settings) is not None
    with LOCK:
        if added and not refreshing and (cached is None or time.monotonic() - checked > 15):
            refreshing = True
            threading.Thread(target=update, daemon=True).start()
        return {"root": registration(settings)["root"] if added else str(PROJECT), "added": added, "available": available(), "status": cached if added else None}


def merge_warnings(probe, status):
    """旧状态程序只给标题，新程序可直接给任务和开始时间。每轮保留一条可操作的提醒。"""
    titles = {"bobo": "波波仓登记", "shipping": "发货单号同步"}
    messages = {}
    for raw in [*probe, *(status or {}).get("warnings", [])]:
        w = dict(raw) if isinstance(raw, dict) else {"text": str(raw)}
        detail = str(w.pop("raw", "")) + " " + w.get("text", "")
        task = w.get("task") or next((k for k, title in titles.items()
                                     if k == w.get("ref") or k in detail.lower() or title[:2] in detail), None)
        run = ((status or {}).get("runs") or {}).get(task, {})
        started = w.get("startedAt") or run.get("startedAt")
        permission = bool(re.search(r"权限|授权|凭证.*过期|登录.*失效|(?:token|permission).*expir|unauthorized|forbidden|401|403", detail, re.I))
        network = bool(re.search(r"network|timeout|connection|fetch failed|errno|urlopen|断网", detail, re.I))
        key = (task, started) if task else ("权限" if permission else w.get("text"))
        w.setdefault("level", "wait")
        if permission or network or not re.search("[一-龥]", w.get("text", "")):
            logging.warning("订单提醒 %s", detail)
            label = titles.get(task, "订单状态读取" if "状态读取" in detail else "订单操作")
            w["text"] = (label + "未完成，授权已失效。请在详情重新登录或授权，再重试本轮操作。" if permission
                         else label + "未完成。请打开详情，检查后台连接后重试。")
        if task or permission or "详情" in w["text"]:
            w["action"] = "orders"
        if key not in messages or permission:
            messages[key] = w
    expired = [k for k,v in messages.items() if "授权已失效" in v["text"]]
    if len(expired) > 1:
        operations = list(dict.fromkeys(messages[k]["text"].split("未完成")[0] for k in expired))
        first = messages[expired[0]]
        first["text"] = "、".join(operations) + "未完成，授权已失效。请在详情重新登录或授权，再重试这些操作。"
        for key in expired[1:]:
            del messages[key]
    return list(messages.values())
