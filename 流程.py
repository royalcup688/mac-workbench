#!/usr/bin/env python3
"""项目流程进度：Claude 或 Codex 每走一步就用它记一下，工作台照着它画流程图。

这台电脑由谁当总管，看 设置.json 里的「助手」：没写就是 Claude；mac16 这种只有 Codex 的电脑写 "Codex"。

进度记在项目根目录的「流程进度.json」。在项目文件夹（或它的任意子文件夹）里运行：

  python3 流程.py 初始化                      给项目加上流程（同时建好 项目进度.md）
  python3 流程.py 新任务 "任务名" "需求一句话"   开始新任务，未完成任务保留在待续列表；会打出前两步要做的四件事
  python3 流程.py 到 <步骤号> "现在在做什么"     进入某一步，中间未登记的步骤保留为未单独记录
  python3 流程.py 记 "结果或进展"              给当前这一步补一条记录
  python3 流程.py 等你 "要你定什么" "推荐：回复原话｜为什么推荐｜选了会怎样" "选项：回复原话｜选了会怎样"
  至少给一条建议，最多一条推荐。回复原话写成要做的事（如“先改完这 2 条再写”，不写“先不写”）。输密码、扫码等也要给选项，例如：
  python3 流程.py 等你 "请在电脑上完成登录" "选项：已登录｜我接着往下做"
  python3 流程.py 观察 "事项" "复核条件" ["年-月-日 时:分"]  登记观察，时间用北京时间
  python3 流程.py 可复核 "事项" "条件满足的依据"  记录条件已满足，留待检查
  python3 流程.py 办结 "事项" "决定或核查结果"    只办结这一项
  python3 流程.py 接续 "任务名"                 切回未完成的任务
  python3 流程.py --任务 "任务名" 办结 "事项" "结果"  指定任务记进度，不会记到另一个任务上
  python3 流程.py 补记 <步骤号> "已做的依据"     补记已完成的前序步骤
  python3 流程.py 跳过 <步骤号> "原因"          明确标记跳过的步骤
  python3 流程.py 卡住 "原因"                  做不下去了（Tom 让先放着的事不用卡住：用 观察 写清等什么、什么时候再看）
  提醒、事项和建议回复是写给 Tom 看的：称呼他用「你」，不写「用户」
  python3 流程.py 完成 "做成了什么" "你会看到什么变化" "要你做什么或无" ["没做完的"]             整个任务做完
  python3 流程.py 免审 "只改页面，不碰钱和数据"
  python3 流程.py 体检 登记 "名字" "命令" [限时秒数]  给当前项目登记上线体检，默认 300 秒
  python3 流程.py 体检 取消 "名字"              移除这项体检
  python3 流程.py 体检 看                       列出当前项目的体检
  python3 流程.py 体检 跑                       逐条运行当前项目的体检
  python3 流程.py 免体检 "理由"                 本任务凭理由放行，退回步骤后重新体检
  python3 流程.py 记错 <纠正|审查|返工|其他> "是什么" ["这一类以后怎么拦"]
  python3 流程.py 复盘 [天数]                   汇总各项目最近的记录，默认 7 天
  python3 流程.py 用量 Claude 5小时=8 每周=5 Fable每周=1 5小时重置=今天18点 每周重置=周一
  python3 流程.py 看                          看当前进度
  python3 流程.py 活动 开始|停止               给 Claude Code 的自动提醒用，不用手动调

只用 Python 自带的功能。
"""
import sys
if __name__ == "__main__" and sys.argv[1:2] == ["复盘"]:
    sys.dont_write_bytecode = True  # 首次从命令行复盘也不生成本地模块缓存

import uuid
import 工作台对话 as chat
import fcntl
import glob
import json
import os
import re
import signal
import subprocess
import tempfile
from collections import Counter, defaultdict, deque
from 工作台文件 import backup, reply_items, write_json
import time
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))

BASE = Path(os.environ.get("WORKBENCH_DATA_DIR", Path(__file__).resolve().parent))
FILE_NAME = "流程进度.json"
NOTES_NAME = "项目进度.md"
LOCK_NAME = ".流程进度.lock"
CHECKS_NAME = "体检登记.json"
NO_CHECKS = '这个项目还没登记体检：流程.py 体检 登记 "名字" "命令"'
FIX_CHECKS = '修好再来；确实和这次改动无关，用 免体检 "理由"'
ISSUE_SOURCES = ("纠正", "审查", "返工", "其他")
# 从上往下取第一个匹配；没有关键词的都归到“其他”。
WAIT_CATEGORIES = {
    "审查轮次": ("审查", "审第", "再审"),
    "说开始": ("看方案", "说开始", "说“开始”", "说一声", "看完"),
    "本人确认": ("登录", "扫码", "二维码", "验证码", "密码", "滑块"),
    "转交": ("发给", "贴进", "转给", "转交"),
    "动手操作": ("重启", "双击", "点一下", "点运行"),
    "其他": (),
}

# 每种电脑一套步骤。每个任务开始时记下用的是哪一套（任务里的「助手」），以后照那套画，不会串。
STEP_SETS = {
    "Claude": [
        {"号": 1, "名": "说出需求", "谁": "你", "提示": "说一句，再核对复述"},
        {"号": 2, "名": "摸清情况", "谁": "Claude", "提示": "补全、问清、查清、定验收"},
        {"号": 3, "名": "出方案", "谁": "Claude", "提示": "大方案加 Codex 一份"},
        {"号": 4, "名": "拍板", "谁": "你", "提示": "要你点头的才等"},
        {"号": 5, "名": "备份、写任务单", "谁": "Claude", "提示": "先存一份再分活"},
        {"号": 6, "名": "写成块的程序", "谁": "Codex", "提示": "只在大活时"},
        {"号": 7, "名": "自己做、自己验", "谁": "Claude", "提示": "跑体检、逐条核对"},
        {"号": 8, "名": "把关审查", "谁": "Codex", "提示": "只看不改，至多 3 轮"},
        {"号": 9, "名": "正式写入或上线", "谁": "Claude", "提示": "飞书、金蝶、新版本"},
        {"号": 10, "名": "核实并汇报", "谁": "Claude", "提示": "更新项目进度"},
    ],
    "Codex": [
        {"号": 1, "名": "说出需求", "谁": "你", "提示": "说一句，再核对复述"},
        {"号": 2, "名": "摸清情况", "谁": "Codex", "提示": "补全、问清、查清、定验收"},
        {"号": 3, "名": "出方案", "谁": "Codex", "提示": "大白话，写清要动什么"},
        {"号": 4, "名": "拍板", "谁": "你", "提示": "要你点头的才等"},
        {"号": 5, "名": "备份", "谁": "Codex", "提示": "先存一份再动手"},
        {"号": 6, "名": "动手做、自己验", "谁": "Codex", "提示": "逐条核对"},
        {"号": 7, "名": "正式写入或上线", "谁": "Codex", "提示": "改正式数据、发新版本"},
        {"号": 8, "名": "核实并汇报", "谁": "Codex", "提示": "更新项目进度"},
    ],
}

