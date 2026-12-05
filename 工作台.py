#!/usr/bin/env python3
"""项目工作台

扫描本机的项目文件夹，列出能运行的程序、哪些正在运行，
并能在网页里一键启动、停止、查看日志、打开网页界面。

只用 Python 自带的功能，不需要安装任何东西。
运行方法：双击同文件夹里的「打开工作台.command」。
"""
import logging
from datetime import datetime
import 现在 as overview
import 工作台运行 as runtime
from 工作台文件 import SettingsError, display_name, read_settings, write_json
import glob
import hashlib
import http.client
import json
import math
import mimetypes
import os
import re
import secrets
import shlex
import signal
import socket
import sqlite3
from string import Template
import subprocess
import sys
import threading
import 工作台回复 as replies
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

BASE = Path(__file__).resolve().parent
import HX售后模块 as hx_panel
import 流程 as flow
import 刷新额度 as usage_refresh
DATA_DIR = flow.BASE
from 订单模块 import PROJECT as ORDER_PROJECT, add as add_order_module, info as order_module_info, merge_warnings

SETTINGS_FILE = DATA_DIR / "设置.json"
STATE_FILE = DATA_DIR / "运行记录.json"
LOG_DIR = DATA_DIR / "日志"
PAGE_FILE = BASE / "页面.html"
PORT = int(os.environ.get("WORKBENCH_PORT", "8765"))
TOKEN = secrets.token_hex(16)
INSTANCE_ID = hashlib.sha256(TOKEN.encode()).hexdigest()
LOCK = threading.RLock()

# 扫描规则
MAX_DEPTH = 3
SKIP_DIRS = {"node_modules", "venv", ".venv", "env", "__pycache__", "dist", "build",
             "site-packages", "tests", "test", "logs", "日志"}
PY_ENTRIES = ["app.py", "main.py", "run.py", "server.py", "start.py", "manage.py",
              "streamlit_app.py", "webui.py"]

DEFAULT_SETTINGS = {"扫描文件夹": [], "手动添加": [], "隐藏": [], "改名": {},
                    "分类顺序": [], "归类": {},
                    "项目归类": {}, "分类图标": {}}   # 项目归类：整个项目放进某个分类（项目名 -> 分类名）；分类图标：分类名 -> 表情   # 「记账同步」只在有飞书机器人的电脑上默认加（见 get_settings）

POPENS = {}      # 程序编号 -> 本次由工作台启动的进程对象
PENDING_RUNS = {}  # 程序编号 -> 已启动、但当时运行记录读写不了、还没补记上的那一条
PROGRAMS = {}    # 程序编号 -> 程序信息（扫描结果缓存）
SCAN_INFO = {"time": 0, "projects": [], "roots": []}

# ---------------------------------------------------------------- 「记账同步」里固定放的东西
BOT_DIR = BASE.parent / "飞书对账机器人"
BOT_LABEL = "com.duizhang.feishu-bot"
WEEKLY_DIR = Path("/Volumes/D/Claude项目/金蝶多主体/每周对账")
JD_DIR = WEEKLY_DIR.parent


def bash_cmd(fn):
    return f"/bin/bash {shlex.quote(fn)}"


def has_bookkeeping():
    """按本机设置显示记账同步。"""
    return get_settings().get("记账同步", False)


def presets():
    """这些程序不用扫描，固定出现在「记账同步」分类里（你可以移到别的分类）。"""
    if not has_bookkeeping():
        return []
    b, w = str(BOT_DIR), str(WEEKLY_DIR)
    cat = "记账同步"
    return [
        dict(name="飞书对账机器人", folder=b, command="", kind="后台服务", cat=cat,
             desc="在飞书里收文件、自动对账、发报告。电脑开着它就一直在后台待命。",
             label=BOT_LABEL, logfile="日志/机器人.log",
             start_script="② 启动机器人（并设为开机自启）.command",
             stop_script="③ 停止机器人（并取消开机自启）.command",
             covers=[(b, bash_cmd(n)) for n in ("① 填写飞书密钥.command",
                                                "② 启动机器人（并设为开机自启）.command",
                                                "③ 停止机器人（并取消开机自启）.command")],
             links=[["📁 机器人文件夹", b], ["📖 使用说明", str(BOT_DIR / "使用说明.txt")]]),
        dict(name="每周对账", folder=w, command=bash_cmd("① 双击运行_每周对账.command"), kind="脚本", cat=cat,
             desc="把「待导入」里的流水、得物账单拿来核对，出 Excel 报告。只看不改，不写飞书和金蝶。",
             verb="▶ 开始对账", conflict=True, countDir="待导入", latestDir="报告",
             links=[["📥 待导入", str(WEEKLY_DIR / "待导入")], ["📊 报告文件夹", str(WEEKLY_DIR / "报告")]]),
        dict(name="填写飞书密钥", folder=b, command="", kind="终端脚本", cat=cat, file="① 填写飞书密钥.command",
             desc="只有换了飞书应用或密钥时才用。点了会弹出一个窗口，让你粘贴 App ID 和 App Secret。",
             verb="打开填写窗口"),
        dict(name="待导入", folder=str(WEEKLY_DIR / "待导入"), command="", kind="文件夹", cat=cat),
        dict(name="对账报告", folder=str(WEEKLY_DIR / "报告"), command="", kind="文件夹", cat=cat),
        dict(name="已归档记录", folder=str(WEEKLY_DIR / "已归档记录"), command="", kind="文件夹", cat=cat),
        dict(name="金蝶多主体（总文件夹）", folder=str(JD_DIR), command="", kind="文件夹", cat=cat),
    ]


# ---------------------------------------------------------------- 文件读写
def load_json(path, default):
    try:
        return json.loads(Path(path).read_text("utf-8"))
    except Exception:
        return json.loads(json.dumps(default))


def save_json(path, data):
    if path == SETTINGS_FILE:
        read_settings(path)
    write_json(path, data)


def get_settings():
    try:
        return read_settings(SETTINGS_FILE)
    except SettingsError as exc:
        return dict(DEFAULT_SETTINGS, 设置错误=str(exc), 助手="Claude", 回复方式="复制回复")


def get_state(strict=False):
    """运行记录。strict：文件在却读不出来时报错（要往回写的地方用，免得把读不出来当成空的、整份盖掉）。"""
    if strict and STATE_FILE.exists():
        st = json.loads(STATE_FILE.read_text("utf-8"))
        if not isinstance(st, dict):
            raise ValueError("运行记录格式不对")
    else:
        st = load_json(STATE_FILE, {})
    if not isinstance(st, dict):
        st = {}
    for field in ("运行中", "上次端口", "上次结束"):
        if field not in st:
            st[field] = {}
        elif not isinstance(st[field], dict):
            if strict:
                raise ValueError("运行记录格式不对")
            st[field] = {}
    # 一条长得不对的记录只丢它自己，不拖垮整页
    st["运行中"] = {k: v for k, v in st["运行中"].items() if isinstance(v, dict) and type(v.get("pid")) is int}
    st["上次结束"] = {k: v for k, v in st["上次结束"].items() if isinstance(v, dict)}
    st["上次端口"] = {k: v for k, v in st["上次端口"].items()
                    if isinstance(v, list) and all(type(x) is int for x in v)}
    return st


# ---------------------------------------------------------------- 扫描
def computer_name():
    try:
        r = subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True, timeout=3)
        if r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return socket.gethostname()


def peer_label(peer):
    return display_name(peer.get("名字") or peer["ssh主机名"], peer.get("显示名")) if peer and peer.get("ssh主机名") else ""


def scan_roots(s):
    if s.get("设置错误"):
        return []
    roots = [r.strip() for r in s.get("扫描文件夹", []) if str(r).strip()]
    if roots:
        return [os.path.expanduser(r) for r in roots]
    cands = [Path.home() / "Claude项目"] + [Path(p) for p in sorted(glob.glob("/Volumes/*/Claude项目"))]
    return [str(p) for p in cands if p.is_dir()]


CODEX_DIR = Path.home() / ".codex"
_CODEX_PATHS = []   # 上次从 Codex 项目表读到的文件夹；这次读不了就沿用


def codex_project_paths():
    """Codex 应用里登记的项目文件夹（只读它自己的项目表）。"""
    def num(p):
        tail = p.stem.rsplit("_", 1)[-1]
        return int(tail) if tail.isdigit() else -1
    dbs = sorted(CODEX_DIR.glob("state_*.sqlite"), key=num)
    if dbs:
        try:
            con = sqlite3.connect(dbs[-1].as_uri() + "?mode=ro", uri=True, timeout=1)
            try:
                rows = con.execute("select path from project_roots").fetchall()
            finally:
                con.close()
            _CODEX_PATHS[:] = sorted({r[0] for r in rows if isinstance(r[0], str)})
        except (sqlite3.Error, OSError):
            pass
    return list(_CODEX_PATHS)


def codex_projects(roots):
    """在 Codex 里建过、但不在扫描文件夹第一层的项目（比如 /Volumes/D/京东运营），也列进项目进度。"""
    if not get_settings().get("纳入Codex项目"):
        return []
    def inside(p, base):
        return p == base or base in p.parents
    home, codex = Path.home().resolve(), CODEX_DIR.resolve()
    real_roots, taken = [], []
    for root in roots:
        try:
            r = Path(root).resolve()
            real_roots.append(r)
            taken += [p.resolve() for p in r.iterdir() if p.is_dir() and not excluded(p) and not p.name.startswith((".", "._"))]
        except OSError:
            pass
    out = []
    for raw in sorted(codex_project_paths(), key=len):
        p = Path(raw)
        try:
            if excluded(p) or not p.is_absolute() or not p.is_dir():
                continue
            real = p.resolve()
        except OSError:
            continue
        if (real == home or inside(real, codex) or any(inside(real, b) or inside(b, real) for b in real_roots)
                or any(inside(real, b) for b in taken)):
            continue
        taken.append(real)
        out.append(p)
    return sorted(out, key=lambda p: p.name)


def make_id(folder, command):
    return hashlib.sha1(f"{folder}|{command}".encode("utf-8")).hexdigest()[:10]


def new_prog(name, folder, command, kind, source, port=None, file=None):
    folder = str(Path(folder).resolve())
    key = "dir:" if kind == "文件夹" else (command or ("file:" + (file or "")))
    return {"id": make_id(folder, key), "name": name, "folder": folder, "command": command,
            "kind": kind, "source": source, "port": port, "file": file}


def find_python(start, stop):
    """优先用项目自带的 Python 虚拟环境（venv），没有就用系统的 python3。"""
    d = Path(start)
    stop = Path(stop)
    while True:
        for v in (".venv", "venv", "env"):
            py = d / v / "bin" / "python"
            if py.exists():
                return shlex.quote(str(py))
        if d == stop or d.parent == d:
            break
        d = d.parent
    return "python3"


def python_prog(path, proj):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read(300_000)
    except OSError:
        return None
    d = path.parent
    py = find_python(d, proj)
    fn = shlex.quote(path.name)
    label = proj.name if d == proj else d.name
    name = label if path.name in ("app.py", "main.py", "run.py", "start.py") else f"{label}（{path.stem}）"
    if re.search(r"^\s*(import|from)\s+streamlit", text, re.M):
        return new_prog(name, d, f"{py} -m streamlit run {fn} --server.headless true", "网页程序", "自动识别", port=8501)
    if path.name == "manage.py" and "django" in text:
        return new_prog(name, d, f"{py} manage.py runserver", "网页程序", "自动识别", port=8000)
    if "__main__" in text or "gradio" in text:
        if re.search(r"PySide|PyQt|tkinter|wx\b", text):
            kind = "桌面程序"
        elif re.search(r"flask|fastapi|uvicorn|gradio|http\.server|aiohttp", text, re.I):
            kind = "网页程序"
        else:
            kind = "程序"
        return new_prog(name, d, f"{py} {fn}", kind, "自动识别")
    return None


def excluded(path):
    return any(word in part for part in Path(path).parts for word in ("备份", "改前", "试跑", "旧版", "已下线_"))


def workbench_entry(path):
    path = Path(path)
    if path.name in {"打开工作台.command", "关闭工作台.command", "重启工作台.sh"}:
        return True
    if path.name not in {"启动器.sh", "打包.sh", "安装.command"}:
        return False
    try:
        with path.open("rb") as f:
            return "工作台".encode() in f.read(8192)
    except OSError:
        return False


def script_commands(body):
    """按命令检查参数；注释和 here-document 里的文字不参与判断。"""
    heredoc = None
    for line in body.replace("\\\n", " ").splitlines():
        if heredoc:
            if line.lstrip("\t") == heredoc:
                heredoc = None
            continue
        for expr in ('$(cd "$(dirname "$0")" && pwd)', '$(dirname "$0")', '$(dirname $0)'):
            line = line.replace(expr, "${WORKBENCH_SCRIPT_DIR}")
        lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|<>")
        lexer.whitespace_split = True
        try:
            words = list(lexer)
        except ValueError:
            continue
        command = []
        piped = False
        for i, word in enumerate([*words, ";"]):
            if word == "<<" and i+1 < len(words):
                heredoc = words[i+1].lstrip("-")
            if word not in (";", "&&", "||", "|", "&"):
                command.append(word)
                continue
            if command:
                yield command, piped
            command = []
            piped = word == "|"


def command_needs_terminal(path, project):
    """只看键盘 read 和直接调用的本项目 Python 脚本。"""
    cwd = path.parent.resolve()
    variables = {"WORKBENCH_SCRIPT_DIR": str(cwd)}
    loops = []
    try:
        for args, piped in script_commands(path.read_text("utf-8")):
            args = [Template(word).safe_substitute(variables) for word in args]
            if len(args) == 1 and (binding := re.fullmatch(r"([A-Za-z_]\w*)=(.*)", args[0])):
                variables[binding[1]] = binding[2]
                continue
            if args[0] in ("while", "until", "for", "select"):
                loops.append({"piped": piped, "reads": False})
            if args[0] == "done" and loops:
                loop = loops.pop()
                if loop["reads"] and not loop["piped"] and ("/dev/tty" in args or not any("<" in a for a in args)):
                    if not loops:
                        return True
                    loops[-1]["reads"] = True
                continue
            while args and (args[0] in ("if", "then", "while", "until", "do", "exec", "command", "builtin", "env")
                            or re.fullmatch(r"[A-Za-z_]\w*=.*", args[0])):
                args = args[1:]
            if not args:
                continue
            command, rest = args[0], args[1:]
            if command == "read":
                if "/dev/tty" in rest:
                    return True
                if not piped and "-u" not in rest and not any(word.startswith("<") for word in rest):
                    if not loops:
                        return True
                    loops[-1]["reads"] = True
                continue
            if command == "cd" and len(rest) == 1:
                cwd = (cwd / rest[0]).resolve()
            if re.fullmatch(r"python(?:[23](?:\.\d+)?)?", Path(command).name):
                while rest and rest[0].startswith("-") and rest[0] not in ("-c", "-m"):
                    rest = rest[1:]
                command = rest[0] if rest else ""
            if command.endswith(".py"):
                script = (cwd / command).resolve()
                if script.is_relative_to(project.resolve()) and script.is_file():
                    if re.search(r"\b(?:input\s*\(|getpass\b)", script.read_text("utf-8")):
                        return True
    except Exception:      # 认不出来就按普通脚本，绝不让找程序这一步出错
        pass
    return False


def walk(d, proj, depth, out, launch_paths):
    d = Path(d)
    if excluded(d) or d == BASE:  # 不把工作台自己算进去
        return
    try:
        entries = [e for e in os.scandir(d) if not e.name.startswith("._")]
    except OSError:
        return
    names = {e.name for e in entries}
    if {"工作台.py", "页面.html"} <= names or {"安装.command", "Codex规矩.md"} <= names:
        return

    # 1) Claude Code 预览配置 .claude/launch.json
    has_launch = False
    lj = d / ".claude" / "launch.json"
    launch_paths.add(str(lj))
    if ".claude" in names and lj.is_file():
        data = load_json(lj, {})
        for c in (data.get("configurations") or []) if isinstance(data, dict) else []:
            exe = c.get("runtimeExecutable")
            if not exe:
                continue
            cmd = " ".join([shlex.quote(str(exe))] + [shlex.quote(str(a)) for a in c.get("runtimeArgs", [])])
            cwd = c.get("cwd")
            folder = (d / cwd) if cwd else d
            port = c.get("port")
            if excluded(folder) or any(workbench_entry(folder / str(v)) or excluded(str(v)) for v in [exe, *(c.get("runtimeArgs") or [])]):
                continue
            out.append(new_prog(c.get("name") or d.name, folder, cmd, "网页程序", "launch.json",
                                port=int(port) if str(port or "").isdigit() else None))
            has_launch = True

    # 2) 前端/Node 项目 package.json
    if "package.json" in names:
        if not has_launch:
            pj = load_json(d / "package.json", {})
            scripts = pj.get("scripts") or {} if isinstance(pj, dict) else {}
            for key in ("dev", "start", "serve", "preview"):
                if key in scripts:
                    out.append(new_prog(pj.get("name") or d.name, d, f"npm run {key}", "网页程序", "package.json"))
                    break
        return  # Node 项目内部不再往下找

    # 3) Python 主程序
    for fn in PY_ENTRIES:
        if fn in names and (d / fn).is_file():
            p = python_prog(d / fn, proj)
            if p:
                out.append(p)

    # 4) 启动脚本（只看项目第一、二层）
    if depth <= 1:
        for e in sorted(entries, key=lambda x: x.name):
            if e.is_file() and e.name.endswith((".command", ".sh")) and not workbench_entry(e.path):
                terminal = e.name.endswith(".command") and command_needs_terminal(Path(e.path), proj)
                out.append(new_prog(e.name.rsplit(".", 1)[0].replace("_", " "), d, f"/bin/bash {shlex.quote(e.name)}",
                                    "终端脚本" if terminal else "脚本", "自动识别", file=e.name if terminal else None))

    # 5) 静态网页 index.html
    if "index.html" in names:
        label = proj.name if d == proj else d.name
        out.append(new_prog(label, d, "", "网页文件", "自动识别", file="index.html"))

    if depth < MAX_DEPTH:
        for e in sorted(entries, key=lambda x: x.name):
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir and not e.name.startswith(".") and e.name not in SKIP_DIRS:
                walk(e.path, proj, depth + 1, out, launch_paths)


