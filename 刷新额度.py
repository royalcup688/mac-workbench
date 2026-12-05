"""工作台额度区「立即更新」按钮：让命令行版 Claude 用最强型号回一个字，从它附带的额度信息里读出三项，记进 Claude用量.json。"""
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

BASE = Path(__file__).resolve().parent
LOCK = threading.Lock()
MODEL = "claude-fable-5-2"   # 只有用最强型号回话时，才会带上「最强型号每周」这一项
CANDIDATES = (
    Path.home() / "Library/Application Support/ClaudeNetworkGuard/bin/claude",
    Path.home() / ".local/bin/claude",
)


def find_claude():
    for p in CANDIDATES:
        if p.exists() and os.access(p, os.X_OK):
            return str(p)
    return shutil.which("claude")


def parse(output):
    """从命令行版 Claude 的逐行输出里取最后一条额度信息，返回三项（百分比、重置时间）；缺一项就报错。"""
    info = None
    for line in output.splitlines():
        line = line.strip()
        if '"rate_limit_event"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "rate_limit_event" and isinstance(event.get("rate_limit_info"), dict):
            info = event["rate_limit_info"]
    windows = (info or {}).get("unifiedWindows") or {}
    model = [k for k in windows if k.startswith("seven_day_") and k != "seven_day"]
    if "five_hour" not in windows or "seven_day" not in windows or len(model) != 1:
        found = "、".join(windows) or "没有"
        raise ValueError(f"没读全三项额度（读到：{found}）")
    result = {}
    for name, key in (("5小时", "five_hour"), ("每周", "seven_day"), ("Fable每周", model[0])):
        w = windows[key]
        pct, reset = w.get("utilization"), w.get("resetsAt")
        if not isinstance(pct, (int, float)) or not isinstance(reset, int) or not 0 <= pct <= 1:
            raise ValueError(f"{name}的额度格式不对")
        result[name] = round(pct * 100)
        result[name + "重置"] = reset
    return result


def record(values):
    args = [sys.executable, "-B", str(BASE / "流程.py"), "用量", "Claude",
            f"5小时={values['5小时']}", f"每周={values['每周']}", f"Fable每周={values['Fable每周']}",
            f"5小时重置={values['5小时重置']}", f"每周重置={values['每周重置']}",
            f"Fable每周重置={values['Fable每周重置']}"]
    r = subprocess.run(args, cwd=BASE, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    if r.returncode:
        raise ValueError("记下额度失败：" + (r.stdout + r.stderr).strip()[:200])


def refresh():
    """返回 {"ok": bool, "msg": str}，给页面直接显示。"""
    if not LOCK.acquire(blocking=False):
        return {"ok": False, "msg": "正在更新，请稍等几秒。"}
    try:
        claude = find_claude()
        if not claude:
            return {"ok": False, "msg": "这台电脑上没有 Claude 命令行，额度只能等整点自动更新。"}
        try:
            r = subprocess.run([claude, "-p", "只回复数字1", "--model", MODEL, "--max-turns", "1", "--tools", "",
                                "--output-format", "stream-json", "--verbose"],
                               cwd=BASE, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return {"ok": False, "msg": "Claude 两分钟没回应，额度没更新。过一会儿再点，或等整点自动更新。"}
        if "Not logged in" in r.stdout or "authentication_failed" in r.stdout:
            return {"ok": False, "msg": "命令行版 Claude 没登录了，额度没更新。请让 Claude 帮你重新登录。"}
        try:
            values = parse(r.stdout)
            record(values)
        except ValueError as e:
            return {"ok": False, "msg": f"{e}，额度没改。等整点自动更新会补上。"}
        return {"ok": True, "msg": f"额度已更新：5 小时 {values['5小时']}%，每周 {values['每周']}%，最强型号 {values['Fable每周']}%。"}
    finally:
        LOCK.release()


if __name__ == "__main__":
    print(json.dumps(refresh(), ensure_ascii=False))