# 前两步把需求弄准：新任务时打给总管看。两台电脑的规矩文件只留一句指到这里，细则只写这一处。
FIRST_TWO = """前两步把需求弄准。先给用户一段大白话（越短越好），再用 记 把它写进第 2 步：
1. 复述：你理解的核心目标、用户想解决的问题、打算分几步。
2. 借专家脑：这件事的行家会多做哪些用户没想到问的事、会用哪几个准确的概念和方法，补进来，把用户的话重写成行家照着就能干的需求单。
3. 反向采访：查得到的自己查；只有用户知道的（怎么判断、没说出口的标准、怎样算不合格）一次只问一个，问清再往下。
4. 高目标和铁证：不只小修小补，先想能不能省一半、好十倍；写下最可能翻车的 3 处和各自怎么客观检验。
不碰钱、正式数据、对外消息、密钥和权限、删除覆盖、规则文件和全局设置的活，复述完接着做；碰到其中一样的，等用户确认再动手；做着做着才碰到的，停在那一步问。"""
PROOF = "核实时对着第 2 步写下的 3 处翻车点逐条检验，汇报里列出每一处和亲眼看到的证据。"


def assistant():
    """这台电脑由谁当总管：设置.json 里的「助手」，没写或写错就是 Claude。"""
    try:
        a = json.loads((BASE / "设置.json").read_text("utf-8")).get("助手")
    except Exception:
        a = None
    return a if a in STEP_SETS else "Claude"


ASSISTANT = assistant()
STEPS = STEP_SETS[ASSISTANT]


def steps_of(task):
    """这个任务用的那套步骤（旧任务没记就是 Claude 那套）。"""
    return STEP_SETS.get((task or {}).get("助手"), STEP_SETS["Claude"])


def last_of(task):
    return steps_of(task)[-1]["号"]




# ---------------------------------------------------------------- 找项目
def scan_roots():
    """和本机工作台用同一套规则：设置里填了扫描文件夹就用它，没填就找各处的「Claude项目」。"""
    try:
        s = json.loads((BASE / "设置.json").read_text("utf-8"))
        custom = [os.path.expanduser(str(r).strip()) for r in s.get("扫描文件夹", []) if str(r).strip()]
    except Exception:
        custom = []
    cands = [Path(r) for r in custom] if custom else \
        [Path.home() / "Claude项目"] + [Path(p) for p in sorted(glob.glob("/Volumes/*/Claude项目"))]
    return [p.resolve() for p in cands if p.is_dir()]


def find_file(start):
    """从 start 往上找已有的流程进度.json（到「Claude项目」这一层为止，不含它本身），找不到返回 None。"""
    d = Path(start).resolve()
    roots = set(scan_roots())
    while True:
        if d in roots or d.parent == d:
            return None
        if (d / FILE_NAME).is_file():
            return d / FILE_NAME
        d = d.parent


def project_dir(start):
    """项目根目录：「Claude项目」下面的第一层文件夹；不在里面就用 start 本身。"""
    d = Path(start).resolve()
    for r in scan_roots():
        if d != r and str(d).startswith(str(r) + os.sep):
            return r / d.relative_to(r).parts[0]
    return d


# ---------------------------------------------------------------- 项目体检
def read_checks():
    path = BASE / CHECKS_NAME
    try:
        registry = json.loads(path.read_text("utf-8"))
        if not isinstance(registry, dict):
            raise ValueError
        for project, checks in registry.items():
            if not Path(project).is_absolute() or not isinstance(checks, list):
                raise ValueError
            for check in checks:
                if (not isinstance(check, dict)
                        or not all(isinstance(check.get(k), str) and check[k].strip() for k in ("名", "命令"))
                        or type(check.get("限时")) is not int or check["限时"] <= 0):
                    raise ValueError
        return registry
    except FileNotFoundError:
        if not path.is_symlink():
            return {}
    except (ValueError, OSError, RecursionError):
        pass
    raise ReadError(f"体检登记文件读不出来，请检查 {path}。")


def run_checks(project, checks):
    if not checks:
        print(NO_CHECKS)
    passed = True
    for check in checks:
        # 输出可能很长。落在临时文件，失败时只取末尾；超时连同 shell 的子进程一起停。
        problem = ""
        with tempfile.TemporaryFile() as output:
            try:
                with subprocess.Popen(check["命令"], cwd=project, shell=True, start_new_session=True,
                                      stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT) as proc:
                    try:
                        if proc.wait(timeout=check["限时"]) != 0:
                            problem = f"退出码 {proc.returncode}"
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        problem = f'超时（限时 {check["限时"]} 秒）'
            except (OSError, ValueError) as exc:
                problem = str(exc)
            if problem:
                passed = False
                print(f'{check["名"]}：没过，{problem}')
                output.seek(0)
                for line in deque(output, maxlen=15):
                    print(line.decode("utf-8", errors="replace").rstrip("\r\n"))
            else:
                print(f'{check["名"]}：通过')
    return passed


def check_command(project, args):
    usage = '用法：体检 登记 "名字" "命令" [限时秒数]、体检 取消 "名字"、体检 看、体检 跑'
    key = str(project)
    if args in (["看"], ["跑"]):
        checks = read_checks().get(key, [])
        if args == ["跑"]:
            return 0 if run_checks(project, checks) else 1
        if not checks:
            print(NO_CHECKS)
        for check in checks:
            print(f'{check["名"]}（限时 {check["限时"]} 秒）：{check["命令"]}')
        return 0
    if len(args) in (3, 4) and args[0] == "登记" and all(arg.strip() for arg in args[1:3]):
        try:
            limit = int(args[3]) if len(args) == 4 else 300
            if limit < 1:
                raise ValueError
        except ValueError:
            print("限时要写正整数秒数。")
            return 1
        name = args[1].strip()
        entry = {"名": name, "命令": args[2], "限时": limit}
    elif len(args) == 2 and args[0] == "取消" and args[1].strip():
        name, entry = args[1].strip(), None
    else:
        print(usage)
        return 1
    path = BASE / CHECKS_NAME
    with locked(path, ".体检登记.lock"):
        registry = read_checks()
        checks = registry.setdefault(key, [])
        index = next((i for i, row in enumerate(checks) if row["名"] == name), len(checks))
        if entry:
            checks[index:index + 1] = [entry]
        elif index < len(checks):
            checks.pop(index)
        else:
            print(f"没有登记这项体检：{name}")
            return 1
        write_json(path, registry)
    print(f"已{args[0]}体检：{name}")
    return 0


def valid_result_card(args):
    return len(args) in (3, 4) and all(arg.strip() for arg in args)


def waived(task, cmd, args):
    """免体检只管往前走；退回（哪怕退到上线步骤本身）时旧理由不算数，要重新体检。"""
    back = cmd == "到" and bool(args) and args[0].isdecimal() and int(args[0]) < task["当前步骤"]
    return bool(task.get("免体检理由")) and not back