# 项目模块只引用已识别的程序。额外入口不占程序编号，扫描记录与原清单可直接对照。
MODULES = []
STATUS_CACHE = {}
STATUS_LOCK = threading.Lock()


def module_display_order(settings, ids):
    saved = settings.get("首页模块顺序", [])
    if not isinstance(saved, list):
        return list(ids)
    known = [key for key in saved if isinstance(key, str) and key in ids]
    return list(dict.fromkeys(known + list(ids)))


def save_module_order(body):
    with LOCK:
        settings = json.loads(SETTINGS_FILE.read_text("utf-8"))
        ids = [m["id"] for m in MODULES]
        current = module_display_order(settings, ids)
        order = body.get("order")
        if not isinstance(order, list) or not all(isinstance(k, str) for k in order) or sorted(order) != sorted(ids):
            return {"ok": False, "msg": "模块清单已变化，请按最新首页重新拖动。"}
        if current != order:
            if body.get("before") != current:
                return {"ok": False, "msg": "模块顺序已在其他窗口更改，请按最新顺序重新拖动。"}
            if order == ids:
                settings.pop("首页模块顺序", None)
            else:
                settings["首页模块顺序"] = order
            save_json(SETTINGS_FILE, settings)
        return {"ok": True}


def declared_programs(root, options, programs, settings, owned):
    aliases = {}
    normalized = {}
    for key, cfg in options.items():
        if not isinstance(cfg, dict):
            raise ValueError("programs 的每一项都应是对象")
        if not (cfg.get("command") or cfg.get("terminal")):
            normalized[key] = cfg
            continue
        if not re.fullmatch(r"[a-z][a-z0-9-]*", key):
            raise ValueError("自定义程序编号须使用英文小写字母、数字和短横线")
        name = cfg.get("name") or key
        if cfg.get("terminal"):
            target = (root / cfg["terminal"]).resolve()
            if not target.is_relative_to(root.resolve()):
                raise ValueError("终端脚本必须位于模块项目内")
            p = new_prog(name, target.parent, "", "终端脚本", "模块", file=target.name)
            equivalent = make_id(str(target.parent), "/bin/bash " + shlex.quote(target.name))
        else:
            p = new_prog(name, root, cfg["command"], "脚本", "模块")
            parts = shlex.split(p["command"])
            equivalent = p["id"]
            if len(parts) == 2 and Path(parts[0]).name in ("bash", "zsh", "sh"):
                target = (root / parts[1]).resolve()
                equivalent = make_id(str(target.parent), "/bin/bash " + shlex.quote(target.name))
        entry = programs.get(p["id"]) or programs.get(equivalent)
        if entry is None:
            p.update(project=root.name, category=settings.get("归类", {}).get(p["id"], settings.get("项目归类", {}).get(root.name, "")), autoName=name,
                     hidden=p["id"] in settings.get("隐藏", []))
            p["name"] = settings.get("改名", {}).get(p["id"], name)
            programs[p["id"]] = p
            entry = p
        elif entry["id"] not in owned:
            if cfg.get("terminal"):
                entry.update(kind="终端脚本", file=target.name, folder=str(target.parent))
            elif entry["kind"] != "终端脚本":
                entry.update(command=p["command"], folder=p["folder"])
        aliases[key] = entry["id"]
        normalized[entry["id"]] = {"exclusive":not bool(cfg.get("terminal")), **cfg}
    return aliases, normalized


def read_modules(settings, programs, configs=None):
    modules, owned = [], set()
    registrations = list(settings.get("本机模块", []))
    if configs is None:
        configs = module_configs(scan_roots(settings))
    known = {r["root"] for r in registrations}
    by_path = {str(root): (cfg, missing) for root, cfg, missing in configs}
    for root, cfg, _ in configs:
        if str(root) not in known and cfg.get("name"):
            registrations.append({"root": str(root), "name": cfg["name"]})
    for registration in registrations:
        root = Path(registration["root"])
        config, missing = by_path.get(str(root), ({}, False))
        if excluded(root) or config.get("名称"):
            continue
        module = dict(id=make_id(str(root), "module"), name=registration["name"], icon=registration.get("icon", "🧩"),
                      root=str(root), programIds=[], items=[], tiles=[], warnings=[])
        modules.append(module)
        try:
            if not config:
                raise ValueError(f"无法读取 {root / MODULE_FILE}")
            if missing:
                module["warnings"].append(dict(level="err", text="项目所在的磁盘已断开。请接回磁盘后再使用这些入口。"))
            module.update(name=config["name"], icon=config.get("icon", module["icon"]), ordered=bool(config.get("ordered")))
            aliases, options = declared_programs(root, config.get("programs", {}), programs, settings, owned)
            category = config.get("category")
            module["category"] = category
            members = [p for p in programs.values() if (p["id"] in aliases.values() or (p["category"] == category if category else p["id"] in options))]
            for item in config.get("items", []):
                if (not re.fullmatch(r"[a-z][a-z0-9-]*", item["key"]) or
                    item["type"] not in ("folder", "app", "service", "monitor", "hx-panel") or
                    (item["type"] == "hx-panel" and root != hx_panel.ROOT) or
                    any(e["key"] == item["key"] for e in module["items"])):
                    raise ValueError("额外入口类型或编号有误")
                module["items"].append(dict(item))
            refs = {p["id"] for p in members} | {item["key"] for item in module["items"]}
            tiles = [aliases.get(ref, ref) for ref in config.get("tiles", [])]
            if len(tiles) > 3 or len(set(tiles)) != len(tiles):
                raise ValueError("首页只能放一至三个不同的格子")
            module["tiles"] = tiles
            for ref in (set(tiles) | options.keys()) - refs:
                module["warnings"].append(dict(level="err", text=f"找不到已配置的入口 {ref}，请核对项目文件夹后刷新页面。"))
            status_file = config.get("status")
            if status_file:
                if Path(status_file).name != status_file or not status_file.endswith(".py"):
                    raise ValueError("状态程序须放在项目根目录")
                module["probe"] = (str(root / status_file), registration.get("statusHash", ""))
            for p in members:
                if p["id"] in owned:
                    module["warnings"].append(dict(level="wait", text=f"「{p['name']}」已收在前一个模块"))
                    continue
                cfg = options.get(p["id"], {})
                cfg = dict(cfg)
                if "opensProgram" in cfg:
                    cfg["opensProgram"] = aliases.get(cfg["opensProgram"], cfg["opensProgram"])
                if cfg.get("opensProgram") in programs and cfg["opensProgram"] != p["id"]:
                    p["opensProgram"] = cfg["opensProgram"]
                if "webRoot" in cfg:
                    web = Path(cfg["webRoot"]).resolve()
                    if p["kind"] != "网页文件" or not web.is_relative_to(Path(p["folder"]).parent.resolve()):
                        raise ValueError("网页预览位置不属于该项目")
                    p["webRoot"] = str(web)
                if "webPort" in cfg:
                    p.update(kind="网页程序", port=int(cfg["webPort"]))
                if "interpreter" in cfg:
                    argv = shlex.split(p["command"])
                    if len(argv) != 2 or argv[0] != "/bin/bash" or cfg["interpreter"] != "/bin/zsh":
                        raise ValueError("不能识别脚本解释器")
                    p["command"] = shlex.join(["/bin/zsh", argv[1]])
                for key in ("exclusive", "processHint", "exitCodes", "stdin", "icon"):
                    if key in cfg:
                        p[key] = cfg[key]
                if cfg.get("links"):
                    p["links"] = [[title, str(root / target)] for title, target in cfg["links"]]
                if cfg.get("danger"):
                    p.update(danger=True, confirm=cfg["danger"])
                if p["id"] not in settings.get("改名", {}) and cfg.get("name"):
                    p["name"] = cfg["name"]
                p.update(desc=cfg.get("desc", p.get("desc", "")), moduleId=module["id"])
                if cfg.get("button"):
                    p["verb"] = cfg["button"]
                owned.add(p["id"])
                module["programIds"].append(p["id"])
        except (ValueError, KeyError, TypeError, OSError) as exc:
            logging.exception("无法读取模块 %s", root)
            module["warnings"].append(dict(level="err", text="模块配置读不全，请核对项目文件夹和模块设置后刷新页面。"))
    return modules


PROBES_RUNNING = set()


def read_probe(probe):
    path, expected = probe
    try:
        code = Path(path).read_bytes()
        if hashlib.sha256(code).hexdigest() != expected:
            logging.error("状态程序指纹不匹配 %s", path)
            return dict(text="状态读取失败", failed=True, level="err", warnings=[dict(level="err", text="状态程序和已确认的版本不一致。请核对程序并更新登记的指纹，再刷新页面。")])
        run = subprocess.run([sys.executable, "-I", "-B", "-c",
                              "import sys; __file__=sys.argv[1]; exec(compile(sys.stdin.buffer.read(), __file__, 'exec'))", path],
                             input=code, capture_output=True, timeout=9)
        if run.returncode:
            raise ValueError(run.stderr.decode("utf-8", "replace")[-400:] or "状态程序未成功退出")
        result = json.loads(run.stdout)
        if not isinstance(result, dict) or not isinstance(result.get("text"), str):
            raise ValueError("状态程序没有返回有效摘要")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        logging.exception("状态读取失败 %s", path)
        result = dict(text="状态读取失败", failed=True, level="err", warnings=[])
    return result


def probe_result(probe, background=False):
    if not probe:
        return {}
    def update():
        try:
            value = read_probe(probe)
            with STATUS_LOCK:
                previous = STATUS_CACHE.get(probe, (0, {}))[1]
                value["lastSuccess"] = previous.get("lastSuccess") if value.get("failed") else time.time()
                STATUS_CACHE[probe] = (time.monotonic(), value)
            return value
        finally:
            if background:
                with STATUS_LOCK:
                    PROBES_RUNNING.discard(probe)
    with STATUS_LOCK:
        previous = STATUS_CACHE.get(probe)
        if previous and time.monotonic() - previous[0] < 8:
            return previous[1]
        if background:
            if probe not in PROBES_RUNNING:
                PROBES_RUNNING.add(probe)
                threading.Thread(target=update, daemon=True).start()
            return previous[1] if previous else {"text":"正在读取状态", "level":"wait"}
    return update()


def supports_service_start(item):
    return item.get("type") == "service" and item.get("service") in ("shipping", "bobo")


def module_snapshot(module, by_id, *, order_portal=False):
    data = {k: v for k, v in module.items() if k != "probe"}
    result = probe_result(module.get("probe"), background=True)
    warnings = list(data["warnings"]) + list(result.get("warnings", []))
    if order_portal:
        # The approved legacy probe also tracks the optional standalone window.
        warnings = [w for w in warnings if (w.get("ref"), w.get("action")) != ("desktop", "open")]
    if any(item["type"] == "hx-panel" for item in module["items"]):
        ready = hx_panel.available()
        data["hxPanel"] = True
        result = dict(text="工作台内可用" if ready else "运行文件不全", level="on" if ready else "err")
        if not ready:
            warnings.append(dict(level="err", text="HX 运行文件不全，请检查售后核对安装目录。"))
    items = []
    for raw in module["items"]:
        item = dict(raw, **result.get("items", {}).get(raw["key"], {}))
        item["canStart"] = bool(item.get("canStart") and supports_service_start(raw))
        if result.get("failed"):
            item.update(status="状态读取失败", detail="状态读取失败，请稍后再看。", text="状态读取失败")
        if item["type"] in ("app", "folder") and not Path(item["path"]).is_dir():
            item["missing"] = True
            warnings.append(dict(level="err", text=f"找不到「{item['name']}」，请核对文件夹位置。"))
        items.append(item)
    members = [by_id[key] for key in module["programIds"] if key in by_id and not by_id[key]["hidden"]]
    for p in members:
        st = p["status"]
        if p.get("webRoot") and not (Path(p["webRoot"]) / p["file"]).is_file():
            st["missing"] = True
        if st.get("missing"):
            warnings.append(dict(level="err", text=f"找不到「{p['name']}」的文件或文件夹。"))
        elif not st.get("running") and (st.get("lastEnd") or {}).get("code") not in (None, 0):
            note = p.get("exitCodes", {}).get(str(st["lastEnd"]["code"]))
            warnings.append(dict(level="wait" if note else "err", text=note or f"「{p['name']}」上次没跑成功", ref=p["id"], action="log"))
    count = len({p["status"].get("pid") or p["id"] for p in members if p["status"].get("running")})
    text = result.get("text", f"{count} 个在运行" if count else "都没在运行")
    level = result.get("level", "run" if count else "on")
    if result.get("failed"):
        level = "err"
    elif warnings:
        level = "err" if any(w.get("level") == "err" for w in warnings) else "wait"
    data.update(items=items, warnings=warnings, statusErr=result.get("failed"), statusTime=result.get("lastSuccess"), text=text, level=level, stats=result.get("stats", []))
    return data


def module_action(body):
    with LOCK:
        module = next((m for m in MODULES if m["id"] == body.get("module")), None)
        item = next((e for e in module["items"] if e["key"] == body.get("key")), None) if module else None
    if not item:
        return {"ok": False, "msg": "入口已变更，请刷新首页。"}
    action = body.get("action")
    if action == "folder":
        location = Path(item.get("folder") or module["root"])
        if item["type"] in ("folder", "app"):
            location = Path(item["path"]) if item["type"] == "folder" else Path(item["path"]).parent
        if not location.is_dir():
            return {"ok": False, "msg": "对应的文件夹不存在。"}
        cmd = ["/usr/bin/open", str(location)]
    elif item["type"] in ("app", "folder") and action == "open":
        if item["type"] == "app" and not body.get("confirmed"):
            status = probe_result(module.get("probe")).get("items", {}).get(item["key"], {})
            if not status.get("running"):
                return {"ok": False, "msg": "桌面程序尚未打开，请刷新后确认启动。"}
        target = Path(item["path"])
        if not target.is_dir() or (item["type"] == "app" and target.suffix != ".app"):
            return {"ok": False, "msg": "找不到要打开的程序或文件夹。"}
        cmd = ["/usr/bin/open", str(target)]
    elif action == "start" and supports_service_start(item):
        if body.get("confirmed") is not True:
            return {"ok": False, "msg": "请先确认恢复后台和原定时任务。"}
        root = Path.home() / "Library/Application Support/订单写出工作台/程序-1.5.1"
        # 原程序先核验托管配置，再启动；不会中断在跑的后台。
        cmd = [str(root / "runtime/node"), "--input-type=module", "-e",
               "import {pathToFileURL} from 'node:url';"
               "const m=await import(pathToFileURL(process.argv[1]));"
               "if(!await m.startManagedService(process.argv[2]))process.exitCode=1;",
               str(root / "managed-service.mjs"), item["service"]]
    else:
        return {"ok": False, "msg": "这个入口没有该操作。"}
    if cmd[0] == "/usr/bin/open":
        result = checked_open(cmd[1:])
        if not result["ok"]:
            return result
    elif subprocess.run(cmd, capture_output=True, timeout=20).returncode:
        return {"ok": False, "msg": "未能打开或启动，请核对安装位置和托管设置。"}
    if action == "start" or item["type"] == "app":
        with STATUS_LOCK:
            STATUS_CACHE.clear()
    return {"ok": True, "msg": "已请求启动，请查看后台状态。" if action == "start" else "已打开。"}


MODULE_FILE = "工作台模块.json"
MODULE_MEMO = DATA_DIR / "模块记录.json"   # 记下读到过的模块：D 盘拔掉时照样显示，标成“找不到”
MOD_STATUS = {}                         # 模块名 -> 状态程序最近一次的结果
STATUS_EVERY = 15                       # 状态程序最多每 15 秒跑一次（慢的部分由它自己缓存）


def cmd_key(cmd):
    """两条启动命令是不是同一个（引号写法不同也算同一个）。"""
    try:
        return tuple(shlex.split(cmd or ""))
    except ValueError:
        return (cmd or "",)


def module_sig(roots):
    """各项目的模块文件改没改过：首页刷新时比一比，变了就重新读。"""
    sig = []
    for root in roots:
        for f in sorted(glob.glob(os.path.join(glob.escape(root), "*", MODULE_FILE))):
            try:
                sig.append((f, os.stat(f).st_mtime_ns))
            except OSError:
                pass
    return sig