def crosses_release(task, cmd, args):
    if not task or task["状态"] == "完成" or cmd not in ("到", "跳过", "完成"):
        return False
    cur = task["当前步骤"]
    if cmd == "完成":
        if not valid_result_card(args):
            return False
        target = last_of(task)
    elif args and args[0].isdecimal() and 1 <= int(args[0]) <= last_of(task):
        target = int(args[0])
        if cmd == "跳过":
            if target != cur or len(args) < 2 or not args[1].strip():
                return False
            target += 1
    else:
        return False
    release = next((s["号"] for s in steps_of(task) if s["名"] == "正式写入或上线"), None)
    # 往前跨过上线步、退回到上线步或它之后、或上次体检已作废（退回过），都要重新体检
    return release is not None and target >= release and (cur < release or target < cur or not task.get("体检有效"))


# ---------------------------------------------------------------- 读写
def blank(project):
    return {"项目": project.name, "当前任务": None, "Claude": {}, "以往任务": []}


class ReadError(Exception):
    """进度文件在，但读不出来。这时绝不能写，免得把原来的记录覆盖掉。"""


def load(path):
    path = Path(path)
    if not path.exists():
        return blank(path.parent)
    try:
        data = json.loads(path.read_text("utf-8"))
    except Exception as e:
        raise ReadError(f"进度文件读不出来，请从最近的副本恢复。为了不覆盖原来的记录，这次没有写入：{path}")
    if not isinstance(data, dict):
        raise ReadError(f"进度文件内容不对，为了不覆盖原来的记录，这次没有写入：{path}")
    return data


save = write_json


def upgrade(path, data):
    active = [task for task in [data.get("当前任务"), *data.get("待续任务", [])]
              if task and task.get("状态") != "完成" and not task.get("任务编号")]
    if active:
        backup(path)
        for task in active:
            task["任务编号"] = str(uuid.uuid4())
    return bool(active)


def migrate_project(path):
    def needs_id(data):
        return any(t and t.get("状态") != "完成" and not t.get("任务编号")
                   for t in [data.get("当前任务"), *data.get("待续任务", [])])
    if path.is_file() and needs_id(load(path)):
        with locked(path):
            data = load(path)
            if upgrade(path, data):
                save(path, data)


@contextmanager
def locked(path, lock_name=LOCK_NAME):
    """同一个项目同时只让一个人改进度（自动提醒和 Claude 记进度可能撞在一起）。"""
    fh = None
    try:
        fh = open(Path(path).with_name(lock_name), "a")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if fh:
            fh.close()
        raise ReadError("进度暂时锁不住，原记录已保留。请稍后重试原命令，可先用 流程.py 看 核对进度。")
    try:
        yield
    finally:
        if fh:
            fh.close()


def init(project):
    with locked(Path(project) / FILE_NAME):
        return _init(project)


def needs_notes(project):
    """这个项目还缺不缺说明文件。空的也算有：空文件里可能正有人在写，不替它填。"""
    return not (Path(project) / NOTES_NAME).is_file()


def create_only(path, text):
    """只在还没有这个文件时才建并写进内容；已经有了（哪怕是这一刻别人刚建的）就不动它。
    用“没有才建”的方式打开，各种磁盘都支持（D 盘那种不支持硬链接的也行）。"""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        # 没写完（比如磁盘满了）：这个文件是这一次刚建的，删掉半截，下次重试会重新建，不会把半截当成已经有了
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return True


def _init(project):
    """给项目加上流程：建进度文件和 项目进度.md（已有的一律不动）。返回进度文件路径。"""
    project = Path(project)
    f = project / FILE_NAME
    notes = project / NOTES_NAME
    for path, what in ((notes, "项目说明"), (f, "进度文件")):
        if os.path.lexists(path) and not path.is_file():
            # 包括“指到别处的链接、那个位置现在连不上”：绝不拿一份新的把它换掉
            raise OSError(f"{what}现在读不到（可能放它的磁盘没连上）：{path}")
    create_only(notes, (
        f"# 项目进度（新开对话时，先让 {ASSISTANT} 读这个文件）\n\n"
        f"## 这个项目是干什么的\n（待补充）\n\n"
        f"## 当前在做\n（还没有）\n\n## 已完成\n\n## 还没做\n\n## 重要文件在哪\n"))
    create_only(f, json.dumps(blank(project), ensure_ascii=False, indent=2))
    return f


# ---------------------------------------------------------------- 改进度
def now():
    return round(time.time())


def new_task(name, need=""):
    t = now()
    steps = {str(s["号"]): {"情况": "没到", "记录": []} for s in STEPS}
    steps["1"] = {"情况": "完成", "开始": t, "结束": t, "记录": [[t, need or name]]}
    steps["2"] = {"情况": "进行中", "开始": t, "记录": []}
    return {"任务编号": str(uuid.uuid4()), "名称": name, "开始": t, "状态": "进行中", "提醒": "", "当前步骤": 2, "助手": ASSISTANT, "步骤": steps}


def finish_step(task, no, t):
    st = task["步骤"][str(no)]
    if st["情况"] == "进行中":
        st["情况"] = "完成"
        st["结束"] = t
        st["累计用时"] = st.get("累计用时", 0) + max(0, t - st.get("开始", t))


def go(task, target, note=""):
    t = now()
    cur = task["当前步骤"]
    threshold = next(s["号"] for s in steps_of(task) if "自己验" in s["名"])
    highest = max([cur, task.get("到过步骤", 0)] + [int(k) for k,v in task["步骤"].items() if v.get("开始")])
    task["到过步骤"] = max(highest, target)
    rework = target < cur and highest >= threshold
    if rework:
        task["返工次数"] = task.get("返工次数", 0) + 1
        task["最近返工"] = t
    if target != cur:
        finish_step(task, cur, t)
    if target > cur:
        for n in range(cur + 1, target):
            st = task["步骤"][str(n)]
            if st["情况"] == "没到":
                st["情况"] = "未单独记录"
    elif target < cur:  # 往回走（比如审查退回）：后面的步骤重新算没到，记录留着
        task.pop("免体检理由", None)
        task.pop("体检有效", None)
        for n in range(target, last_of(task) + 1):
            st = task["步骤"][str(n)]
            if st.get("开始") and st.get("结束"):
                st.setdefault("累计用时", max(0, st["结束"] - st["开始"]))
            st["情况"] = "没到"
            st["本轮记录起点"] = len(st.get("记录", []))
            st.pop("依据", None)
            st.pop("结束", None)
            st.pop("明确跳过", None)
    if target != cur:
        st = task["步骤"][str(target)]
        st["情况"] = "进行中"
        st["开始"] = t
        st.pop("明确跳过", None)
        st.pop("结束", None)
        task["当前步骤"] = target
    task["状态"] = "进行中"
    task["提醒"] = ""
    task.pop("建议", None)
    if rework and task["返工次数"] >= 3:
        task["状态"] = "卡住"
        task["提醒"] = f"已经返工 {task['返工次数']} 次，停下换思路，并告诉你"
        task["步骤"][str(target)]["记录"].append([t, "卡住：" + task["提醒"]])
    if note:
        task["步骤"][str(target)]["记录"].append([t, note])
    return rework