def module_configs(roots):
    """读各项目的模块文件。返回 [(项目文件夹, 设置, 找不到了吗)]。"""
    out, seen = [], set()
    settings = get_settings()
    registered = [Path(m["root"]) / MODULE_FILE for m in settings.get("本机模块", [])]
    auto = [Path(f) for f, _ in module_sig(roots)] if settings.get("自动发现模块") else []
    for f in dict.fromkeys(registered + auto):
        proj = f.parent
        if excluded(proj) or proj.name.startswith("."):
            continue
        cfg = load_json(f, None)
        if isinstance(cfg, dict) and str(cfg.get("名称") or cfg.get("name") or "").strip():
            out.append((proj, cfg, False))
            seen.add(str(proj))
    if settings.get("设置错误"):
        return []
    memo = load_json(MODULE_MEMO, {})
    memo = memo if isinstance(memo, dict) else {}
    for path, cfg in memo.items():
        # 整个硬盘没插（「Claude项目」那层都不在）才留着显示“找不到”；硬盘在、项目没了，就是真删了
        if not settings.get("自动发现模块") and Path(path) / MODULE_FILE not in registered:
            continue
        if not excluded(path) and path not in seen and isinstance(cfg, dict) and not Path(path).parent.exists():
            out.append((Path(path), cfg, True))
    new_memo = {str(p): c for p, c, _ in out}
    if new_memo != memo:
        try:
            save_json(MODULE_MEMO, new_memo)
        except OSError:
            pass
    return out


def same_script_key(folder, cmd):
    """模块里写成 /bin/bash "子文件夹/脚本.command" 的，和扫描时在那个子文件夹里认出的同一个脚本算同一个，
    免得它在模块里有了、在「其他程序」里又列一遍。"""
    parts = cmd_key(cmd)
    if len(parts) == 2 and parts[0] in ("/bin/bash", "bash") and "/" in parts[1]:
        sub = Path(folder) / parts[1]
        return (str(sub.parent.resolve()), ("/bin/bash", sub.name))
    return None


def module_programs(roots, configs=None):
    """把模块文件里的「功能」变成工作台的程序（放在以模块名命名的分类里）。"""
    progs, cmds, modules, names = [], set(), [], set()
    registered = {str(Path(m["root"]).resolve()): m.get("statusHash", "") for m in get_settings().get("本机模块", [])}
    for proj, cfg, missing in (module_configs(roots) if configs is None else configs):
        if not cfg.get("名称"):
            continue
        name = str(cfg["名称"]).strip()
        if name in names:
            continue   # 两个项目起了同一个模块名：只认第一个
        names.add(name)
        folder = str(proj.resolve())
        script = str(cfg.get("状态程序") or "").strip()
        modules.append({"name": name, "icon": str(cfg.get("图标") or "🗂"), "path": folder, "project": proj.name,
                        "home": cfg.get("首页") if isinstance(cfg.get("首页"), list) else [],
                        "missing": missing, "script": script, "statusHash": registered.get(folder)})
        for i, f in enumerate(cfg.get("功能") or []):
            if not isinstance(f, dict) or not str(f.get("名称") or "").strip():
                continue
            fname = str(f["名称"]).strip()
            if f.get("运行"):
                p = new_prog(fname, folder, str(f["运行"]), "脚本", "模块")
                cmds.add((p["folder"], cmd_key(p["command"])))
                alt = same_script_key(folder, str(f["运行"]))
                if alt:
                    cmds.add(alt)
                p.update(stdin=f.get("输入") or None, exclusive=f.get("互斥", True) is not False,
                         exitCodes={str(k): str(v) for k, v in (f.get("结果") or {}).items()},
                         processHint=f.get("认进程"), confirm=f.get("确认"))
            elif f.get("终端"):   # 要你在黑色窗口里填东西的脚本（比如填密钥）：点了弹出一个终端窗口
                t = Path(folder) / str(f["终端"])
                p = new_prog(fname, str(t.parent), "", "终端脚本", "模块", file=t.name)
                cmds.add((p["folder"], ("/bin/bash", t.name)))
            elif f.get("文件夹"):
                p = new_prog(fname, str(Path(folder) / str(f["文件夹"])), "", "文件夹", "模块")
            else:
                continue
            p["id"] = make_id(folder, "模块|" + name + "|" + fname)
            p.update(desc=str(f.get("说明") or ""), verb=f.get("按钮"), icon=f.get("图标"), feature=fname,
                     module=name, moduleId=make_id(folder, "module"), defaultCat=name, order=i, project=proj.name,
                     links=[[str(l[0]), str(Path(folder) / str(l[1]))] for l in (f.get("链接") or [])
                            if isinstance(l, (list, tuple)) and len(l) == 2])
            progs.append(p)
    return progs, cmds, modules


def module_status(mod):
    """模块状态程序的结果（在后台跑，网页不用等）。"""
    rec = MOD_STATUS.setdefault(mod["name"], {"data": None, "time": 0, "err": "", "running": False})
    if mod["missing"] or not mod["script"]:
        return rec
    if not rec["running"] and time.time() - rec["time"] > STATUS_EVERY:
        rec["running"] = True
        threading.Thread(target=_run_module_status, args=(mod, rec), daemon=True).start()
    return rec


def _run_module_status(mod, rec):
    try:
        script = Path(mod["path"]) / mod["script"]
        if not script.is_file():
            raise FileNotFoundError(f"找不到状态程序 {mod['script']}")
        if mod.get("statusHash") is None:
            r = subprocess.run([sys.executable, str(script)], cwd=mod["path"], capture_output=True,
                               text=True, timeout=180, stdin=subprocess.DEVNULL)
        else:
            code = script.read_bytes()
            if hashlib.sha256(code).hexdigest() != mod["statusHash"]:
                raise ValueError("登记的状态程序指纹不符，请核对后更新设置")
            r = subprocess.run([sys.executable, "-I", "-B", "-c",
                                "import sys; __file__=sys.argv[1]; exec(compile(sys.stdin.buffer.read(), __file__, 'exec'))",
                                str(script)], cwd=mod["path"], input=code, capture_output=True, timeout=180)

        lines = [l for l in (r.stdout or "").splitlines() if l.strip()]
        data = json.loads(lines[-1]) if lines else None
        if r.returncode or not isinstance(data, dict):
            raise ValueError(((r.stderr or "").strip().splitlines() or ["没有输出"])[-1][:200])
        if data.get("圆标") in ("状态读不出", "状态读取失败") or not data.get("状态"):
            raise ValueError(str(data.get("提醒", "缺少状态字段")))
        rec.update(data=data, lastSuccess=time.time(), err="")
    except Exception as e:
        logging.exception("状态程序读取失败 %s", mod["path"])
        rec["err"] = "状态读取失败"
    finally:
        rec.update(time=time.time(), running=False)


def modules_data():
    out = []
    for m in SCAN_INFO.get("modules", []):
        rec = module_status(m)
        status = rec["data"]
        if rec["err"]:
            status = {"数字": (status or {}).get("数字", []), "圆标": "状态读取失败", "状态": "err"}
        out.append({**m, "status": status, "statusErr": rec["err"], "statusTime": rec.get("lastSuccess")})
    return out


def config_signature(paths):
    result = []
    for name in paths:
        try:
            st = os.stat(name)
            result.append((name, st.st_mtime_ns, st.st_size, st.st_ino))
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            result.append((name, None))
    return result


def module_paths(settings):
    return [str(Path(item["root"]) / "工作台模块.json") for item in settings.get("本机模块", [])]


def scan():
    s = get_settings()
    roots = scan_roots(s)
    progs, projects = [], []
    covered = set()
    launch_paths = set()
    for i, pr in enumerate(presets()):
        p = new_prog(pr["name"], pr["folder"], pr["command"], pr["kind"], "固定", file=pr.get("file"))
        for k, v in pr.items():
            if k not in ("name", "folder", "command", "kind", "file", "covers", "cat"):
                p[k] = v
        p["defaultCat"] = pr["cat"]
        p["order"] = i
        p["project"] = "记账同步"
        progs.append(p)
        covered |= {make_id(str(Path(f).resolve()), c) for f, c in pr.get("covers", [])}
    configs = module_configs(roots)
    legacy_progs, module_cmds, legacy_modules = module_programs(roots, configs)
    progs.extend(legacy_progs)
    for root in roots:
        try:
            kids = sorted(p for p in Path(root).iterdir()
                          if p.is_dir() and not excluded(p) and not p.name.startswith((".", "._")))
        except OSError:
            continue
        for proj in kids:
            found = []
            walk(proj, proj, 0, found, launch_paths)
            for f in found:
                f["project"] = proj.name
            projects.append({"name": proj.name, "path": str(proj), "root": root, "count": len(found)})
            progs.extend(found)
    # Codex 里建的项目只进项目进度，不把里面的脚本列成可点的程序（count 为 None 表示没数过）
    for proj in codex_projects(roots):
        projects.append({"name": proj.name, "path": str(proj), "root": str(proj.parent), "count": None})
    for m in s.get("手动添加", []):
        if not m.get("folder"):
            continue
        kind = m.get("kind") if m.get("kind") == "文件夹" else ("网页文件" if m.get("file") else (m.get("kind") or "手动添加"))
        p = new_prog(m.get("name") or "未命名", os.path.expanduser(m["folder"]), m.get("command", ""),
                     kind, "手动添加", port=m.get("port"), file=m.get("file"))
        p["project"] = next((pr["name"] for pr in projects
                             if p["folder"] == pr["path"] or p["folder"].startswith(pr["path"] + os.sep)), "手动添加")
        progs.append(p)
    renames = s.get("改名", {})
    hidden = set(s.get("隐藏", []))
    cats = s.get("归类", {})
    proj_cats = s.get("项目归类", {})
    result = {}
    for p in progs:
        if p["source"] != "模块" and (excluded(p["folder"]) or (p["folder"], cmd_key(p["command"])) in module_cmds):
            continue
        if p["id"] in result or p["id"] in covered:
            continue
        p["autoName"] = p["name"]
        p["name"] = renames.get(p["id"], p["name"])
        p["hidden"] = p["id"] in hidden
        # 单个程序单独放过的优先；其次看整个项目放在哪个分类；都没有就用固定的默认分类
        p["category"] = cats[p["id"]] if p["id"] in cats else (p["defaultCat"] if p.get("module") else proj_cats.get(p.get("project"), p.get("defaultCat", "")))
        result[p["id"]] = p
    modules = read_modules(s, result, configs)
    with LOCK:
        MODULES[:] = modules
        PROGRAMS.clear()
        PROGRAMS.update(result)
        paths = sorted(launch_paths)
        SCAN_INFO.update(time=time.time(), projects=projects, roots=roots, launchPaths=paths,
                         launchSig=config_signature(paths), modules=legacy_modules, autoSig=module_sig(roots) if s.get("自动发现模块") else [], moduleSig=config_signature(module_paths(s)),
                         registrations=s.get("本机模块", []), settingsSig=config_signature([str(SETTINGS_FILE)]))


# ---------------------------------------------------------------- 进程状态
def ps_snapshot():
    """返回 {进程号: (父进程号, 启动时间, 命令)}"""
    procs = {}
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart=,command="],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return procs
    for line in out.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 7:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        procs[pid] = (ppid, " ".join(parts[2:7]), parts[7] if len(parts) > 7 else "")
    return procs


def listen_ports():
    """返回 {进程号: {正在监听的端口}}"""
    res = {}
    try:
        out = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return res
    pid = None
    for line in out.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid:
            m = re.search(r":(\d+)$", line)
            if m:
                res.setdefault(pid, set()).add(int(m.group(1)))
    return res


def proc_cwd(pid, cache):
    if pid not in cache:
        cwd = ""
        try:
            out = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                                 capture_output=True, text=True, timeout=3).stdout
            cwd = next((l[1:] for l in out.splitlines() if l.startswith("n")), "")
        except Exception:
            pass
        cache[pid] = cwd
    return cache[pid]


def descendants(pid, children):
    seen, stack = [], [pid]
    while stack:
        p = stack.pop()
        seen.append(p)
        stack.extend(children.get(p, []))
    return seen


def in_folder(path, folder):
    return bool(path) and (path == folder or path.startswith(folder + os.sep))


def compute_status():
    with LOCK:
        progs = dict(PROGRAMS)
        try:
            state, unreadable = get_state(strict=True), False
        except (OSError, ValueError):
            # 运行记录文件在、却读不出来：这一轮谁在运行都说不准，不许启动、不许停止、也不往回写
            state, unreadable = get_state(), True
    procs = ps_snapshot()
    ports_by_pid = listen_ports()
    children = {}
    for pid, (ppid, _, _) in procs.items():
        children.setdefault(ppid, []).append(pid)
    port_owner = {}
    for pid, ps_ in ports_by_pid.items():
        for pt in ps_:
            port_owner.setdefault(pt, pid)
    cwd_cache = {}
    ended_updates, port_updates = {}, {}
    status = {}
    my_pid = os.getpid()

    for pid_key in list(POPENS):
        POPENS[pid_key].poll()  # 回收已结束的进程

    bot_pid = None
    for pid_, p in progs.items():
        if p["kind"] == "后台服务":
            st = service_status(p)
            bot_pid = st.get("pid")
            status[pid_] = st
    WEEKLY_BUSY.clear()
    WEEKLY_BUSY.update(weekly_busy(procs, bot_pid))

    for pid_, p in progs.items():
        if p["kind"] == "后台服务":
            continue
        st = {"running": False, "external": False, "pid": None, "ports": [], "started": None}
        if p["kind"] in ("终端脚本", "文件夹"):
            target = Path(p["folder"]) / (p.get("file") or "")
            st["missing"] = not target.exists()
            status[pid_] = st
            continue
        if not procs or unreadable:
            st["processUnknown"] = True
        st["missing"] = not Path(p["folder"]).is_dir()
        if p.get("countDir"):
            st["pending"] = count_files(Path(p["folder"]) / p["countDir"])
        if p.get("latestDir"):
            st["latest"] = latest_file(Path(p["folder"]) / p["latestDir"])
        rec = state["运行中"].get(pid_)
        if rec:
            pid = rec.get("pid")
            info = procs.get(pid)
            if info and info[1] == rec.get("lstart"):
                st.update(running=True, pid=pid, started=rec.get("started"), lstart=info[1])
            elif procs:
                ended = {"time": time.time(), "code": None}
                po = POPENS.get(pid_)
                if po is not None and po.pid == pid and po.returncode is not None:
                    ended["code"] = po.returncode
                ended_updates[pid_] = ended
                if p.get("moduleId"):
                    with STATUS_LOCK:
                        for m in MODULES:
                            if m["id"] == p["moduleId"]:
                                STATUS_CACHE.pop(m.get("probe"), None)
        if not st["running"]:
            # 工作台这次自己启动、还活着的：就算登记没写上，也算在运行（免得再点一次启动第二份）
            po = POPENS.get(pid_)
            if po is not None and po.poll() is None:
                st.update(running=True, pid=po.pid)
                if po.pid in procs:
                    st["lstart"] = procs[po.pid][1]
        if not st["running"] and p["kind"] != "网页文件" and p["command"]:
            ext = find_external(p, procs, port_owner, cwd_cache, state, my_pid)
            if ext:
                st.update(running=True, external=True, pid=ext, lstart=procs[ext][1])
        if st["running"]:
            pts = set()
            for d in descendants(st["pid"], children):
                pts |= ports_by_pid.get(d, set())
            st["ports"] = sorted(pts)
            if st["ports"] and state["上次端口"].get(pid_) != st["ports"]:
                port_updates[pid_] = st["ports"]
        if not st["running"]:
            st["lastEnd"] = ended_updates.get(pid_) or state["上次结束"].get(pid_)
        status[pid_] = st
    if (ended_updates or port_updates or PENDING_RUNS) and not unreadable:
        with LOCK:
            try:
                latest = get_state(strict=True)
            except (OSError, ValueError):
                logging.warning("运行记录暂时读不出来，这一轮不往回写")
                return status
            pending = dict(PENDING_RUNS)
            for key, rec in pending.items():   # 启动时没登记上的，现在补上（这一轮已经有别的新记录的不动它）
                latest["运行中"].setdefault(key, rec)
            for key in ended_updates.keys() | port_updates.keys():
                if any(latest[field].get(key) != state[field].get(key)
                       for field in ("运行中", "上次结束", "上次端口")):
                    continue
                if key in ended_updates:
                    latest["运行中"].pop(key, None)
                    latest["上次结束"][key] = ended_updates[key]
                if key in port_updates:
                    latest["上次端口"][key] = port_updates[key]
            try:
                save_json(STATE_FILE, latest)
            except OSError:
                logging.warning("运行记录这一轮没写上，下一轮再试")
                return status
            for key, rec in pending.items():
                if PENDING_RUNS.get(key) is rec:
                    PENDING_RUNS.pop(key, None)
    return status


WEEKLY_BUSY = {}   # 对账程序正在跑时：{"task": "对账"/"记账（写入金蝶）", "byBot": True/False}
LOG_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})[,.]\d+\s+(\w+)\s+(.*)$")
SECRET_URL = re.compile(r"wss?://\S+")


def count_files(d):
    try:
        return sum(1 for e in os.scandir(d) if e.is_file() and not e.name.startswith((".", "._", "~$")))
    except OSError:
        return None