def advice_lines(item):
    lines = []
    for a in item.get("建议") or []:
        parts = [a["回复"], a["理由"], a["之后"]] if a["推荐"] else [a["回复"], a["之后"]]
        lines.append("  " + ("推荐：" if a["推荐"] else "选项：") + "｜".join(parts))
    return lines


def describe(data):
    task = data.get("当前任务")
    if not task:
        return f"「{data.get('项目', '')}」现在没有进行中的任务。"
    cur = task["当前步骤"]
    steps = steps_of(task)
    lines = [f"任务：{task['名称']}（{task['状态']}）", f"当前：第 {cur} 步 {steps[cur - 1]['名']}"]
    for item in task.get("待办", []):
        if item.get("结果"):
            label = "已办结"
        elif item["类型"] == "决定":
            label = "等你决定"
        elif item.get("就绪依据") or (item.get("复核时间") and now() >= item["复核时间"]):
            label = "可复核"
        else:
            label = "待观察"
        due = datetime.fromtimestamp(item["复核时间"]).strftime("%Y-%m-%d %H:%M") if item.get("复核时间") else ""
        lines.append(" · ".join(filter(None, [label, item["事项"], item.get("条件"), due, item.get("就绪依据"), item.get("结果")])))
        if not item.get("结果"):
            lines.extend(advice_lines(item))
    for other in data.get("待续任务", []):
        pending = [i for i in other.get("待办", []) if not i.get("结果")]
        summary = "、".join(i["事项"] for i in pending) or other.get("提醒") or other["状态"]
        lines.append(f"待续：{other['名称']}（{summary}）")
        if other.get("提醒") and other.get("建议"):
            lines.append(f"提醒：{other['提醒']}")
            lines.extend(advice_lines(other))
        for item in pending:
            if item.get("建议"):
                lines.append("事项：" + item["事项"])
                lines.extend(advice_lines(item))
    if task.get("提醒"):
        lines.append(f"提醒：{task['提醒']}")
        lines.extend(advice_lines(task))
    for s in steps:
        st = task["步骤"][str(s["号"])]
        mark = {"完成": "✓", "进行中": "▶", "跳过": "—", "没到": " "}.get(st["情况"], " ")
        state = st["情况"]
        if state == "跳过" and not st.get("明确跳过"):
            state = "未单独记录"
        recs = "；".join(r[1] for r in st.get("记录", []))
        if state in ("跳过", "未单独记录"):
            recs = state + ("；" + recs if recs else "")
        lines.append(f"  {mark} {s['号']:>2} {s['名']}（{s['谁']}）{('：' + recs) if recs else ''}")
    return "\n".join(lines)


def hook_payload():
    """Claude Code 的自动提醒会把当前文件夹等信息从标准输入传进来。"""
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        return json.loads(sys.stdin.read() or "{}")
    except Exception:
        return {}


def keep_task(data, task):
    if task:
        key = "以往任务" if task["状态"] == "完成" else "待续任务"
        data.setdefault(key, []).insert(0, task)


# 要 Claude 或在沙盒外做的事，用户本人做不了，不能挂成等他回复的事项。
CLAUDE_WORK = re.compile(r"沙盒外|(?:让|由|请|等|交给|待)\s*Claude")


WAIT_USAGE = ('请写清要你定什么，后面至少给一个“推荐”或“选项”。推荐最多一个。\n'
              '例如：python3 流程.py 等你 "何时开始" "推荐：今天｜时间充足｜今天开工" "选项：明天｜明天开工"')


def parse_advice(args):
    if len(args) < 2 or not args[0].strip():
        raise ValueError("缺少问话或建议。")
    advice = []
    replies = set()
    for arg in args[1:]:
        match = re.fullmatch(r"\s*(推荐|选项)\s*[：:](.*)", arg, re.S)
        if not match:
            raise ValueError("每条建议要以“推荐：”或“选项：”开头。")
        rec = match[1] == "推荐"
        parts = [part.strip() for part in re.split(r"[｜|]", match[2])]
        if len(parts) != (3 if rec else 2) or not all(parts):
            raise ValueError("推荐要写回复、理由和之后的动作。选项要写回复和之后的动作。请用｜隔开。")
        if len(parts[0]) > 200 or parts[0] in replies:
            raise ValueError("每条回复原话最多 200 字，而且要互不重复。")
        if rec and any(a["推荐"] for a in advice):
            raise ValueError("只能标一个推荐。")
        replies.add(parts[0])
        advice.append({"回复": parts[0], "之后": parts[-1], "推荐": rec, "理由": parts[1] if rec else ""})
    return advice


def reply_slot(issue, iid):
    return "待办:" + iid if iid else "问话:" + issue


def item_command(task, cmd, args, t, advice=None):
    if not args or any(not arg.strip() for arg in args):
        print("请写清事项和所需的依据。")
        return 1, False
    name = args[0]
    items = task.get("待办", [])
    item = next((i for i in items if i["事项"] == name), None)
    if cmd in ("等你", "观察"):
        if cmd == "观察" and len(args) not in (2, 3):
            print("用法：观察 事项 条件 [北京时间]")
            return 1, False
        if CLAUDE_WORK.search(name if cmd == "等你" else " ".join(args)):
            print(f"没记：这件事 用户本人做不了，不能记成「{cmd}」，工作台会一直摆着让他回复。"
                  "Claude 派来的活：把要 Claude 在沙盒外跑的命令写进结果交回，自己这部分做完用 完成；"
                  "在 Codex 里直接跟 用户对话时：申请权限自己跑。等你 只留给 用户本人能做的事（拍板、输密码、验证码）。")
            if cmd == "等你":
                print(WAIT_USAGE)
            return 1, False
        entry = {"事项": name, "类型": "决定" if cmd == "等你" else "观察"}
        if cmd == "等你":
            entry["建议"] = advice
        if cmd == "观察":
            entry["条件"] = args[1]
            if len(args) == 3:
                try:
                    stamp = datetime.strptime(args[2], "%Y-%m-%d %H:%M").replace(tzinfo=BEIJING)
                except ValueError:
                    print("复核时间请写北京时间，例如 2026-11-28 18:07。")
                    return 1, False
                entry["复核时间"] = int(stamp.timestamp())
        if item and item.get("结果"):
            print("没记：这个任务里已经有一件同名的事办结了。办结和回复都是按名字认的，再登记同名的会混在一起。"
                  "要再问一次，请换个说法（比如加上“第二次”或日期）。")
            return 1, False
        if item:
            keys = ("类型",) if cmd == "等你" else ("类型", "条件", "复核时间")
            if any(item.get(k) != entry.get(k) for k in keys):
                print("已有同名事项，请核对原记录。")
                return 1, False
            if cmd != "等你" or item.get("建议") == advice:
                return 0, False
            item["建议"] = advice
        else:
            entry["登记编号"] = str(uuid.uuid4())
            task.setdefault("待办", []).append(entry)
            if task["状态"] != "卡住" and not task.get("提醒"):
                task["状态"] = "待办中"
    else:
        if not item or len(args) != 2:
            print("请用已登记的事项全名，并写明决定或核查依据。")
            return 1, False
        if item.get("结果"):
            if cmd == "办结" and item["结果"] == args[1]:
                return 0, False
            print("这件事已有办结结果。")
            return 1, False
        if item["类型"] == "观察" and item.get("复核时间", 0) > t:
            print("还没到登记的最早复核时间。")
            return 1, False
        if cmd == "可复核":
            if item["类型"] != "观察":
                print("只有观察事项可以记录复核条件。")
                return 1, False
            if item.get("就绪依据") == args[1]:
                return 0, False
            item["就绪依据"] = args[1]
        else:
            item.update({"结果": args[1], "办结时间": t})
            if task["状态"] == "待办中" and all(i.get("结果") for i in items):
                task["状态"] = "进行中"
    task["步骤"][str(task["当前步骤"])]["记录"].append([t, f"{cmd}：" + " · ".join(args)])
    return 0, True


def evidence(task, n):
    """这一轮里有没有用 记 写下结论或依据。到 带的那句“现在在做什么”和自动记的不算。"""
    return bool(task["步骤"][str(n)].get("依据"))


def review_ok(task, target):
    review = next((s["号"] for s in steps_of(task) if s["名"] == "把关审查"), None)
    if review and task["当前步骤"] <= review < target and not task.get("免审理由") and not evidence(task, review):
        print(f'上线前需要审查结论。请用 到 {review}，再用 记 "审查结论"；也可以用 免审 "具体理由"。')
        return False
    return True


def add_issue(data, t, task, source, issue, prevention=""):
    data.setdefault("账本", []).append({"时间": t, "任务": task["名称"] if task else "",
                                      "来源": source, "是什么": issue, "怎么拦": prevention})


def same_claude_question(task, question):
    return (task and task.get("助手", "Claude") == "Claude" and task["状态"] == "等你"
            and task.get("提醒", "").strip() == question.strip())


def apply(data, cmd, args, check_note=None, task=None):
    """按命令改进度。返回 (退出码, 要不要保存)。"""
    if task is None:
        task = data.get("当前任务")
    t = now()
    text = args[0] if args else ""
    advice = None
    if cmd == "等你":
        try:
            advice = parse_advice(args)
        except ValueError as exc:
            print(exc, WAIT_USAGE, sep="\n")
            return 1, False
    if cmd == "看":
        return 0, False
    if cmd == "新任务":
        if not text:
            print("要写任务名，比如：新任务 \"记 11 月的账\"")
            return 1, False
        if any(other and other["名称"] == text and other["状态"] != "完成"
               for other in [task, *data.get("待续任务", [])]):
            print("有同名未完成任务，请用 接续 任务名。")
            return 1, False
        keep_task(data, task)
        data["当前任务"] = new_task(text, args[1] if len(args) > 1 else "")
        return 0, True
    if cmd == "接续":
        if task and task["名称"] == text and task["状态"] != "完成":
            return 0, False
        pending = data.get("待续任务", [])
        other = next((entry for entry in pending if entry["名称"] == text), None)
        if other is None:
            print("没有找到这个待续任务。")
            return 1, False
        pending.remove(other)
        keep_task(data, task)
        data["当前任务"] = other
        return 0, True
    if cmd == "记错":
        if len(args) not in (2, 3) or text not in ISSUE_SOURCES or not args[1].strip():
            print('用法：记错 <纠正|审查|返工|其他> "是什么" ["这一类以后怎么拦"]')
            return 1, False
        active = task if task and task["状态"] != "完成" else None
        add_issue(data, t, active, text, args[1], args[2] if len(args) == 3 else "")
        if active:
            active["步骤"][str(active["当前步骤"])]["记录"].append([t, f"记错（{text}）：{args[1]}"])
        return 0, True
    if not task:
        print("现在没有进行中的任务，先用：新任务 \"任务名\"")
        return 1, False
    if cmd in ("记", "免审", "免体检") and (task["状态"] == "完成" or not text.strip()):
        detail = "核实方法和看到的结果" if cmd == "记" else "理由"
        print(f'请对进行中的任务用 {cmd} "{detail}"。')
        return 1, False
    if cmd in ("免审", "免体检"):
        if cmd == "免审" and not any(s["名"] == "把关审查" for s in steps_of(task)):
            print('这套流程没有审查步。请用 到 7 "准备上线"。')
            return 1, False
        task[cmd + "理由"] = text.strip()
        task["步骤"][str(task["当前步骤"])]["记录"].append([t, f"登记{cmd}：{text.strip()}"])
        return 0, True
    if cmd == "记":
        st = task["步骤"][str(task["当前步骤"])]
        st["记录"].append([t, text])
        st["依据"] = st.get("依据", 0) + 1
        return 0, True
    if cmd not in ("到", "等你", "观察", "办结", "可复核", "补记", "跳过", "卡住", "完成"):
        print(f"不认识的命令：{cmd}\n")
        print(__doc__)
        return 1, False
    if task["状态"] == "完成":
        print("这个任务已经做完了。要接着做别的，先用：新任务 \"任务名\"")
        return 1, False
    if cmd in ("等你", "观察", "办结", "可复核"):
        if cmd == "等你" and task.get("助手", "Claude") == "Claude":
            if same_claude_question(task, text):
                if task.get("建议") == advice:
                    return 0, False
                task["建议"] = advice
                return 0, True
            task.update(状态="等你", 提醒=text, 建议=advice)
            task["步骤"][str(task["当前步骤"])]["记录"].append([t, "等你：" + text])
            return 0, True
        return item_command(task, cmd, args, t, advice)
    crossing = crosses_release(task, cmd, args)
    if crossing:
        if any(i["类型"] == "决定" and not i.get("结果") for i in task.get("待办", [])):
            print("还有等你决定的事没办结。等到答复、用 办结「事项」「结果」记下以后再上线。")
            return 1, False
        leaving = task["步骤"][str(task["当前步骤"])]
        if waived(task, cmd, args):
            check_note = "免体检：" + task["免体检理由"]
        elif check_note is None:
            print("缺少这次上线的体检结果，请重试原命令。")
            return 1, False
    if cmd in ("到", "补记", "跳过"):
        last = last_of(task)
        if not text.isdecimal() or not 1 <= int(text) <= last:
            print(f"步骤号要写 1 到 {last} 的数字")
            return 1, False
        target = int(text)
        note = args[1] if len(args) > 1 else ""
        if cmd == "到":
            if not review_ok(task, target):
                return 1, False
            cur = task["当前步骤"]
            if go(task, target, note):
                issue = f"从第 {cur} 步退回第 {target} 步"
                add_issue(data, t, task, "返工", issue + ("：" + note if note else ""))
        else:
            cur = task["当前步骤"]
            if not note.strip() or (cmd == "补记" and target >= cur):
                print("补记用于已走过的步骤。补记和跳过都要写明依据。")
                return 1, False
            st = task["步骤"][str(target)]
            if cmd == "跳过" and (st["情况"] == "完成" or target == last):
                print("已完成的步骤和最后的验收步骤不能标成跳过。")
                return 1, False
            if cmd == "跳过" and target == cur:
                if not review_ok(task, cur + 1):
                    return 1, False
                go(task, cur + 1)
            st["情况"] = "完成" if cmd == "补记" else "跳过"
            if cmd == "补记":
                st.pop("明确跳过", None)
            else:
                st["明确跳过"] = True
            st["记录"].append([t, cmd + "：" + note])
    elif cmd == "卡住":
        task.pop("建议", None)
        task["状态"] = "卡住"
        task["提醒"] = text
        task["步骤"][str(task["当前步骤"])]["记录"].append([t, "卡住：" + text])
    elif cmd == "完成":
        last = last_of(task)
        if not valid_result_card(args):
            print('请用 完成 "做成了什么" "你会看到什么变化" "无"；还可加第四段 "没做完的"。')
            return 1, False
        if any(not i.get("结果") for i in task.get("待办", [])):
            print("还有未办事项。先用 办结「事项」「结果」，也可用 新任务「另一个任务」保留这件事。")
            return 1, False
        if not review_ok(task, last):
            return 1, False
        if task["当前步骤"] != last or not evidence(task, last):
            print(f'请先用 到 {last}，再用 记 "怎么核实的、亲眼看到了什么"，然后完成。')
            return 1, False
        finish_step(task, last, t)
        task["结果卡"] = dict(zip(("做成了什么", "你会看到什么变化", "要你做什么", "没做完的"), args))
        task["状态"] = "完成"
        task.pop("建议", None)
        task["提醒"] = ""
        task["结束"] = t
    if crossing:
        if task.get("免审理由"):
            leaving["记录"].append([t, "免审：" + task["免审理由"]])
        if check_note:
            leaving["记录"].append([t, check_note])
        task["体检有效"] = True
    return 0, True