def latest_file(d):
    try:
        files = [e for e in os.scandir(d) if e.is_file() and e.name.endswith(".xlsx")
                 and not e.name.startswith((".", "._", "~$"))]
    except OSError:
        return None
    if not files:
        return None
    f = max(files, key=lambda e: e.stat().st_mtime)
    return {"name": f.name, "time": f.stat().st_mtime}


def weekly_busy(procs, bot_pid):
    """对账程序 weekly.py 现在有没有在跑，是不是机器人带起来的。"""
    for pid, (ppid, _, cmd) in procs.items():
        if "weekly.py" in cmd and "python" in cmd.lower():
            by_bot, cur = False, ppid
            for _ in range(8):
                if bot_pid and cur == bot_pid:
                    by_bot = True
                    break
                if cur not in procs:
                    break
                cur = procs[cur][0]
            return {"task": "记账（写入金蝶）" if "--记账" in cmd else "对账", "byBot": by_bot}
    return {}


def parse_log_line(line):
    m = LOG_TIME.match(line)
    if not m:
        return None
    try:
        ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None
    return ts, m.group(2), m.group(3)


def tail_text(path, max_bytes=300_000):
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - max_bytes))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def friendly(msg):
    """把机器人日志里的一句话翻成大白话。"""
    m = re.match(r"(.+?) 结束 rc=(-?\d+) 用时 (\d+)s", msg)
    if m:
        ok = "跑完了" if m.group(2) == "0" else "没跑成功"
        return f"{m.group(1)}{ok}（用时 {m.group(3)} 秒）"
    if msg.startswith("运行 "):
        return "开始跑记账（写入金蝶）" if "--记账" in msg else "开始跑对账"
    if msg.startswith("收到文件 "):
        return "收到文件：" + Path(msg[5:].strip()).name
    if msg.startswith("收到消息"):
        m = re.search(r'"text":"([^"]*)"', msg)
        return f"收到你发的消息：{m.group(1)[:30]}" if m else "收到你发的消息"
    if re.search(r"(?:exception|error|failed|timed out)", msg, re.I):
        return BOT_ERROR
    if re.search(r"reconnect", msg, re.I):
        return "重连飞书"
    if re.search(r"disconnect", msg, re.I):
        return "和飞书断开了"
    if not re.search("[一-龥]", msg):
        return ""          # 普通的英文记录：不影响使用，不显示
    return SECRET_URL.sub("飞书服务器", msg)[:80]


BOT_ERROR = "出错了，详情在运行记录里"


def launch_status(p):
    """从服务管理器和开机启动项核对机器人状态。"""
    st = {"running": False, "external": False, "pid": None, "ports": [], "started": None,
          "missing": not Path(p["folder"]).is_dir()}
    try:
        r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{p['label']}"],
                           capture_output=True, text=True, timeout=5, env={**os.environ, "LC_ALL":"C"})
        out = r.stdout if r.returncode == 0 else ""
        st["launchKnown"] = bool(out.strip()) or (
            r.returncode != 0 and "could not find service" in (r.stderr + r.stdout).lower())
    except (OSError, subprocess.SubprocessError):
        out = ""
        st["launchKnown"] = False
    m_state = re.search(r"^\s*state = (\w+)", out, re.M)
    m_pid = re.search(r"^\s*pid = (\d+)", out, re.M)
    st["loaded"] = bool(out)
    if m_state and m_state.group(1) == "running" and m_pid:
        st.update(running=True, pid=int(m_pid.group(1)))
    try:
        (Path.home() / "Library" / "LaunchAgents" / f"{p['label']}.plist").lstat()
        st["autostart"] = True
    except FileNotFoundError:
        st["autostart"] = False
    except OSError:
        st["autostart"] = None
    return st


def service_status(p):
    """后台服务（飞书对账机器人）的状态：开没开、连没连上飞书、最近在干什么。"""
    st = launch_status(p)
    folder = Path(p["folder"])
    st["keyOk"] = (folder / "数据" / "飞书密钥.json").exists()
    bot_state = load_json(folder / "数据" / "状态.json", {})
    st["bound"] = bool(isinstance(bot_state, dict) and bot_state.get("owner_open_id"))
    # 机器人自己写的运行状态（新版才有）：只认当前这个进程写的，别的进程留下的不算。
    st["bot"] = None
    run_state = load_json(folder / "数据" / "运行状态.json", None)
    if isinstance(run_state, dict) and st["running"] and run_state.get("进程号") == st["pid"]:
        st["bot"] = {"state": run_state.get("状态"), "text": run_state.get("说明"),
                     "code": run_state.get("当前有效绑定码"), "unsent": run_state.get("没发出去的提醒数") or 0,
                     "lastSent": run_state.get("最近一次成功发给主人的时间"), "updated": run_state.get("更新时间")}

    started = connected = None
    problem = None
    last_act = None
    for line in tail_text(folder / p["logfile"]).splitlines():
        x = parse_log_line(line)
        if not x:
            continue
        ts, level, msg = x
        if "==== 机器人启动" in msg:
            started, connected, problem = ts, None, None
        elif msg.startswith("connected to"):
            connected, problem = ts, None
        elif level in ("ERROR", "WARNING") and ("连不上飞书" in msg or "还没有填飞书密钥" in msg
                                                 or "disconnect" in msg.lower()):
            problem = {"time": ts, "text": "机器人未能连接。请检查网络和密钥，再查看运行记录。"}
        elif level == "INFO" and not msg.startswith(("receive ", "ping", "pong")):
            text = friendly(msg)
            if text:         # 不显示的记录不顶掉上一条看得懂的
                last_act = {"time": ts, "text": text, "err": text == BOT_ERROR}
    st["started"] = started if st["running"] else None
    st["connected"] = connected if st["running"] else None
    st["problem"] = problem
    st["lastAct"] = last_act
    return st


def find_external(p, procs, port_owner, cwd_cache, state, my_pid):
    """找不是工作台启动、但其实正在运行的同一个程序。"""
    folder = p["folder"]
    # 按端口找
    ports = set(state["上次端口"].get(p["id"], []))
    if p.get("port"):
        ports.add(int(p["port"]))
    for pt in ports:
        owner = port_owner.get(pt)
        if owner and owner != my_pid and owner in procs:
            cmd = procs[owner][2]
            if folder in cmd or in_folder(proc_cwd(owner, cwd_cache), folder):
                return top_match(owner, procs, folder, cwd_cache)
    # 按 Python 脚本名找
    m = re.search(r"([^\s/'\"]+\.py)", p.get("processHint") or p["command"])
    if m:
        fn = m.group(1)
        hits = []
        for pid, (ppid, _, cmd) in procs.items():
            if pid == my_pid:
                continue
            how = python_runs(cmd, folder, fn)
            if how == "full" or (how == "name" and in_folder(proc_cwd(pid, cwd_cache), folder)):
                hits.append(pid)
        hits_set = set(hits)
        for h in hits:
            if procs[h][0] not in hits_set:
                return h
    return None


_PY_EXE = re.compile(r"(?:^|\s)(?:\S*/)?python[\d.]*\s+(.*)$", re.I | re.S)


def python_runs(cmd, folder, fn):
    """这条命令是不是在用 Python 跑 folder 里的 fn 这个脚本。
    返回 "full"（写的是完整位置）、"name"（只写了文件名或相对位置，还要再核对它在哪个文件夹里跑）或 ""。
    只看 Python 后面跑的那个脚本本身：文件名要整个对上（myapp.py、app.py.bak 不算），
    脚本后面的参数里再出现同名文件也不算（python3 report.py /x/app.py 跑的是 report.py）。"""
    m = _PY_EXE.search(cmd)
    if not m:
        return ""
    rest = m.group(1).lstrip()
    module = None
    while rest.startswith("-"):
        option, _, rest = rest.partition(" ")
        rest = rest.lstrip()
        if option == "-c":
            return ""
        if option == "-m":
            module, _, rest = rest.partition(" ")
            rest = rest.lstrip()
            break
        if option in ("-X", "-W"):
            rest = rest.partition(" ")[2].lstrip()
    if module is None:
        # python …/bin/streamlit run app.py：先跑的是 streamlit 自己的启动文件，要跑的脚本在 run 后面
        head, _, tail = rest.partition(" ")
        if os.path.basename(head.strip("'\"")) == "streamlit":
            module, rest = "streamlit", tail.lstrip()
    if module is not None:
        # 网页程序（工作台自己就用 python -m streamlit run 某某.py 启动）：认 run 后面的脚本，别的模块不认
        sub, _, rest = rest.partition(" ")
        if module != "streamlit" or sub != "run":
            return ""
        rest = rest.lstrip()
        while rest.startswith("--"):     # streamlit run --server.port 8502 app.py
            option, _, rest = rest.partition(" ")
            rest = rest.lstrip()
            if "=" not in option:
                rest = rest.partition(" ")[2].lstrip()
    rest = rest.lstrip("'\"")
    end = r"(?=$|[\s'\"])"
    if re.match(re.escape(os.path.join(folder, fn)) + end, rest):
        return "full"
    base = folder.rstrip("/") + "/"
    if rest.startswith(base):
        rest = rest[len(base):]     # 写的是这个文件夹里面更深一层的完整位置（文件夹名带空格也行）
    elif rest.startswith("/"):
        return ""      # 写的是完整位置、却在别的文件夹：不是这个程序（/q/app.py 不算 /p/app.py）
    return "name" if re.match(r"(?:\S*/)?" + re.escape(fn) + end, rest) else ""


def top_match(pid, procs, folder, cwd_cache):
    """如果父进程也属于同一个程序（比如 npm 带起的 node），返回最上层那个。"""
    cur = pid
    for _ in range(5):
        ppid = procs.get(cur, (0,))[0]
        if ppid <= 1 or ppid not in procs:
            break
        cmd = procs[ppid][2]
        if any(x in cmd for x in ("zsh", "bash", "login", "Terminal", "Claude")) and "-c" not in cmd:
            break
        if in_folder(proc_cwd(ppid, cwd_cache), folder):
            cur = ppid
        else:
            break
    return cur


# ---------------------------------------------------------------- 启动 / 停止
def log_path(pid_):
    return LOG_DIR / f"{pid_}.log"


def clear_log(pid_):
    with LOCK:
        p = PROGRAMS.get(pid_)
        if not p or p["kind"] == "后台服务":
            return {"ok": False, "msg": "这个程序没有可清空的工作台日志。"}
        path = log_path(pid_)
        if not path.is_file() or path.is_symlink() or path.stat().st_size == 0:
            return {"ok": False, "msg": "当前没有可清空的日志。"}
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        archive = path.with_name(f"{path.stem}_清空前_{stamp}.log")
        path.rename(archive)
        for old in sorted(path.parent.glob(f"{path.stem}_清空前_*.log"))[:-5]:
            old.unlink()
        return {"ok": True, "msg": f"日志已清空，原内容保存在「{archive.name}」。"}


def checked_open(args, success="已打开。", failure="没能打开，请再点一次。"):
    """让系统打开文件夹、文件或应用，等它的结果。打不开时给大白话，系统的原话只记进日志。"""
    try:
        result = subprocess.run(["open", *args], capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        logging.error("打开超时 %s", args)
        return {"ok": False, "msg": "等了 10 秒还没看到打开，不确定打开没有。请看一眼屏幕，没打开就再点一次。"}
    except OSError as exc:
        logging.error("打开失败 %s %s", args, exc)
        return {"ok": False, "msg": failure}
    if result.returncode:
        logging.error("打开失败 %s %s", args, (result.stderr or result.stdout or f"退出码 {result.returncode}").strip())
        return {"ok": False, "msg": failure}
    return {"ok": True, "msg": success}


def open_folder(pid_):
    p = PROGRAMS.get(pid_)
    if not p:
        return {"ok": False, "msg": "找不到这个程序，请刷新页面。"}
    folder = p.get("folder")
    if not folder or not Path(folder).is_dir():
        return {"ok": False, "msg": "找不到这个文件夹，请核对位置或接回磁盘。"}
    return checked_open([folder], "已在访达中打开。", "访达没能打开这个文件夹，请再点一次。")


START_LOCK = threading.RLock()


def start_program(pid_):
    with START_LOCK:
        return _start_program(pid_)


def _start_program(pid_):
    p = PROGRAMS.get(pid_)
    if not p:
        return {"ok": False, "msg": "找不到这个程序，请核对项目文件夹后刷新页面。"}
    if p["kind"] == "网页文件":
        return {"ok": True, "msg": "这是网页文件，直接打开即可。"}
    if not Path(p["folder"]).is_dir():
        return {"ok": False, "msg": f"文件夹不存在：{p['folder']}（D 盘或外接硬盘没插？）"}
    if p["kind"] == "文件夹":
        return open_folder(pid_)
    if p["kind"] == "终端脚本":
        return checked_open(["-a", "Terminal", str(Path(p["folder"]) / p["file"])],
                            "已弹出一个黑色窗口，请在那个窗口里按提示操作。", "黑色窗口没能弹出来，请再点一次。")
    if p["kind"] == "后台服务":
        return service_action(p, "start")
    statuses = compute_status()
    st = statuses.get(pid_, {})
    if p.get("exclusive") and p.get("moduleId"):
        for other in PROGRAMS.values():
            if (other["id"] != pid_ and other.get("moduleId") == p["moduleId"] and other.get("exclusive")
                    and statuses.get(other["id"], {}).get("running")):
                return {"ok":False, "msg":f"「{other['name']}」正在运行，请等它完成"}
    alive = POPENS.get(pid_)
    if st.get("running") or (alive is not None and alive.poll() is None):
        return {"ok": False, "msg": "它已经在运行了。"}
    if st.get("processUnknown"):
        return {"ok": False, "msg": "暂时看不出它是不是已经在运行，所以先不启动。请过几秒再点一次。"}
    try:
        get_state(strict=True)
    except (OSError, ValueError):
        return {"ok": False, "msg": "工作台自己的运行记录暂时读不出来，所以先不启动。请过几秒再点一次。"}
    if p.get("conflict") and WEEKLY_BUSY:
        who = "飞书机器人" if WEEKLY_BUSY.get("byBot") else "另一个窗口"
        return {"ok": False, "msg": f"{who}正在跑「{WEEKLY_BUSY['task']}」，两边同时跑会互相打架。\n等它跑完（一般 1～2 分钟）再点。"}
    LOG_DIR.mkdir(exist_ok=True)
    lp = log_path(pid_)
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PATH"] = ":".join(["/opt/homebrew/bin", "/usr/local/bin", env.get("PATH", "/usr/bin:/bin")])
    env.pop("WORKBENCH_PORT", None)
    writer = runtime.log_pipe(lp)
    with writer.stdin as logf:
        logf.write(f"启动 {p['command']}\n文件夹：{p['folder']}\n".encode())
        logf.flush()
        try:
            proc = subprocess.Popen(["/bin/zsh", "-lc", p["command"]], cwd=p["folder"], stdout=logf,
                                    stderr=subprocess.STDOUT,
                                    stdin=subprocess.PIPE if p.get("stdin") else subprocess.DEVNULL,
                                    start_new_session=True, env=env)
            if p.get("stdin"):  # 脚本里要你输入的那一下（比如输入 y 确认），网页上已经确认过了
                proc.stdin.write(p["stdin"].encode("utf-8"))
                proc.stdin.close()
        except Exception as e:
            logging.exception("启动程序失败")
            return {"ok": False, "msg": "程序未启动。请检查文件夹和启动命令后重试。"}
    POPENS[pid_] = proc
    lstart = None
    for _ in range(10):
        info = ps_snapshot().get(proc.pid)
        if info:
            lstart = info[1]
            break
        time.sleep(0.1)
    record = {"pid": proc.pid, "lstart": lstart, "started": time.time()}
    with LOCK:
        try:
            state = get_state(strict=True)
            state["运行中"][pid_] = record
            save_json(STATE_FILE, state)
        except (OSError, ValueError):
            # 程序已经起来了，记录却读不出来或写不上：不把读不出来当成空的去盖掉别的记录。
            # 先记在手边，运行记录一能读写就补上（compute_status 每一轮都会试），免得重开工作台后认不出它、再启动一份
            logging.error("已启动 %s，但运行记录暂时读写不了，等能写时补记", pid_)
            PENDING_RUNS[pid_] = record
    return {"ok": True, "msg": "已启动。"}


def service_action(p, action):
    """启动 / 停止 / 重启后台服务。启动和停止直接用机器人文件夹里原有的 ②、③ 脚本。"""
    folder = Path(p["folder"])
    LOG_DIR.mkdir(exist_ok=True)
    t0 = time.time()
    if action == "restart":
        if not service_status(p).get("loaded"):
            return service_action(p, "start")
        cmd = ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{p['label']}"]
        word = "重启"
    else:
        script = p["start_script"] if action == "start" else p["stop_script"]
        if not (folder / script).exists():
            return {"ok": False, "msg": f"找不到「{script}」，机器人文件夹是不是被移动了？"}
        cmd = ["/bin/bash", script]
        word = "启动" if action == "start" else "停止"
    try:
        r = subprocess.run(cmd, cwd=folder, capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
        out = ANSI.sub("", (r.stdout or "") + (r.stderr or ""))
    except subprocess.TimeoutExpired:
        out = "（等了 60 秒还没结束）"
        r = None
    except Exception as e:
        logging.exception("服务操作失败")
        return {"ok": False, "msg": f"{word}未完成。请检查运行记录后重试。"}
    with runtime.log_pipe(log_path(p["id"])).stdin as f:
        f.write(f"在工作台点了{word}\n{out}\n".encode())
    if action == "stop":
        st = launch_status(p)
        problems = []
        if r is None:
            problems.append("停止脚本超时")
        elif r.returncode:
            problems.append(f"停止脚本退出码为 {r.returncode}")
        if st.get("running"):
            problems.append("机器人还在运行")
        elif st.get("loaded"):
            problems.append("机器人服务仍在系统中加载")
        elif not st.get("launchKnown"):
            problems.append("无法核实机器人是否已停止")
        if st.get("autostart") is not False:
            problems.append("未确认开机自启已取消")
        if problems:
            return {"ok": False, "msg": "，".join(problems) + "。请查看运行记录。"}
        return {"ok": True, "msg": "机器人已停止，开机自启已取消。"}
    if action in ("start", "restart"):
        for _ in range(25):  # 等它这一次真的连上飞书（日志里比点按钮更晚的“已连上”）
            st = service_status(p)
            if st.get("running") and (st.get("connected") or 0) >= int(t0):
                return {"ok": True, "msg": f"机器人已{word}，并且已经连上飞书。"
                                           + ("以后开机也会自动启动。" if action == "start" else "")}
            time.sleep(1)
        if not service_status(p).get("running"):
            return {"ok": False, "msg": "机器人未启动，请点「运行记录」查看详情后重试。"}
        return {"ok": False, "msg": f"已经{word}，但没看到它连上飞书。常见原因：网络不通、密钥填错。点「运行记录」看看。"}


def stop_program(pid_):
    p = PROGRAMS.get(pid_)
    if p and p["kind"] == "后台服务":
        return service_action(p, "stop")
    st = compute_status().get(pid_, {})
    if st.get("processUnknown"):
        return {"ok": False, "msg": "暂时看不出它是不是还在运行，所以没有动它。请过几秒再点一次。"}
    if not st.get("running"):
        return {"ok": True, "msg": "它本来就没在运行。"}
    pid = st["pid"]
    procs = ps_snapshot()
    children = {}
    for p, (pp, _, _) in procs.items():
        children.setdefault(pp, []).append(p)
    targets = descendants(pid, children)

    if not procs:
        return {"ok": False, "msg": "暂时看不出它是不是还在运行，所以没有动它。请过几秒再点一次。"}
    # 动手前再核一次：这个编号现在还是刚才认出来的那个程序（同一个启动时刻），不是别的程序顶了它的编号
    if pid not in procs or (st.get("lstart") and procs[pid][1] != st["lstart"]):
        return {"ok": True, "msg": "它刚好自己结束了，不用再停。"}

    def remaining():
        child = POPENS.get(pid_)
        if child is not None:
            child.poll()
        current = ps_snapshot()
        if not current:
            return None
        left = [t for t in targets if t in current and current[t][1] == procs[t][1]]
        if not left and not st.get("external"):
            # 工作台自己启动的程序单独成一组：看这一组里还有没有后来才生出来的
            try:
                os.killpg(pid, 0)
                left = [pid]
            except ProcessLookupError:
                pass
            except OSError:
                left = [pid]
        return left

    def send(sig, alive):
        if not st.get("external") and pid in alive:
            try:
                os.killpg(pid, sig)
            except Exception:
                pass
        for t in alive:
            try:
                os.kill(t, sig)
            except Exception:
                pass

    alive = targets
    for sig, attempts in ((signal.SIGTERM, 50), (signal.SIGKILL, 10)):
        send(sig, alive)
        for _ in range(attempts):
            time.sleep(0.1)
            alive = remaining()
            if alive is None:
                return {"ok": False, "title": "还不确定停下没有",
                        "msg": "已经让它停了，但暂时看不出停下没有。请过几秒看一眼它的状态，还在运行就再点一次。"}
            if not alive:
                break
        if not alive:
            break
    if alive:
        logging.error("停止后仍在运行 %s %s", pid_, alive)
        return {"ok": False, "msg": "没能停掉，它还在运行。请过一会儿再点一次。"}
    with runtime.log_pipe(log_path(pid_)).stdin as f:
        f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} 已在工作台点了停止\n".encode("utf-8"))
    return {"ok": True, "msg": "已停止。"}


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")


def read_log(pid_, max_bytes=200_000):
    p = PROGRAMS.get(pid_)
    if p and p["kind"] == "后台服务":  # 机器人自己记的日志，把带密钥的网址藏起来
        text = SECRET_URL.sub("飞书服务器", tail_text(Path(p["folder"]) / p["logfile"], max_bytes))
        return "\n".join(text.split("\n")[-600:])
    lp = log_path(pid_)
    try:
        with lp.open("rb") as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - max_bytes))
            data = f.read(max_bytes)
    except FileNotFoundError:
        return ""
    text = ANSI.sub("", data.decode("utf-8", errors="replace")).replace("\r\n", "\n")
    return "\n".join(text.split("\n")[-600:])