def apply_named(data, name, cmd, args, check_note=None):
    """按任务名登记，不切换另一个聊天正在使用的当前任务。"""
    current = data.get("当前任务")
    if current and current["名称"] == name:
        return apply(data, cmd, args, check_note)
    pending = data.get("待续任务", [])
    task = next((entry for entry in pending if entry["名称"] == name), None)
    if not task:
        print("未找到指定的当前或待续任务。")
        return 1, False
    result = apply(data, cmd, args, check_note, task)
    if result == (0, True) and task["状态"] == "完成":
        pending.remove(task)
        data.setdefault("以往任务", []).insert(0, task)
    return result


# ---------------------------------------------------------------- 只读复盘
def project_recap(path, registry, since, until):
    def recent(stamp):
        return isinstance(stamp, (int, float)) and since <= stamp <= until

    if not path.is_file():
        raise ReadError("进度文件无法打开")
    data = load(path)
    project = path.parent
    label = data.get("项目") or project.name
    if not isinstance(label, str):
        raise ValueError("项目名有误")
    counts = Counter()
    waits, repeats, trouble, debts = [], [], [], []
    ledger = []
    reworks = defaultdict(list)
    for entry in data.get("账本", []):
        if recent(entry["时间"]):
            if not all(isinstance(entry.get(k), str) for k in ("来源", "任务", "是什么", "怎么拦")):
                raise ValueError("账本条目有误")
            ledger.append((entry["时间"], label, entry["来源"], entry["是什么"], entry.get("怎么拦") or "无"))
            if entry["来源"] == "返工":
                reworks[entry["任务"]].append(entry["时间"])

    tasks = [data.get("当前任务"), *data.get("待续任务", []), *data.get("以往任务", [])]
    for task in tasks:
        if task is None:
            continue
        name, state = task["名称"], task["状态"]
        start, end = task.get("开始"), task.get("结束")
        active = recent(start) or recent(end)
        records = []
        for step in task["步骤"].values():
            active = active or recent(step.get("开始")) or recent(step.get("结束"))
            records.extend((stamp, msg) for stamp, msg in step.get("记录", []) if recent(stamp))
        # 旧版本只有累计返工数。任务在期内开始，才能确定旧的返工也发生在期内。
        if "最近返工" in task:
            reworked = recent(task["最近返工"])
        else:
            reworked = task.get("返工次数", 0) > 0 and (recent(start) or any(
                (start is None or start <= t) and (end is None or t <= end) for t in reworks[name]))
        if state != "完成":  # 现在还在等你、还卡着的，不管是哪天开始的都算
            counts["等你"] += bool(reply_items(task, until))
            counts["卡住"] += state == "卡住"
        if not (active or records or reworked):
            continue
        counts["有任务"] = 1
        counts["完成"] += int(state == "完成" and recent(end))
        blocked = state == "卡住"
        questions = Counter()
        first_question = {}
        waivers = set()
        for _, msg in sorted(records, key=lambda pair: pair[0]):
            if msg.startswith("等你："):
                question = msg.removeprefix("等你：").strip()
                if task.get("助手") == "Codex":
                    question = re.split(r" · (?=\s*(?:推荐|选项)\s*[：:])", question, maxsplit=1)[0]
                category = next((k for k, words in WAIT_CATEGORIES.items() if any(w in question for w in words)), "其他")
                waits.append((category, f"{label}／{name}：{question[:40]}"))
                normalized = re.sub(r"\d", "", question).strip()
                questions[normalized] += 1
                first_question.setdefault(normalized, question)
            elif msg.startswith("卡住："):
                blocked = True
            elif msg.startswith("记错（返工）："):
                reworked = True
            elif msg.startswith(("免审：", "免体检：", "登记免审：", "登记免体检：")):
                waivers.add(msg.removeprefix("登记"))
        if recent(start):  # 老任务只存了理由，没有单独的登记时间。
            for kind in ("免审", "免体检"):
                if task.get(kind + "理由"):
                    waivers.add(f"{kind}：{task[kind + '理由']}")
        debts.extend(f"{label}／{name}：{msg}" for msg in sorted(waivers))
        repeats.extend(f"{label}／{name}：{first_question[q]}（{n} 次）" for q, n in questions.items() if n >= 2)
        if reworked or blocked:
            events = [word for present, word in ((reworked, "返工过"), (blocked, "卡住过")) if present]
            trouble.append(f"{label}／{name}：" + "、".join(events))

    if counts["有任务"] and registry is not None and not registry.get(str(project_dir(project))):
        debts.append(f"{label}：没登记体检")
    try:
        size = (project / NOTES_NAME).stat().st_size
    except FileNotFoundError:
        size = 0
    if size > 20000:
        debts.append(f"{label}：{NOTES_NAME} 有 {size} 字节")
    counts["项目"] = int(bool(counts["有任务"] or ledger or recent((data.get("Claude") or {}).get("时间"))))
    return counts, waits, repeats, trouble, ledger, debts


def recap(args):
    try:
        days = int(args[0]) if args else 7
        if len(args) > 1 or days <= 0:
            raise ValueError
    except ValueError:
        print("用法：复盘 [正整数天数]")
        return 1
    until = now()
    since = until - days * 86400
    totals = Counter()
    examples = defaultdict(list)
    amounts = Counter()
    repeats, trouble, ledger, debts, unreadable = [], [], [], [], []
    try:
        registry = read_checks()
    except ReadError as exc:
        registry = None
        debts.append(str(exc))
    paths = set()
    for root in scan_roots():
        # 只认「Claude项目」下面第一层的项目文件夹：更深处的进度文件是备份和副本，数进来会重复。
        try:
            folders = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError as exc:
            unreadable.append(str(exc))
            continue
        for folder in folders:
            if os.path.lexists(folder / FILE_NAME):
                paths.add(Path(os.path.realpath(folder)) / FILE_NAME)
    for path in sorted(paths):
        try:
            counts, waits, repeated, problems, entries, missing = project_recap(path, registry, since, until)
        except ReadError:
            unreadable.append(str(path))
            continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            unreadable.append(f"{path}（{exc}）")
            continue
        totals.update(counts)
        for category, example in waits:
            amounts[category] += 1
            if len(examples[category]) < 3:
                examples[category].append(example)
        repeats.extend(repeated)
        trouble.extend(problems)
        ledger.extend(entries)
        debts.extend(missing)

    def section(title, lines):
        print(title)
        print("\n".join(lines) if lines else "无")

    section(f"概况（最近 {days} 天）", [
        f'{totals["项目"]} 个项目有动静，完成了 {totals["完成"]} 个任务，'
        f'现在有 {totals["等你"]} 个任务在等你，{totals["卡住"]} 个任务卡住。'])
    categories = []
    if amounts:
        for category in WAIT_CATEGORIES:
            categories.append(f"{category}：{amounts[category]} 次")
            categories.extend("  " + ex for ex in examples[category])
    section("停下来等你的事", categories)
    section("重复问的", repeats)
    section("返工和卡住", trouble)
    groups = defaultdict(list)
    for _, project, source, issue, prevention in sorted(ledger, key=lambda row: row[0], reverse=True)[:40]:
        groups[project, source].append(f"  {issue}｜{prevention}")
    lines = []
    for (project, source), entries in sorted(groups.items()):
        lines.append(f"{project}／{source}")
        lines.extend(entries)
    if len(ledger) > 40:
        lines.append(f"还有 {len(ledger) - 40} 条")
    section("账本", lines)
    section("欠账", debts)
    if unreadable:
        section("读不出来的项目", unreadable)
    return 0


def reset_time(text):
    value = text.strip()
    if value.isdecimal() and len(value) in (10, 13):
        return int(value) // (1000 if len(value) == 13 else 1)
    current = datetime.now()
    relative = re.fullmatch(r"(今天|明天|后天|(?:周|星期)[一二三四五六日天])\s*(.*)", value)
    if relative:
        day, clock = relative.groups()
        weekly = day.startswith(("周", "星期"))
        if weekly:
            weekday = "一二三四五六日".index(day[-1].replace("天", "日"))
            offset = (weekday - current.weekday()) % 7
        else:
            offset = {"今天": 0, "明天": 1, "后天": 2}[day]
        if clock:
            match = re.fullmatch(r"(\d{1,2})(?:[:：点时](\d{1,2})?分?)?", clock)
            if not match:
                raise ValueError
            hour, minute = int(match[1]), int(match[2] or 0)
        else:
            hour, minute = 0, 0
        target = (current + timedelta(days=offset)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if weekly and target <= current:
            target += timedelta(days=7)
        return int(target.timestamp())
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def usage(args):
    try:
        if not args or args[0] != "Claude":
            raise ValueError
        values = dict(arg.split("=", 1) for arg in args[1:])
        for key in ("5小时", "每周", "Fable每周"):
            values[key] = float(values[key])
            if not 0 <= values[key] <= 100:
                raise ValueError
        if not all(values.get(k, "").strip() for k in ("5小时重置", "每周重置")):
            raise ValueError
        values.setdefault("Fable每周重置", values["每周重置"])
        for key in ("5小时重置", "每周重置", "Fable每周重置"):
            values[key] = round(reset_time(values[key]) / 60) * 60   # 读到的常是 15:59:59，按整分钟显示
    except (KeyError, ValueError):
        print('用法：用量 Claude 5小时=8 每周=5 Fable每周=1 "5小时重置=今天 18:00" "每周重置=周一 09:00"')
        return 1
    values["核对时间"] = now()
    write_json(BASE / "Claude用量.json", values)
    print("已记下 Claude 用量。")
    return 0


def select_task(data, name, cmd, tid):
    active = [t for t in [data.get("当前任务"), *data.get("待续任务", [])] if t]
    if tid and not name and cmd not in ("看", "新任务", "接续"):
        if cmd == "记错":
            active = [t for t in active if t["状态"] != "完成"]
        own = [t for t in active if t.get("Codex对话") == tid and t["状态"] != "完成"]
        if len(own) == 1:
            name = own[0]["名称"]
        elif len(own) > 1 or (active and active[0].get("Codex对话") not in (None, tid)):
            raise ReadError("请用 --任务 任务名 指定要更新的任务。")
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid):
        sid = ""
    cur = data.get("当前任务")
    if not name and not tid and cmd not in ("看", "新任务", "接续"):
        live = bool(cur) and cur["状态"] != "完成"
        claude_cur = live and cur.get("助手", "Claude") == "Claude"
        # 当前任务绑着另一条 Claude 对话（这次调用没带对话编号也算认不准）
        foreign = claude_cur and bool(cur.get("Claude对话")) and cur.get("Claude对话") != sid
        unbound = claude_cur and not cur.get("Claude对话")
        # 当前任务已完成、是别的对话的、或是一件还没绑对话的 Claude 任务：先看自己名下有没有没做完的
        if not live or foreign or unbound:
            unfinished = [t for t in active if t["状态"] != "完成"]
            own = [t for t in unfinished if sid and t.get("Claude对话") == sid]
            if unbound and own:
                # 分不清是“回来办自己的旧任务”还是“刚开了这件新任务、建的时候没带上对话编号”：不猜，要点名
                names = "、".join(f'「{t["名称"]}」' for t in [cur, *own])
                raise ReadError(f"认不准这一条该记到哪件事上（{names}），这次没有记。"
                                '接着办当前这件，先用 接续 "任务名"；记到别的任务上，用 --任务 "任务名"。')
            if len(own) == 1:  # 当前任务不是自己的：自己名下正好一件没做完的，就记到它上面
                name = own[0]["名称"]
            elif foreign:
                raise ReadError(f'当前任务「{cur["名称"]}」是另一条对话在办的，这次没有记。'
                                '接着办它，先用 接续 "任务名"；只给某个任务记一笔，用 --任务 "任务名"。')
            elif cmd == "记错" and not live and unfinished:
                raise ReadError('还有没做完的任务，认不准这一条该记到哪件上，这次没有记。请用 --任务 "任务名" 记错 …。')
    task = next((t for t in active if t["名称"] == name), None) if name else data.get("当前任务")
    return name, task