# ---------------------------------------------------------------- 网页服务
def project_dirs(roots):
    """扫描文件夹下面和 Codex 里登记的项目文件夹现在有哪些（和 scan() 的规则一样）。"""
    out = set()
    for root in roots:
        try:
            out |= {str(p) for p in Path(root).iterdir() if p.is_dir() and not excluded(p) and not p.name.startswith((".", "._"))}
        except OSError:
            pass
    return out | {str(p) for p in codex_projects(roots)}


def module_category_owner(category):
    if not category:
        return None
    for module in SCAN_INFO.get("modules", []):
        if module["name"] == category:
            return category
    names = {module["id"]: module["name"] for module in MODULES}
    for module in MODULES:
        if module.get("category") == category:
            return module["name"]
    for prog in PROGRAMS.values():
        if prog.get("moduleId") and prog.get("category") == category:
            return prog.get("module") or names.get(prog["moduleId"]) or category
    return None


def category_order(settings):
    names = [*settings.get("分类顺序", []), *(p.get("category") for p in PROGRAMS.values())]
    return list(dict.fromkeys(name for name in names if name))


# 已登记的本机 HX 页面可以先使用，完整扫描仍按原规则读取所有项目。
STARTUP_PANELS = []
STARTUP_ERROR = ""

def all_data():
    first = list(STARTUP_PANELS)
    s = get_settings()
    roots = scan_roots(s)
    if not first and (not SCAN_INFO["time"] or roots != SCAN_INFO["roots"]
            or config_signature([str(SETTINGS_FILE)]) != SCAN_INFO.get("settingsSig")
            or project_dirs(roots) != {p["path"] for p in SCAN_INFO["projects"]}
            or s.get("本机模块", []) != SCAN_INFO.get("registrations")
            or (s.get("自动发现模块") and module_sig(roots) != SCAN_INFO.get("autoSig"))
            or config_signature(module_paths(s)) != SCAN_INFO.get("moduleSig")
            or config_signature(SCAN_INFO.get("launchPaths", [])) != SCAN_INFO.get("launchSig")):
        scan()
    status = {} if first else compute_status()
    with LOCK:
        progs = []
        for p in (() if first else PROGRAMS.values()):
            q = dict(p)
            q["status"] = status.get(p["id"], {})
            q["hasLog"] = log_path(p["id"]).exists()
            progs.append(q)
        s = get_settings()
        cats = category_order(s)
        by_id = {p["id"]: p for p in progs}
        for p in progs:
            other = by_id.get(p.get("opensProgram"))
            if other and other["status"].get("running"):
                p["status"] = dict(other["status"])
        registered = {m["id"]: m for m in (first or MODULES)}
        order = order_module_info(s) if s.get("订单模块") else None
        modules = [module_snapshot(registered[key], by_id,
                                   order_portal=bool(order and registered[key]["root"] == order["root"]))
                   for key in module_display_order(s, registered)]
        for module in modules:
            if module.get("pending"):
                module.update(text="正在读取项目", level="wait")
            if order and module["root"] == order["root"]:
                module["orderPortal"] = True
                module["warnings"] = merge_warnings(module["warnings"], order["status"])
                if order["status"]:
                    if not order["status"].get("online"):
                        module.update(text="状态读取失败", statusErr=True, level="err", statusTime=order["status"].get("lastSuccess"))
                    if not module.get("statusErr"):
                        module["text"] = order["status"]["label"]
                    if module["warnings"] and module["level"] != "err":
                        module["level"] = "wait"
        if order and order["status"]:
            order = {**order, "status": {**order["status"], "warnings": [
                w["text"] for w in merge_warnings([], order["status"])]}}
        host = computer_name()
        return {"starting": bool(first), "startupError": STARTUP_ERROR, "pcLabel": display_name(host, s.get("本机名字")), "peerLabel": peer_label(s.get("另一台")), "servePort": PORT,
                "replyMax": replies.REPLY_MAX, "discover": s.get("自动发现模块", False), "settingsError": s.get("设置错误"), "replyMode": s["回复方式"], "peerName": (s.get("另一台") or {}).get("名字", "") if (s.get("另一台") or {}).get("ssh主机名") else "", "legacyModules": [] if first else modules_data(), "orderModule": order, "modules": modules, "host": host, "programs": progs, "projects": [] if first else SCAN_INFO["projects"],
                "roots": SCAN_INFO["roots"], "customRoots": s.get("扫描文件夹", []),
                "scanTime": SCAN_INFO["time"], "workbench": str(BASE),
                "categories": cats, "catIcons": s.get("分类图标", {}), "weeklyBusy": dict(WEEKLY_BUSY),
                "flowSteps": flow.STEP_SETS[s["助手"]], "flowStepSets": flow.STEP_SETS, "ai": s["助手"],
                "flows": [] if first else flows_data(s), "now": time.time()}


def flows_data(settings=None):
    """每个项目的流程进度：有「流程进度.json」的带上内容，没有的只给名字（可以一键加上）。"""
    out = []
    settings = settings if settings is not None else get_settings()
    for pr in SCAN_INFO["projects"]:
        f = Path(pr["path"]) / flow.FILE_NAME
        data = None
        if f.is_file():
            try:
                data = flow.load(f)
                if settings.get("助手") == "Codex":
                    replies.decorate(pr["path"], data, settings["回复方式"])
            except flow.ReadError as e:
                data = dict(flow.blank(Path(pr["path"])), 读不了=str(e))
        elif pr.get("count") is None:   # Codex 里建的项目还没记过进度也先列出来；Codex 第一次记进度时才建文件
            data = flow.blank(Path(pr["path"]))
        item = {"name": pr["name"], "path": pr["path"], "data": data}
        item["needsFlowInit"] = not f.is_file() or flow.needs_notes(f.parent)
        if data:
            tasks = [t for t in [data.get("当前任务"), *data.get("待续任务", [])]
                     if t and t.get("状态") != "完成" and t.get("Claude对话")]
            if settings.get("助手") == "Claude" or tasks:
                chat = chat_info(pr["path"], data, tasks)
                if settings.get("助手") == "Claude":
                    item["chat"] = chat
        out.append(item)
    return out


SESS_DIR = Path.home() / ".claude" / "sessions"
TRANSCRIPT_DIR = Path.home() / ".claude" / "projects"
_SESS_CACHE = {"time": 0, "list": []}
_ASK_CACHE = {}
_TURN_START = {}     # 对话记录文件 -> (这一轮的编号, 这一轮开始的时间)：一轮很长、开头已经读不到时还记得
_TRANSCRIPT_PATHS = {}


def _live_session(d, number):
    """一份对话状态文件 -> 一条开着的对话；不是开着的、或长得不对的返回 None。"""
    if not isinstance(d, dict) or not d.get("sessionId") or type(d.get("pid")) is not int:
        return None
    if not 0 < d["pid"] < 2 ** 31:
        return None
    try:
        os.kill(d["pid"], 0)
    except ProcessLookupError:
        return None           # 进程已经没了，是留下的旧文件
    except OSError:
        pass
    started, status_at = number(d.get("startedAt")), number(d.get("statusUpdatedAt"))
    busy_since = None
    if d.get("status") == "busy" and 0 < status_at <= time.time() * 1000 and status_at >= started:
        busy_since = status_at / 1000
    return {"id": str(d["sessionId"]), "name": str(d.get("name") or "未命名对话"),
            "busy": d.get("status") == "busy", "cwd": d.get("cwd") if isinstance(d.get("cwd"), str) else "",
            "started": started / 1000,
            "busySince": busy_since,
            "updated": (status_at or number(d.get("updatedAt"))) / 1000}


def live_sessions():
    """现在开着的 Claude 对话（3 秒内重复调用用缓存）。"""
    if time.time() - _SESS_CACHE["time"] < 3:
        return _SESS_CACHE["list"]
    out = []
    number = lambda v: v if type(v) in (int, float) and math.isfinite(v) and 0 <= v < 1e14 else 0
    for f in SESS_DIR.glob("*.json"):
        try:
            item = _live_session(load_json(f, {}), number)
        except Exception:     # 这份状态文件长得不对（编号太大、字段类型不对……）：只跳过它，别的对话照常列
            logging.warning("跳过一份读不懂的对话状态文件 %s", f.name)
            continue
        if item:
            out.append(item)
    out.sort(key=lambda x: -x["updated"])
    _SESS_CACHE.update(time=time.time(), list=out)
    return out


def transcript_of(sid, hint=""):
    """对话记录文件：只认 ~/.claude/projects 下面、文件名就是这个对话编号的文件。"""
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid or ""):
        return None
    if hint:
        h = Path(hint)
        try:
            if h.name == sid + ".jsonl" and h.resolve().is_relative_to(TRANSCRIPT_DIR.resolve()) and h.is_file():
                return h
        except OSError:
            pass
    key = (TRANSCRIPT_DIR, sid)
    cached = _TRANSCRIPT_PATHS.get(key)
    if cached and cached.is_file() and cached.resolve().is_relative_to(TRANSCRIPT_DIR.resolve()):
        return cached
    path = next((p for p in TRANSCRIPT_DIR.glob(f"*/{sid}.jsonl") if p.is_file()
                 and p.resolve().is_relative_to(TRANSCRIPT_DIR.resolve())), None)
    if path:
        _TRANSCRIPT_PATHS[key] = path
    return path


def message_text(content):
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(c["text"] for c in content if isinstance(c, dict)
                         and c.get("type") == "text" and isinstance(c.get("text"), str)).strip()
    return ""


def record_content(record):
    """一条对话记录里的正文。记录长得不对（不是预期的样子）就当没有，不让一条坏记录拖垮整页。"""
    message = record.get("message")
    return message.get("content") if isinstance(message, dict) else None


def _human_text(text):
    text = re.sub(r"\[Image: source: [^\]]*\]", "[图片]", _NOISE.sub("", text)).strip()
    if text.startswith(("[SYSTEM NOTIFICATION", "Another Claude session sent a message",
                        "This session is being continued", "Caveat:")):
        return ""
    return text


def user_message(record):
    """这条记录是不是你本人发的话：是就返回那句话。后台通知、定时到点、别的对话传来的话都不算。"""
    if record.get("isMeta") or record.get("isSidechain") or record.get("isCompactSummary"):
        return ""
    if record.get("type") == "attachment":
        # Claude 一轮还没停下时排进来的话。后台通知也是这样排进来的，要看是谁发的
        attachment = record.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
            origin = attachment.get("origin")
            kind = origin.get("kind") if isinstance(origin, dict) else None
            if kind is None:   # 旧记录没写是谁发的：按排队方式认
                kind = "human" if attachment.get("commandMode") in (None, "prompt") else "other"
            if kind == "human":
                return _human_text(message_text(attachment.get("prompt")))
        return ""
    if record.get("type") == "user" and record.get("turnOrigin") in (None, "human"):
        return _human_text(message_text(record_content(record)))
    return ""


def last_ask(path):
    """对话最后一轮：Claude 问你的问题、给的快捷回答、最后一段话的开头、这一轮从什么时候开始。只读文件末尾一段。"""
    try:
        st = path.stat()
    except OSError:
        return {}
    key = (str(path), st.st_mtime, st.st_size)
    if _ASK_CACHE.get(str(path), (None,))[0] == key:
        return _ASK_CACHE[str(path)][1]
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, st.st_size - 800_000))
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    ask, replies, text = "", [], ""
    found_wrap = False
    # 这一轮从什么时候开始：同一轮里你的话（或定时、后台通知）和它带出来的工具结果记着同一个编号，最早那条就是开头
    turn_id, began, turn_closed, at_prompt = None, 0, False, False
    for line in reversed(lines):
        try:
            d = json.loads(line)
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        prompt = d.get("promptId")
        if prompt and not turn_closed and not d.get("isSidechain"):
            if turn_id is None:
                turn_id = prompt
            if prompt == turn_id:
                began = _ts(d.get("timestamp")) or began
                at_prompt = d.get("type") == "user" and bool(message_text(record_content(d)))
            else:
                turn_closed = True
        if user_message(d):
            break
        content = record_content(d)
        if d.get("type") != "assistant" or not isinstance(content, list):
            continue
        for c in reversed(content):
            if not isinstance(c, dict):
                continue
            if c.get("type") == "text" and not text and c.get("text", "").strip():
                text = c["text"].strip()
            if c.get("type") == "tool_use" and str(c.get("name", "")).endswith("wrap_up") and not found_wrap:
                found_wrap = True
                inp = c.get("input") if isinstance(c.get("input"), dict) else {}
                ask = str(inp.get("ask") or "")
                acts = inp.get("actions") or []
                if isinstance(acts, str):
                    try:
                        acts = json.loads(acts)
                    except Exception:
                        acts = []
                if not isinstance(acts, list):
                    acts = []
                replies = [str(a.get("label")) for a in acts if isinstance(a, dict) and a.get("label") and not a.get("action")][:3]
    if turn_id:
        known = _TURN_START.get(str(path))
        if not (turn_closed or at_prompt or st.st_size <= 800_000):   # 这一轮的开头不在读到的这一段里
            began = known[1] if known and known[0] == turn_id else 0
        _TURN_START[str(path)] = (turn_id, began)
    res = {"ask": ask[:200], "replies": replies, "text": re.sub(r"\s+", " ", text)[:160], "began": began, "wrapped": found_wrap}
    _ASK_CACHE[str(path)] = (key, res)
    return res


# Claude 在后台等结果（等定时任务、等 Codex 交回、等程序跑完）时，对话记录里会有「已在后台开始」，
# 等到了会有一条带 <status> 的「后台任务通知」，或者 Claude 自己用 TaskStop 停掉。只开了没结束的，就是还在等。
BG_START = re.compile(r"^(?:Command running in background with ID: |Monitor started \(task )([a-z0-9]{6,16})\b")
BG_NOTE = re.compile(r"<task-id>([a-z0-9]{6,16})</task-id>.*?<status>([a-z_]+)</status>")
BG_MAX_AGE = 6 * 3600          # 等了 6 小时还没结果，就不算“在等”了，照常提醒你
_BG_CACHE = {}


def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0


def _result_text(c):
    v = c.get("content")
    if isinstance(v, list):
        v = "".join(x.get("text", "") for x in v if isinstance(x, dict))
    return v if isinstance(v, str) else ""


def bg_waits(path, since=0):
    """对话里还在后台等着的任务：{"n": 几个, "since": 最早那个从什么时候开始等}，没有就是 None。
    since 是对话这次打开的时间：对话重开过，之前开的后台任务已经没了，不算。只读文件末尾一段。"""
    try:
        st = path.stat()
    except OSError:
        return None
    key = (st.st_mtime, st.st_size, since)
    hit = _BG_CACHE.get(str(path))
    if hit and hit[0] == key:
        res = hit[1]
    else:
        try:
            with open(path, "rb") as fh:
                fh.seek(max(0, st.st_size - 4_000_000))
                lines = fh.read().decode("utf-8", errors="replace").splitlines()
        except OSError:
            return None
        started, ended = {}, set()
        for line in lines:
            if "<task-notification>" in line:
                ended.update(tid for tid, status in BG_NOTE.findall(line) if status not in ("running", "pending"))
            if '"tool_result"' not in line and '"TaskStop"' not in line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            content = (d.get("message") or {}).get("content")
            for c in content if isinstance(content, list) else []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_result":
                    m = BG_START.match(_result_text(c).lstrip())
                    if m:
                        started.setdefault(m.group(1), _ts(d.get("timestamp")))
                elif c.get("type") == "tool_use" and c.get("name") == "TaskStop":
                    ended.add(str((c.get("input") or {}).get("task_id") or ""))
        res = [t for tid, t in started.items() if tid not in ended and t >= since]
        _BG_CACHE[str(path)] = (key, res)
    res = [t for t in res if time.time() - t < BG_MAX_AGE]
    return {"n": len(res), "since": min(res)} if res else None


# Claude 用 CronCreate 约好到点自己回来接着做时，对话记录里有一条带 nextFireAt（几点到点）的结果；
# 到点那一刻会进来一条 turnOrigin 为 scheduled、内容就是当时约好那段话的消息。这种定时只在这次打开的对话里有效。
TIMER_GRACE = 30 * 60           # 过了约好的时间 30 分钟还没回来，就不算“在等”了，照常提醒你
TIMER_RECUR_MAX = 7 * 86400     # 每隔一段时间回来一次的那种，最多算 7 天（Claude 那边 7 天后自动停）
_TIMER_CACHE = {}


def _fired_text(content):
    if isinstance(content, list):
        content = "".join(x.get("text", "") for x in content if isinstance(x, dict) and x.get("type") == "text")
    return content.strip()[:200] if isinstance(content, str) else ""


TIMER_LOCK = threading.Lock()


def timer_waits(path, since=0):
    with TIMER_LOCK:
        return _timer_waits(path, since)


def _timer_waits(path, since):
    """对话里约好了、还没到点回来的定时：{"n": 几个, "due": 最近一次到点的时间（不知道就是 0）}，没有就是 None。
    since 是对话这次打开的时间：对话重开过，之前约的定时已经没了，不算。读过的部分记在缓存里，只读新写进来的。"""
    try:
        st = path.stat()
    except OSError:
        return None
    c = _TIMER_CACHE.get(str(path))
    if not c or c["ino"] != st.st_ino or st.st_size < c["pos"]:
        c = {"pos": 0, "ino": st.st_ino, "asks": {}, "made": {}, "gone": set(), "fired": []}
        _TIMER_CACHE[str(path)] = c
    if st.st_size > c["pos"]:
        try:
            with open(path, "rb") as fh:
                fh.seek(c["pos"])
                chunk = fh.read(st.st_size - c["pos"])
        except OSError:
            return None
        end = chunk.rfind(b"\n") + 1          # 最后半行可能还没写完，下次再读
        c["pos"] += end
        for raw in chunk[:end].splitlines():
            if not any(k in raw for k in (b'"CronCreate"', b'"CronDelete"', b'"nextFireAt"', b'"turnOrigin":"scheduled"')):
                continue
            try:
                d = json.loads(raw)
            except Exception:
                continue
            content = (d.get("message") or {}).get("content")
            if d.get("turnOrigin") == "scheduled":
                c["fired"].append((_ts(d.get("timestamp")), _fired_text(content)))
                continue
            items = [x for x in content if isinstance(x, dict)] if isinstance(content, list) else []
            for x in items:
                if x.get("type") == "tool_use" and x.get("name") == "CronCreate":
                    c["asks"][x.get("id")] = str((x.get("input") or {}).get("prompt") or "").strip()[:200]
                elif x.get("type") == "tool_use" and x.get("name") == "CronDelete":
                    c["gone"].add(str((x.get("input") or {}).get("id") or ""))
            r = d.get("toolUseResult")
            if isinstance(r, dict) and r.get("id") and r.get("nextFireAt"):
                ask = next((c["asks"].get(x.get("tool_use_id"), "") for x in items if x.get("type") == "tool_result"), "")
                c["made"][str(r["id"])] = {"at": _ts(d.get("timestamp")), "next": (r.get("nextFireAt") or 0) / 1000,
                                           "recur": bool(r.get("recurring")), "durable": bool(r.get("durable")), "ask": ask}
    now, dues, starts = time.time(), [], []
    for tid, m in c["made"].items():
        if tid in c["gone"] or (m["at"] < since and not m["durable"]):
            continue
        if m["recur"]:
            if now - m["at"] < TIMER_RECUR_MAX:
                starts.append(m["at"])
                dues.append(m["next"] if m["next"] > now else 0)
            continue
        came = any(ts >= m["at"] and (txt == m["ask"] if m["ask"] else ts >= m["next"] - 120) for ts, txt in c["fired"])
        if came or now > m["next"] + TIMER_GRACE:
            continue
        starts.append(m["at"])
        dues.append(m["next"])
    if not dues:
        return None
    return {"n": len(dues), "due": min((x for x in dues if x), default=0), "since": min(starts)}


def chat_info(project_path, data, tasks=()):
    """这个项目绑定的对话（最近一次在这个项目里干活的那个）+ 这个项目里其他开着的对话。"""
    pp = str(project_path)
    sessions = live_sessions()
    here = [x for x in sessions if x["cwd"] == pp or x["cwd"].startswith(pp + os.sep)]
    c = data.get("Claude") or {}
    sid = str(c.get("对话") or "")
    by_id = {x["id"]: x for x in reversed(sessions)}
    summaries = {}

    def summary(chat_id, live):
        key = (chat_id, bool(live))
        if key in summaries:
            return summaries[key]
        busy = bool(live and live["busy"])
        active = chat_id == sid
        info = {"id": chat_id, "name": live["name"] if live else "", "open": bool(live),
                "busy": busy, "working": bool(c.get("在干活")) if active else busy,
                "time": (c.get("时间") if active else (live or {}).get("updated")) or 0}
        tp = transcript_of(chat_id, c.get("记录文件", "") if active else "")
        if tp:
            try:
                info.update(last_ask(tp))
                if not live and not active:
                    info["time"] = tp.stat().st_mtime
                if live and not busy:
                    info["bg"] = bg_waits(tp, live["started"])
                    info["timer"] = timer_waits(tp, live["started"])
                    # 约过的定时只在那次对话里有效：对话重开过，定时就没了，到点不会自己接着做
                    info["lostTimer"] = not info["timer"] and bool(timer_waits(tp, 0))
            except Exception:    # 这一条对话的记录读不了：只是这条看不出状态，别的项目照常显示
                logging.exception("对话记录读不了 %s", tp)
        summaries[key] = info
        return info

    bound = summary(sid, next((x for x in here if x["id"] == sid), None)) if sid else None
    for task in tasks:
        chat_id = task["Claude对话"]
        task["_claude"] = {"ask": "", "replies": [], "text": "", "bg": None, "timer": None, "wrapped": False, "lostTimer": False,
                           **summary(chat_id, by_id.get(chat_id))}
    others = [{"id": x["id"], "name": x["name"], "busy": x["busy"], "updated": x["updated"]} for x in here if x["id"] != sid][:8]
    return {"bound": bound, "others": others}


_TUNNEL = {"proc": None, "key": None}
_TUNNEL_LOCK = threading.Lock()


def peer_instance(info):
    if isinstance(info, dict) and info.get("applicationId") == runtime.APP_ID:
        identity = info.get("instanceId")
        if isinstance(identity, str) and re.fullmatch("[a-f0-9]{64}", identity):
            return identity
    return None


def trusted_peer_instance(host):
    # 通过配置的、已核验主机密钥的 SSH 主机独立读取标识，兼容主机别名和同名电脑。
    command = "/usr/bin/curl --noproxy '*' -fsS --max-time 3 http://127.0.0.1:8765/ping"
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                             "-o", "ConnectTimeout=5", host, command], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=10, check=True)
    return peer_instance(json.loads(result.stdout))


def peer_answers(port, expected):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", "/ping")
        r = conn.getresponse()
        info = json.loads(r.read(8192)) if r.status == 200 else {}
        return bool(expected and peer_instance(info) == expected)
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def port_taken(port):
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def open_peer():
    """在这台电脑上打开另一台电脑的工作台：用已有的 SSH 登录开一条只给本机用的通道，不改两边的安全设置。"""
    peer = get_settings().get("另一台") or {}
    host = peer.get("ssh主机名", "")
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", host):
        return {"ok": False, "msg": "设置里还没配好另一台电脑。"}
    port = peer.get("转发端口", 8777)
    if type(port) is not int or not 1024 < port < 65536 or port == PORT:
        return {"ok": False, "msg": "设置里另一台电脑的转发端口不对，请告诉 Claude 来改。"}
    url = f"http://127.0.0.1:{port}/"
    name = peer_label(peer)
    try:
        expected = trusted_peer_instance(host)
    except (ValueError, OSError, subprocess.SubprocessError):
        expected = None
    if not expected:
        return {"ok": False, "msg": f"{name} 连不上。请确认 {name} 开着、它的工作台也开着，过一会儿再试。"}
    verified = {"ok": True, "url": url, "instanceId": expected}
    with _TUNNEL_LOCK:
        proc = _TUNNEL["proc"]
        if proc and proc.poll() is None and _TUNNEL["key"] != (host, port):
            proc.terminate()
            proc = None
        if port_taken(port):
            # 通道已经开着（可能是工作台重启前开的），确认后面真是工作台再用
            if peer_answers(port, expected):
                return verified
            return {"ok": False, "msg": f"这台电脑的 {port} 端口现在连着的不是{name} 工作台，所以没有连。请告诉 Claude 来查。"}
        if not (proc and proc.poll() is None):
            log_dir = DATA_DIR / "日志"
            log_dir.mkdir(parents=True, exist_ok=True)
            err = open(log_dir / "通道.log", "ab")
            err.write(f"\n{datetime.now():%Y-%m-%d %H:%M:%S} 打开到 {host} 的通道，本机端口 {port}\n".encode())
            err.flush()
            proc = subprocess.Popen(
                ["ssh", "-N", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=yes",
                 "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
                 # 不借用共享连接：通道归工作台自己管，断了下次点按钮会重开
                 "-o", "ControlMaster=no", "-o", "ControlPath=none",
                 "-L", f"127.0.0.1:{port}:127.0.0.1:8765", host],
                stdin=subprocess.DEVNULL, stdout=err, stderr=err, start_new_session=True)
            err.close()
            _TUNNEL.update(proc=proc, key=(host, port))
    deadline = time.time() + 12
    while time.time() < deadline:
        if proc.poll() not in (None, 0):          # 退出码 0 是交给了已有的连接，接着等它答应
            logging.error("到 %s 的通道没开成，退出码 %s，详情见 日志/通道.log", host, proc.returncode)
            return {"ok": False, "msg": f"{name} 连不上。请看看 {name} 开着没有、网络通不通，过一会儿再试。"}
        if peer_answers(port, expected):
            return verified
        time.sleep(0.3)
    return {"ok": False, "msg": f"{name} 工作台没有回应。请在 {name} 上双击桌面的「{name} 工作台」图标，再回来点一次。"}


class PeerIdentityError(ValueError):
    pass


_PEER = {"token": None, "data": None, "time": 0}
_PEER_CACHE_LOCK = threading.Lock()
PEER_ACTIONS = {"data": ("GET", "/api/data"), "history": ("POST", "/api/chat-history"), "reply": ("POST", "/api/chat-reply")}

CHAT_ACTIONS = {"live":"/api/chat-live", "send":"/api/chat-send", "cancel":"/api/chat-cancel"}
PEER_ACTIONS.update({action:("POST",path) for action,path in CHAT_ACTIONS.items()})
CHAT_FIELDS = {"live":{"target","before","after","file"}, "send":{"target","text","requestId"},
               "cancel":{"target","receipt"}, "history":{"target","before"}, "reply":{"targets","text","tid","iid"}}


def peer_call(port, method, path, body, expected):
    """经通道调另一台工作台的接口。另一台的钥匙从它首页里取，钥匙换了（它重启过）就重取一次。"""
    for attempt in (1, 2):
        token = _PEER["token"]
        if not token or hashlib.sha256(token.encode()).hexdigest() != expected:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request("GET", "/")
                page = conn.getresponse().read(400_000).decode("utf-8", "replace")
            finally:
                conn.close()
            m = re.search(r'const TOKEN = "([^"]+)"', page)
            if not m or hashlib.sha256(m[1].encode()).hexdigest() != expected:
                raise PeerIdentityError("通道对端身份已变，请重新打开工作台。")
            token = _PEER["token"] = m[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=40)
        try:
            data = json.dumps(body or {}).encode() if method == "POST" else None
            conn.request(method, path, body=data, headers={"X-Token": token, "Content-Type": "application/json"})
            r = conn.getresponse()
            status, raw = r.status, r.read(8_000_000)
        finally:
            conn.close()
        if status == 403 and attempt == 1:
            _PEER["token"] = None
            continue
        return json.loads(raw or b"{}")
    raise ValueError("另一台的工作台不认这台的请求")


def peer_proxy(body):
    """只转允许的工作台动作，并核对对端身份。"""
    action = body.get("action")
    if action not in PEER_ACTIONS:
        return {"ok": False, "msg": "不支持的操作。"}
    if action in ("send","reply"):
        error = replies.reply_error(body.get("text"))
        if error:
            return {"ok": False, "msg": error}
    if action != "data" and set(body)-{"action"}-CHAT_FIELDS[action]:
        return {"ok":False,"msg":"只能按项目、任务或现在清单选择。"}
    opened = open_peer()
    if not opened.get("ok"):
        return opened
    port = int(opened["url"].rstrip("/").rsplit(":", 1)[1])
    expected = opened["instanceId"]
    with _PEER_CACHE_LOCK:
        generation = _PEER.get("generation", 0)
        if action == "data" and _PEER.get("instance") == expected and _PEER["data"] and time.time() - _PEER["time"] < 8:
            return _PEER["data"]
    method, path = PEER_ACTIONS[action]
    payload = None
    if action in CHAT_FIELDS:
        payload = {key:body[key] for key in CHAT_FIELDS[action] if key in body}
    try:
        out = peer_call(port, method, path, payload, expected)
    except PeerIdentityError as exc:
        return {"ok": False, "msg": str(exc)}
    except (OSError, ValueError, http.client.HTTPException) as exc:
        logging.warning("经通道调另一台失败：%s %s", action, exc)
        name = peer_label(get_settings().get("另一台")) or "另一台电脑"
        if action=="cancel":
            return {"ok":False,"msg":f"还不确定 {name} 是否已撤回，请查看这条回复的状态。"}
        if action in ("reply","send"):
            return {"ok": False, "msg": f"还不确定 {name} 的 Codex 收到没有。请先看送达状态。"}
        return {"ok": False, "msg": f"{name} 连不上，过一会儿再试。"}
    if action == "data":
        if out.get("ok") is False:
            return out
        out = {"ok": True, "flows": out.get("flows") or [], "replyMode": out.get("replyMode")}
        with _PEER_CACHE_LOCK:
            if _PEER.get("generation", 0) == generation:
                _PEER.update(data=out, time=time.time(), instance=expected)
    elif action in ("reply","send","cancel"):
        with _PEER_CACHE_LOCK:
            _PEER.update(data=None, time=0, generation=_PEER.get("generation", 0) + 1)
        peer = get_settings().get("另一台")
        if peer and (out.get("ok") or out.get("accepted")):
            try:
                for delay in (0, 3):
                    timer = threading.Timer(delay, overview.refresh_peer, args=(peer,), kwargs={"fresh": True})
                    timer.daemon = True
                    timer.start()
            except Exception:   # 只是“马上重读一次”没起来：回复已经发过去了，照实告诉你，清单按每分钟一次照常更新
                logging.exception("发完回复后马上重读另一台没起来")
    return out