def release_checks(project):
    try:
        return read_checks().get(str(project), [])
    except ReadError as exc:
        raise ReadError(f"{exc}\n{FIX_CHECKS}") from exc


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "帮助"):
        print(__doc__)
        return 0
    original_args = list(argv)
    name = None
    if argv[0] == "--任务":
        if len(argv) < 3 or not argv[1].strip():
            print("用法：--任务 任务名 命令 [参数]")
            return 1
        name, argv = argv[1], argv[2:]
        if argv[0] in ("新任务", "接续", "活动", "初始化", "体检", "复盘"):
            print('这个命令不能指定任务。请去掉 --任务，例如 流程.py 新任务 "任务名"。')
            return 1
    cmd, args = argv[0], argv[1:]

    if cmd == "活动":  # 自动提醒用：找不到或读不了进度文件就安静退出，绝不报错、绝不覆盖
        try:
            payload = hook_payload()
            cwd = payload.get("cwd") or os.getcwd()
            f = find_file(cwd)
            if f:
                with locked(f):
                    data = load(f)
                    c = {"在干活": bool(args and args[0] == "开始"), "时间": now()}
                    # 绑定对话：记下是哪个对话在做这个项目（工作台据此显示它在问什么、一键跳过去回复）
                    sid = str(payload.get("session_id") or "")
                    if sid:
                        c["对话"] = sid
                        if payload.get("transcript_path"):
                            c["记录文件"] = str(payload["transcript_path"])
                    else:
                        old_c = data.get("Claude") or {}
                        for k in ("对话", "记录文件"):
                            if old_c.get(k):
                                c[k] = old_c[k]
                    data["Claude"] = c
                    save(f, data)
        except ReadError as e:
            print(e)
            return 1
        return 0

    if cmd == "用量":
        try:
            return usage(args)
        except OSError:
            print("用量未保存。请核对工作台数据文件夹的写入权限，再重试刚才的命令。")
            return 1
    if cmd == "复盘":
        return recap(args)
    if cmd == "体检":
        try:
            here = Path(os.getcwd()).resolve()
            found = find_file(here)
            roots = scan_roots()
            if (not found and args[:1] == ["登记"] and not (here / FILE_NAME).is_file()
                    and here not in roots and not any(r in here.parents for r in roots)):
                # 这里不在扫描的文件夹里、又还没有进度文件：分不清项目文件夹是哪一层，登记了以后会找不到
                print("这里还认不出项目文件夹。先在项目的根文件夹运行 流程.py 初始化，再登记体检。")
                return 1
            return check_command(found.parent if found else project_dir(here), args)
        except (ReadError, OSError) as exc:
            print(exc)
            return 1
    cwd = os.getcwd()
    f = find_file(cwd)
    if not f and cmd == "看":
        print("这个项目还没加流程。")
        return 0
    f = f or project_dir(cwd) / FILE_NAME
    try:
        tid = chat.identify(f.parent, original_args, now()) if ASSISTANT == "Codex" and cmd not in ("看", "初始化") else None
        moving = cmd in ("到", "跳过", "完成")
        checks = check_note = None
        if moving:
            _, before = select_task(load(f), name, cmd, tid)
            if crosses_release(before, cmd, args) and not waived(before, cmd, args):
                project = f.parent
                checks = release_checks(project)
                if not run_checks(project, checks):
                    print(FIX_CHECKS)
                    return 1
                check_note = "自动体检通过：" + "、".join(c["名"] for c in checks) if checks else ""
        with locked(f):
            if cmd == "初始化":
                _init(f.parent)
                print(f"已加上流程：{f}")
                return 0
            data = load(f)
            name, prior = select_task(data, name, cmd, tid)
            if moving and before != prior:
                print("任务进度已变，请核对后重试原命令。")
                return 1
            if checks is not None and checks != release_checks(project):
                print("体检登记已变，请按新登记重试原命令。")
                return 1
            repeat_wait = cmd == "等你" and args and same_claude_question(prior, args[0])
            code, changed = apply_named(data, name, cmd, args, check_note) if name else apply(data, cmd, args, check_note)
            selected = data.get("当前任务") if cmd in ("新任务","接续") else prior
            if code==0 and selected and cmd=="接续" and tid:
                if selected.get("Codex对话")!=tid or selected.pop("对话归属待核",False):
                    selected["Codex对话"]=tid
                    selected.pop("对话归属待核",None)
                    selected["步骤"][str(selected["当前步骤"])]["记录"].append([now(),"已在当前 Codex 对话接续。"])
                    changed=True
            if code==0 and selected and not repeat_wait and cmd in ("新任务","到","等你","观察"):
                if tid and selected.get("Codex对话") not in (None,tid):
                    selected["对话归属待核"]=True
                    changed=True
                changed = chat.bind(selected, tid) or changed
                if not selected.get("Codex对话") and ASSISTANT=="Codex":
                    selected["待核对话命令"]={"args":original_args,"time":now()}
                    changed=True
                if cmd == "等你" and tid and selected.get("Codex对话") == tid:
                    item = next((i for i in selected.get("待办", []) if i["事项"] == args[0] and not i.get("结果")), None)
                    records = selected.get("工作台回复", {})
                    slot = reply_slot(args[0], (item or {}).get("登记编号"))
                    if slot not in records and "iid" not in records.get(args[0], {}):
                        slot = args[0]  # 早期回执按问话保存
                    if slot in records:
                        del records[slot]
                        if item:
                            item["回复轮次"] = str(uuid.uuid4())
                        selected["步骤"][str(selected["当前步骤"])]["记录"].append([now(), "再次等你：" + args[0]])
                        changed = True
            # 任务记着是哪条 Claude 对话在办它、在问你：工作台据此打开对的那条对话去回复
            claude_sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
            if (code == 0 and selected and not repeat_wait and cmd != "记错" and selected.get("助手", "Claude") == "Claude"
                    and re.fullmatch(r"[0-9a-fA-F-]{8,64}", claude_sid) and selected.get("Claude对话") != claude_sid
                    and (cmd in ("新任务", "接续", "等你") or (changed and not selected.get("Claude对话")))):
                selected["Claude对话"] = claude_sid
                changed = True
            if code==0 and changed and selected and cmd=="完成" and selected.get("Codex对话"):
                selected["对话归档"] = "待归档"
            if code==0 and changed and selected and not repeat_wait and cmd in ("到","办结","完成","等你","观察"):
                selected["进度版本"] = selected.get("进度版本",0)+1
            if changed:
                _init(f.parent)
                upgrade(f, data)
                save(f, data)
    except (ReadError, OSError) as e:
        print(e if isinstance(e, ReadError) else "无法保存，请检查项目文件夹的权限后重试。")
        return 1
    if code == 0:
        if name:
            tasks = [data.get("当前任务"), *data.get("待续任务", []), *data.get("以往任务", [])]
            selected = next(task for task in tasks if task and task["名称"] == name)
            print(describe({"当前任务": selected}))
        else:
            print(describe(data))
        if cmd == "新任务":
            print(FIRST_TWO)
        elif cmd == "到" and selected and args[0] == str(last_of(selected)):
            print(PROOF)
        elif cmd == "完成":
            print("更新 项目进度.md：只留现状；这次做了什么写进 项目进度_历史.md。")
    if code:
        print('可先用 流程.py 看 核对任务，用 流程.py 帮助 查看命令写法。')
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