_VIEW_CACHE = {}
_NOISE = re.compile(r"<(system-reminder|task-notification|local-command-[a-z]+|command-[a-z]+|cross-session-message"
                    r"|ci-monitor-event|side-sessions-event)\b[^>]*>.*?</\1>", re.S)


def recent_messages(path, limit=6):
    """对话最近几轮：你说的话，和 Claude 每一轮最后说的那段。只读文件末尾一段，工具调用和系统提示不算。"""
    try:
        st = path.stat()
    except OSError:
        return []
    key = (st.st_mtime, st.st_size, limit)
    hit = _VIEW_CACHE.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, st.st_size - 3_000_000))
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    turns = []
    for line in lines:
        try:
            d = json.loads(line)
        except Exception:
            continue
        if not isinstance(d, dict) or d.get("isSidechain") or d.get("isMeta") or d.get("isCompactSummary"):
            continue
        kind, content = d.get("type"), record_content(d)
        text = user_message(d)
        if text:
            turns.append({"who": "you", "text": text, "time": _ts(d.get("timestamp"))})
        elif kind == "assistant" and (text := message_text(content)):
            item = {"who": "ai", "text": text, "time": _ts(d.get("timestamp"))}
            if turns and turns[-1]["who"] == "ai":
                turns[-1] = item          # 同一轮里只留最后一段
            else:
                turns.append(item)
    out = turns[-limit * 2:]
    for m in out:
        if len(m["text"]) > 1500:
            m["text"] = m["text"][:1500].rstrip() + "…"
            m["cut"] = True
    _VIEW_CACHE[str(path)] = (key, out)
    return out


CHAT_GONE = "这条对话没读出来。请在左边再点一次这件事；还不行，就到 Claude 里找到它回复。"
TASK_MOVED = "这件事换了对话，或者已经不在办了。请在左边重新点一下这件事。"


def task_chat(data, tid):
    """任务自己记着的那条 Claude 对话：返回 (这个任务还在不在办, 对话编号)。"""
    task = next((t for t in [data.get("当前任务"), *data.get("待续任务", [])] if t and t.get("任务编号") == tid), None)
    return bool(task and task["状态"] != "完成"), str((task or {}).get("Claude对话") or "")


def selected_chat(project, data, sid):
    info = chat_info(project, data)
    bound = info["bound"]
    chosen = next((x for x in info["others"] if x["id"] == sid), None)
    hint = ""
    if bound and bound["id"] == sid:
        chosen = bound
        hint = (data.get("Claude") or {}).get("记录文件", "")
    if not chosen:
        chosen = next((x for x in live_sessions() if x["id"] == sid and
                       (x["cwd"] == project or x["cwd"].startswith(project + os.sep))), None)
    if not chosen and any(t.get("Claude对话") == sid for t in replies.chats.all_tasks(data)):
        chosen = {"id": sid, "name": "", "open": False}   # 这个项目的任务记着的对话，现在没开着
    if not chosen:
        return None, None
    tp = transcript_of(sid, hint)
    if not chosen.get("open", True) and not tp:
        return None, None
    return chosen, tp


def chat_view(path, sid="", tid=""):
    """给「现在」页右边看的：这件事所在项目的 Claude 对话最近几轮，和它最后问你的问题。只读。"""
    path = str(path or "")
    pp = next((pr["path"] for pr in sorted(SCAN_INFO["projects"], key=lambda x: -len(x["path"]))
               if path == pr["path"] or path.startswith(pr["path"] + os.sep)), None)
    if not pp:
        return {"ok": False, "msg": "这件事不在这台电脑的项目里。"}
    try:
        data = flow.load(Path(pp) / flow.FILE_NAME) or {}
    except Exception:
        data = {}
    if tid:   # 指明了是哪件事：只认这个任务现在记着的那条对话，页面带来的旧编号不算
        alive, sid = task_chat(data, tid)
        if not alive:
            return {"ok": False, "msg": TASK_MOVED}
    explicit = bool(sid)
    # 说不出这件事是哪条对话（任务没记，或者只知道项目）：只能给项目最近那条，页面要提醒、不能带着回复去打开
    unsure = not explicit
    sid = sid or str((data.get("Claude") or {}).get("对话") or "")
    chosen, tp = selected_chat(pp, data, sid) if sid else (None, None)
    if explicit and not chosen:
        return {"ok": False, "msg": CHAT_GONE}
    if not chosen:
        return {"ok": True, "project": pp, "sid": "", "name": "", "messages": [], "ask": "", "replies": []}
    asked = last_ask(tp) if tp else {}
    return {"ok": True, "project": pp, "sid": sid, "name": chosen.get("name") or "", "unsure": unsure,
            "open": bool(chosen.get("open", True)), "busy": bool(chosen.get("busy")),
            "messages": recent_messages(tp) if tp else [], "ask": asked.get("ask", ""), "replies": asked.get("replies", [])}


def open_chat(project_path, sid, reply="", tid=""):
    """在 Claude 应用里打开这个对话（你在那边回复）。只能打开这个项目绑定的或正在这个项目里开着的对话。"""
    pp = str(project_path)
    if pp not in {pr["path"] for pr in SCAN_INFO["projects"]}:
        return {"ok": False, "msg": "找不到这个项目，请刷新网页。"}
    data = None
    try:
        data = flow.load(Path(pp) / flow.FILE_NAME)
    except Exception:
        pass
    if tid and task_chat(data or {}, tid) != (True, sid):   # 带着这件事的回复去打开：对话必须还是这件事现在记着的那条
        return {"ok": False, "msg": TASK_MOVED}
    chosen, _ = selected_chat(pp, data or {}, sid)
    if not chosen:
        return {"ok": False, "msg": CHAT_GONE}
    # 快捷回答：先放进剪贴板（你到对话里按 ⌘V 再回车就是你本人回复）
    copied = False
    error = replies.reply_error(reply, optional=True)
    if error:
        return {"ok": False, "msg": error}
    if reply:
        try:
            copied = subprocess.run(["pbcopy"], input=reply, text=True, timeout=5).returncode == 0
        except Exception:
            copied = False
    # 和 claude --desktop --resume 用的是同一个链接：claude://resume?session=<对话编号>，由 Claude 应用自己打开
    url = "claude://resume?session=" + sid
    result = checked_open([url], failure="对话没能打开。请先打开 Claude 应用，再点一次。")
    if not result["ok"]:
        return result
    if reply:
        short = reply if len(reply) <= 20 else reply[:20] + "…"
        return {"ok": True, "copied": copied,
                "msg": f"已复制“{short}”，对话已打开。还差两步：在 Claude 里按 ⌘ 加 V 粘贴，再按回车发出。" if copied
                       else "已打开对话，但回复没复制上。请回工作台选中回复按 ⌘C，再到 Claude 里粘贴"}
    return {"ok": True, "msg": "已在 Claude 应用里打开这个对话，去那边回复就行。"}


def now_local():
    settings = get_settings()
    projects = project_dirs(scan_roots(settings))
    sessions = live_sessions() if settings.get("助手") == "Claude" else []
    sessions = [dict(session) for session in sessions]
    for session in sessions:
        try:
            transcript = transcript_of(session["id"])
            if session["busy"]:
                # 在忙的：这一轮从你发话（或定时、后台通知）那一刻算起。状态文件里的时间一轮中途会被刷新，不能用
                session["start"] = (last_ask(transcript).get("began") if transcript else 0) or None
            elif transcript and (bg := bg_waits(transcript, session["started"])):
                session["start"] = bg["since"]
                session["waiting"] = "后台等待结果"
            elif transcript and (timer := timer_waits(transcript, session["started"])):
                session["start"] = timer["since"]
                session["waiting"] = "已设定时唤醒"
                session["due"] = timer.get("due") or 0
        except Exception:    # 这一条对话的记录读不了：只是它不报时长和等待，清单照常出
            logging.exception("对话记录读不了 %s", session.get("id"))
    data = overview.collect(projects, computer_name(), DATA_DIR, CODEX_DIR / "sessions", sessions,
                            label=settings.get("本机名字"), assistant=settings.get("助手") or "Claude",
                            codex_status=replies.chats.status)
    data["local"] = True
    data["claudeTracked"] = settings.get("助手") == "Claude"
    return data


_SNAPSHOT_LOCK = threading.Lock()


def refresh_local_snapshot(force=False):
    with _SNAPSHOT_LOCK:
        data = now_local()
        # 远端每分钟读取一次。复用服务的扫描结果，短命令无需重扫整个会话目录。
        snapshot = DATA_DIR / "现在快照.json"
        try:
            updated = snapshot.stat().st_mtime
        except FileNotFoundError:
            updated = 0
        with overview.STATE_LOCK:
            overview.SNAPSHOT.update(data)
        if force or time.time() - updated >= 30:
            write_json(snapshot, data)
        return data


def readonly_now():
    if os.environ.get("WORKBENCH_FRESH_NOW") == "1":
        return now_local()
    snapshot = load_json(DATA_DIR / "现在快照.json", {})
    if isinstance(snapshot, dict) and isinstance(snapshot.get("checked"), (int, float)) and 0 <= time.time() - snapshot["checked"] < 60:
        return overview.snapshot_defaults(snapshot) if isinstance(snapshot.get("waiting"), list) else now_local()
    return now_local()


def flow_init(path):
    if path not in {pr["path"] for pr in SCAN_INFO["projects"]}:
        return {"ok": False, "msg": "找不到这个项目，请刷新网页。"}
    if not Path(path).is_dir():
        return {"ok": False, "msg": "项目文件夹不在了（D 盘没插？）"}
    try:
        flow.init(path)
    except OSError as exc:
        logging.error("给项目加流程没建完整 %s %s", path, exc)
        return {"ok": False, "msg": "流程没建完整。请看看这个项目文件夹是不是还在、有没有被挪走或锁住，然后再点一次，会自动补齐。"}
    return {"ok": True}


def open_link(pid_, which):
    """打开卡片上的快捷按钮：只能打开程序信息里事先写好的位置，网页不能随便指定路径。"""
    p = PROGRAMS.get(pid_)
    if not p:
        return {"ok": False, "msg": "找不到这个程序，请刷新网页。"}
    if which == "latest" and p.get("latestDir"):
        lf = latest_file(Path(p["folder"]) / p["latestDir"])
        if not lf:
            return {"ok": False, "msg": "报告文件夹里还没有报告。先点「开始对账」。"}
        target = Path(p["folder"]) / p["latestDir"] / lf["name"]
    else:
        try:
            target = Path(p.get("links", [])[int(which)][1])
        except (ValueError, IndexError, TypeError):
            return {"ok": False, "msg": "这个按钮失效了，请刷新网页。"}
    if not target.exists():
        return {"ok": False, "msg": f"找不到：{target}（D 盘没插？）"}
    return checked_open([str(target)])


class Handler(BaseHTTPRequestHandler):
    server_version = "Workbench"

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def token_ok(self):
        return self.headers.get("X-Token") == TOKEN

    def do_GET(self):
        if not self.host_ok():
            return self.send(403, "forbidden", "text/plain")
        u = urlparse(self.path)
        path = unquote(u.path)
        q = parse_qs(u.query)
        if path == "/ping":
            return self.send(200, dict(runtime.identity(__file__), instanceId=INSTANCE_ID))
        if path == "/":
            html = PAGE_FILE.read_text("utf-8").replace("__TOKEN__", TOKEN)
            return self.send(200, html, "text/html; charset=utf-8")
        if path == "/hx-panel":
            if not self.hx_registered() or not hx_panel.available():
                return self.send(404, "售后核对入口不可用，请返回程序栏检查。", "text/plain; charset=utf-8")
            return self.send(200, (hx_panel.ROOT / "工作台内页.html").read_bytes(), "text/html; charset=utf-8",
                             {"X-Frame-Options": "SAMEORIGIN"})
        if path.startswith("/view/"):
            return self.serve_file(path)
        if not path.startswith("/api/"):
            return self.send(404, "not found", "text/plain")
        if not self.token_ok():
            return self.send(403, {"ok": False, "msg": "请刷新网页"})
        if path == "/api/now":
            return self.send(200, overview.combined())
        if path == "/api/data":
            return self.send(200, all_data())
        if path == "/api/log":
            return self.send(200, {"text": read_log(q.get("id", [""])[0])})
        return self.send(404, {"ok": False})

    def serve_file(self, path):
        parts = path.split("/", 3)  # ['', 'view', id, rel]
        if len(parts) < 4:
            return self.send(404, "not found", "text/plain")
        p = PROGRAMS.get(parts[2])
        if not p:
            return self.send(404, "not found", "text/plain")
        base = Path(p.get("webRoot", p["folder"])).resolve()
        target = (base / parts[3]).resolve()
        if not (target == base or str(target).startswith(str(base) + os.sep)) or not target.is_file():
            return self.send(404, "not found", "text/plain")
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        content = target.read_bytes()
        if p.get("webRoot") and parts[3] == p["file"]:
            content = content.replace(b'<base href="/">', f'<base href="/view/{p["id"]}/">'.encode())
        return self.send(200, content, ctype)

    def hx_registered(self):
        with LOCK:
            return any(m["root"] == str(hx_panel.ROOT) and any(i["type"] == "hx-panel" for i in m["items"])
                       for m in (STARTUP_PANELS or MODULES))

    def do_POST(self):
        if not self.host_ok() or not self.token_ok():
            return self.send(403, {"ok": False, "msg": "请刷新网页"})
        path = urlparse(self.path).path
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 <= n <= 1024 * 1024:
                return self.send(413, {"ok":False,"msg":"请求过大"})
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            return self.send(400, {"ok":False,"msg":"请求格式有误"})
        pid_ = body.get("id", "")
        try:
            settings = get_settings()
            if settings.get("设置错误") and path in ("/api/rename", "/api/hide", "/api/add", "/api/remove", "/api/roots",
                    "/api/setcat", "/api/catrename", "/api/catdelete", "/api/catmove", "/api/order-module/add", "/api/module-order"):
                return self.send(409, {"ok": False, "msg": settings["设置错误"]})
            mode = settings["回复方式"]
            if STARTUP_PANELS and path != "/api/hx-panel":
                return self.send(503, {"ok": False, "msg": "正在读取其他项目，请稍后再试。"})
            if path == "/api/hx-panel":
                origin = self.headers.get("Origin")
                if (self.client_address[0] != "127.0.0.1" or self.headers.get("Host") not in
                    (f"127.0.0.1:{PORT}", f"localhost:{PORT}") or
                    (origin and origin != "http://" + self.headers["Host"]) or not self.hx_registered()):
                    return self.send(403, {"ok": False, "msg": "请从本机工作台的程序栏进入。"})
                return self.send(200, hx_panel.dispatch(body, checked_open))
            if path == "/api/copy-reply":
                text = body.get("text")
                error = replies.reply_error(text)
                if error:
                    return self.send(400, {"ok": False, "msg": error})
                copied = subprocess.run(["pbcopy"], input=text, text=True, timeout=5, check=False).returncode == 0
                return self.send(200, {"ok": copied, "msg": "已复制回复。" if copied else "请选中回复文字，按 ⌘C 复制。"})
            if path == "/api/peer-open":
                opened = open_peer()
                return self.send(200, {k:v for k,v in opened.items() if k != "instanceId"})
            if path in (*CHAT_ACTIONS.values(), "/api/peer", "/api/chat-history", "/api/chat-reply"):
                origin = self.headers.get("Origin")
                if self.client_address[0] != "127.0.0.1" or (origin and origin != "http://" + self.headers.get("Host", "")):
                    label = display_name(computer_name(), settings.get("本机名字"))
                    return self.send(403, {"ok":False, "msg":f"请从{label} 工作台打开。"})
            if path == "/api/peer":
                return self.send(200, peer_proxy(body))
            if path == "/api/chat-view":
                if mode != "打开Claude对话":
                    return self.send(200, {"ok": False, "msg": "这台工作台使用其他回复方式，请刷新页面。"})
                return self.send(200, chat_view(body.get("path", ""), str(body.get("id", "")), str(body.get("tid", ""))))
            if path == "/api/openchat":
                if mode != "打开Claude对话":
                    return self.send(400, {"ok": False, "msg": "这台工作台使用其他回复方式，请刷新页面。"})
                return self.send(200, open_chat(body.get("path", ""), str(body.get("id", "")), body.get("text", ""), str(body.get("tid", ""))))
            if path in ("/api/chat-history","/api/chat-reply", *CHAT_ACTIONS.values()):
                action = next(k for k, (_, route) in PEER_ACTIONS.items() if route==path)
                if action in ("reply","send") and "text" in body and replies.reply_error(body["text"]):
                    return self.send(400, {"ok":False,"msg":replies.reply_error(body["text"])})
                if set(body)-CHAT_FIELDS[action]:
                    return self.send(400, {"ok":False,"msg":"只能按项目、任务或现在清单选择。"})
                if action in ("reply","send","cancel") and mode!=replies.DIRECT:
                    return self.send(400, {"ok":False,"msg":replies.send_block(mode,None,None,None)})
                projects = {p["path"] for p in SCAN_INFO["projects"]}
                if action in CHAT_ACTIONS:
                    if settings.get("助手")!="Codex":
                        return self.send(400, {"ok":False, "msg":"这台工作台没有使用 Codex 对话。"})
                    def snapshot():
                        with overview.STATE_LOCK:
                            return dict(overview.SNAPSHOT)
                    if action=="live":
                        result = replies.live_page(body,projects,snapshot,mode)
                    elif action=="send":
                        result = replies.free_send(body,projects,snapshot,mode)
                    else:
                        result = replies.cancel(body,projects,snapshot)
                    return self.send(200,result)
                if path == "/api/chat-reply":
                    result = replies.send_group(body, projects, mode)
                    if result.get("accepted"):
                        try:
                            refresh_local_snapshot(force=True)
                        except Exception:
                            logging.exception("回复已送达，更新现在快照失败")
                            result["msg"] += "（左边的清单要过一会儿才会变。）"
                    return self.send(200, result)
                return self.send(200, replies.chat_page(body, projects))
            if path == "/api/usage-refresh":   # 额度区「立即更新」
                result = usage_refresh.refresh()
                if result["ok"]:
                    try:
                        refresh_local_snapshot(force=True)
                    except Exception:
                        logging.exception("额度已记下，更新现在快照失败")
                return self.send(200, result)
            if path == "/api/scan":
                scan()
                return self.send(200, {"ok": True})
            if path == "/api/activate":
                p = PROGRAMS.get(pid_, {})
                pid = compute_status().get(pid_, {}).get("pid") if p.get("kind") == "桌面程序" else None
                if not pid:
                    return self.send(200, {"ok": False, "msg": "没有找到运行中的桌面窗口。"})
                script = ("ObjC.import('AppKit'); "
                          f"const app=$.NSRunningApplication.runningApplicationWithProcessIdentifier({int(pid)}); "
                          "if(!app.activateWithOptions(2)) throw Error('未能显示窗口')")
                result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script], capture_output=True, timeout=5)
                return self.send(200, {"ok": result.returncode == 0, "msg": "已切到桌面程序。" if result.returncode == 0 else "请从程序坞打开该窗口。"})
            if path == "/api/order-module/add" and settings.get("订单模块"):
                with LOCK:
                    settings = json.loads(SETTINGS_FILE.read_text("utf-8"))
                    before = len(settings.get("本机模块", []))
                    if not add_order_module(settings):
                        return self.send(404, {"ok": False, "msg": "找不到订单工作台项目"})
                    if len(settings["本机模块"]) != before:
                        save_json(SETTINGS_FILE, settings)
                return self.send(200, {"ok": True})
            if path == "/api/module-order":
                return self.send(200, save_module_order(body))
            if path == "/api/module-action":
                return self.send(200, module_action(body))
            if path == "/api/start":
                if any(PROGRAMS.get(pid_, {}).get(k) for k in ("confirm", "danger")) and body.get("confirmed") is not True:
                    return self.send(200, {"ok": False, "msg": "请先确认此操作可能写入或变更的内容。"})
                return self.send(200, start_program(pid_))
            if path == "/api/stop":
                return self.send(200, stop_program(pid_))
            if path == "/api/restart":
                p = PROGRAMS.get(pid_)
                if p and (p.get("confirm") or p.get("danger")) and body.get("confirmed") is not True:
                    return self.send(200, {"ok": False, "msg": "请先在程序卡片上确认这次写入。"})
                if p and p["kind"] == "后台服务":
                    return self.send(200, service_action(p, "restart"))
                stopped = stop_program(pid_)
                if not stopped["ok"]:
                    return self.send(200, stopped)
                time.sleep(0.5)
                return self.send(200, start_program(pid_))
            if path == "/api/openlink":
                return self.send(200, open_link(pid_, str(body.get("which", ""))))
            if path == "/api/clearlog":
                return self.send(200, clear_log(pid_))
            if path == "/api/openfolder":
                return self.send(200, open_folder(pid_))
            if path == "/api/flowinit":
                return self.send(200, flow_init(body.get("path", "")))
            if path == "/api/flowopen":   # 打开项目文件夹或它的 项目进度.md（只限扫描到的项目）
                pp = body.get("path", "")
                if pp not in {pr["path"] for pr in SCAN_INFO["projects"]}:
                    return self.send(200, {"ok": False, "msg": "找不到这个项目，请刷新网页。"})
                target = Path(pp) / flow.NOTES_NAME if body.get("which") == "notes" else Path(pp)
                if not target.exists():
                    return self.send(200, {"ok": False, "msg": f"找不到：{target}"})
                return self.send(200, checked_open([str(target)]))
            if path in ("/api/rename", "/api/hide", "/api/add", "/api/remove", "/api/roots",
                        "/api/setcat", "/api/catrename", "/api/catdelete", "/api/catmove"):
                return self.send(200, self.change_settings(path, body))
        except (SettingsError, flow.ReadError, replies.NotSent) as exc:
            return self.send(200, {"ok": False, "msg": str(exc)})
        except Exception:
            logging.exception("操作失败 %s", path)
            return self.send(200, {"ok": False, "msg": "操作未完成，请刷新重试。仍有问题请看工作台自身日志。"})
        return self.send(404, {"ok": False})

    def change_settings(self, path, body):
        with LOCK:
            s = get_settings()
            pid_ = body.get("id", "")
            if s.get("设置错误"):
                return {"ok": False, "msg": s["设置错误"]}
            if path in ("/api/rename", "/api/setcat", "/api/hide", "/api/remove") and pid_ not in PROGRAMS:
                return {"ok": False, "msg": "找不到这个程序，请刷新页面。"}
            if path in ("/api/catrename", "/api/catdelete"):
                category = (body.get("old" if path == "/api/catrename" else "name") or "").strip()
                owner = module_category_owner(category)
                if owner:
                    return {"ok": False, "msg": f"这个分类是「{owner}」这一组专用的，不能改名或删除。"}
            if path == "/api/rename":
                if not isinstance(body.get("name"), str):
                    return {"ok": False, "msg": "请填写名字，留空可恢复原名。"}
                name = body["name"].strip()
                if name:
                    s["改名"][pid_] = name
                else:
                    s["改名"].pop(pid_, None)
            elif path == "/api/hide":
                if type(body.get("hide")) is not bool:
                    return {"ok": False, "msg": "请重新选择隐藏或显示。"}
                hid = set(s["隐藏"])
                (hid.add if body.get("hide") else hid.discard)(pid_)
                s["隐藏"] = sorted(hid)
            elif path == "/api/add":
                folder = os.path.expanduser((body.get("folder") or "").strip())
                cmd = (body.get("command") or "").strip()
                html_file = (body.get("file") or "").strip()
                is_dir = body.get("kind") == "文件夹"
                if not folder:
                    return {"ok": False, "msg": "请填写「在哪个文件夹」。"}
                if not Path(folder).is_dir():
                    return {"ok": False, "msg": "文件夹不存在，请检查路径。"}
                root = Path(folder).resolve()
                if excluded(root):
                    return {"ok": False, "msg": "这个位置的名字里有“备份、改前、试跑、旧版、已下线”这类字，工作台不从这类文件夹里找东西，所以加不上。请换一个位置。"}
                if html_file and not is_dir:
                    target = (root / html_file).resolve()
                    if not target.is_relative_to(root) or not target.is_file():
                        return {"ok": False, "msg": f"这个文件夹里没有「{html_file}」，所以加不上。请看看是不是选错了文件夹，或者文件名写错了。"}
                    html_file = str(target.relative_to(root))
                if not is_dir and not cmd and not html_file:
                    return {"ok": False, "msg": "请填写启动命令。"}
                port = str(body.get("port") or "").strip()
                item = {"name": (body.get("name") or "").strip() or Path(folder).name,
                        "folder": folder, "command": "" if is_dir else cmd,
                        "file": None if is_dir else (html_file or None),
                        "port": int(port) if port.isdigit() else None}
                if is_dir:
                    item["kind"] = "文件夹"
                kind = "文件夹" if is_dir else ("网页文件" if item["file"] else "手动添加")
                new_id = new_prog("", folder, item["command"], kind, "", file=item["file"])["id"]
                def same_entry(other):
                    if not other.get("folder") or Path(other["folder"]).expanduser().resolve() != Path(folder).resolve():
                        return False
                    if item["command"]:
                        return cmd_key(other.get("command")) == cmd_key(item["command"])
                    return ((other.get("kind") == "文件夹") == is_dir and
                            not other.get("command") and other.get("file") == item["file"])
                if new_id in PROGRAMS or any(same_entry(p) for p in [*s["手动添加"], *PROGRAMS.values()]):
                    return {"ok": False, "msg": "这个文件夹里的同一项已经加过了。"}
                s["手动添加"].append(item)
                cat = (body.get("cat") or "").strip()
                if cat:
                    s["归类"][new_id] = cat
                    if cat not in s["分类顺序"]:
                        s["分类顺序"].append(cat)
            elif path == "/api/setcat":
                prog = PROGRAMS[pid_]
                if prog.get("moduleId"):
                    name = prog.get("module") or next((m["name"] for m in MODULES if m["id"] == prog["moduleId"]), prog["moduleId"])
                    return {"ok": False, "msg": f"它属于「{name}」这一组，只能跟这一组放在一起，不能单独换分类。"}
                if not isinstance(body.get("cat"), str):
                    return {"ok": False, "msg": "请重新选择分类。"}
                cat = body["cat"].strip()
                s["归类"][pid_] = cat
                if cat and cat not in s["分类顺序"]:
                    s["分类顺序"].append(cat)
            elif path == "/api/catrename":
                old, new = (body.get("old") or "").strip(), (body.get("new") or "").strip()
                order = category_order(s)
                if old not in order:
                    return {"ok": False, "msg": "找不到原分类，请刷新页面。"}
                if not new:
                    return {"ok": False, "msg": "新名字不能是空的。"}
                if new != old and new in order:
                    return {"ok": False, "msg": f"已经有一个叫「{new}」的分类了。"}
                s["分类顺序"] = [new if c == old else c for c in order]
                s["归类"] = {k: (new if v == old else v) for k, v in s["归类"].items()}
                for p in PROGRAMS.values():
                    if p.get("category") == old:
                        s["归类"][p["id"]] = new
                s["项目归类"] = {k: (new if v == old else v) for k, v in s["项目归类"].items()}
                if new != old and old in s["分类图标"]:
                    s["分类图标"][new] = s["分类图标"].pop(old)
            elif path == "/api/catdelete":
                name = (body.get("name") or "").strip()
                order = category_order(s)
                if name not in order:
                    return {"ok": False, "msg": "找不到要删除的分类，请刷新页面。"}
                s["分类顺序"] = [c for c in order if c != name]
                s["归类"] = {k: ("" if v == name else v) for k, v in s["归类"].items()}
                for p in PROGRAMS.values():
                    if p.get("category") == name:
                        s["归类"][p["id"]] = ""   # 放回「其他程序」
                s["项目归类"] = {k: v for k, v in s["项目归类"].items() if v != name}
                s["分类图标"].pop(name, None)
            elif path == "/api/catmove":
                name, step = body.get("name"), body.get("step")
                if step in ("1", "-1"):
                    step = int(step)
                order = category_order(s)
                if name not in order or type(step) is not int or step not in (-1, 1):
                    return {"ok": False, "msg": "请重新选择分类和移动方向。"}
                i = order.index(name)
                j = i + step
                if not 0 <= j < len(order):
                    return {"ok": False, "msg": "这个分类已经到头了，不能再往这个方向移动。"}
                order[i], order[j] = order[j], order[i]
                s["分类顺序"] = order
            elif path == "/api/remove":
                p = PROGRAMS.get(pid_)
                if p["source"] != "手动添加":
                    return {"ok": False, "msg": "只有手动添加的程序才能从列表删除。"}
                remaining = [m for m in s["手动添加"]
                                 if new_prog("", os.path.expanduser(m["folder"]), m.get("command", ""),
                                             m.get("kind") or "", "", file=m.get("file"))["id"] != pid_]
                if len(remaining) == len(s["手动添加"]):
                    return {"ok": False, "msg": "找不到这条手动登记，请刷新页面。"}
                s["手动添加"] = remaining
            elif path == "/api/roots":
                roots = body.get("roots")
                if not isinstance(roots, list) or not all(isinstance(r, str) for r in roots):
                    return {"ok": False, "msg": "没保存。请重新填写要找的文件夹，每行一个。"}
                roots = [r.strip() for r in roots if r.strip()]
                for root in roots:
                    if not Path(root).expanduser().is_dir():
                        return {"ok": False, "msg": f"没保存：找不到这个文件夹「{root}」，请检查有没有写错。"}
                s["扫描文件夹"] = roots
            save_json(SETTINGS_FILE, s)
            scan()
        return {"ok": True}


def main():
    LOG_DIR.mkdir(exist_ok=True)
    if not os.environ.get("WORKBENCH_TIMESTAMP_OUTPUT"):
        writer = runtime.log_pipe(LOG_DIR / "工作台自身.log")
        with writer.stdin as stream:
            os.dup2(stream.fileno(), 1)
            os.dup2(stream.fileno(), 2)

    class QuietServer(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            import sys
            if isinstance(sys.exc_info()[1], (ConnectionError, BrokenPipeError)):
                return  # 浏览器提前断开连接，属于正常情况，不记录
            super().handle_error(request, client_address)

    server = QuietServer(("127.0.0.1", PORT), Handler)
    try:
        read_settings(SETTINGS_FILE, migrate=True)
    except SettingsError as exc:
        logging.error("%s", exc)
    settings = get_settings()
    registrations = settings.get("本机模块", [])
    local = next((m for m in registrations if m["root"] == str(hx_panel.ROOT)), None)
    if local:
        config = load_json(hx_panel.ROOT / MODULE_FILE, {})
        if any(i.get("type") == "hx-panel" for i in config.get("items", [])):
            STARTUP_PANELS.extend(read_modules({"本机模块": [local]}, {}, [(hx_panel.ROOT, config, False)]))
            for entry in registrations:
                if entry == local:
                    continue
                root = Path(entry["root"])
                if root == ORDER_PROJECT and settings.get("订单模块"):
                    order_cfg = load_json(root / MODULE_FILE, {})
                    keys = order_cfg.get("tiles", [])
                    # 订单页面和两项后台都在本机，可在外盘项目载入前照常查看。
                    portal = {**order_cfg, "status": None, "programs": {},
                              "items": [i for i in order_cfg.get("items", []) if i["key"] in keys]}
                    STARTUP_PANELS.extend(read_modules({"本机模块": [entry]}, {}, [(root, portal, False)]))
                else:
                    STARTUP_PANELS.append(dict(id=make_id(str(root), "module"), root=str(root),
                                               name=entry["name"], icon=entry.get("icon", "🧩"),
                                               items=[], tiles=[], programIds=[], warnings=[], pending=True))
    serving = None
    if STARTUP_PANELS:
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
    try:
        scan()
    except Exception:
        if not serving:
            raise
        global STARTUP_ERROR
        STARTUP_ERROR = "其他项目未能加载，请检查项目目录后重启工作台。"
        logging.exception("启动时读取项目失败")
        serving.join()
        return
    for project in SCAN_INFO["projects"]:
        try:
            flow.migrate_project(Path(project["path"]) / flow.FILE_NAME)
        except (flow.ReadError, OSError):
            logging.exception("暂缓补任务编号 %s", project["path"])
    overview.start(refresh_local_snapshot, lambda: get_settings().get("另一台"))
    label = display_name(computer_name(), get_settings().get("本机名字"))
    print(f"{label} 工作台已启动：http://127.0.0.1:{PORT}/", flush=True)
    def service_chats():
        previous_error = None
        while True:
            time.sleep(4)
            try:
                replies.maintain({p["path"] for p in SCAN_INFO["projects"]})
                if previous_error:
                    print("工作台对话维护已恢复。", flush=True)
                previous_error = None
            except Exception as error:
                message = (type(error).__name__,str(error)[:180])
                if previous_error != message:
                    print("工作台对话维护暂缓：", *message, flush=True)
                    previous_error = message
                time.sleep(16)
    if get_settings().get("助手") == "Codex":
        threading.Thread(target=service_chats, daemon=True).start()
    STARTUP_PANELS.clear()
    if serving:
        serving.join()
    else:
        server.serve_forever()


if __name__ == "__main__":
    if sys.argv[1:] == ["--现在"]:
        print(json.dumps(readonly_now(), ensure_ascii=False))
    else:
        main()
