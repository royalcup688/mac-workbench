"""工作台数据的原子读写和设置升级。"""
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path


def display_name(host, custom=None):
    if isinstance(custom, str) and custom.strip():
        return custom.strip()
    host = host or ""
    match = re.search(r"mac([0-9]+)", host, re.I)
    return "Mac" + match[1] if match else host


def reply_items(task, now, assistant="Claude"):
    """这个任务现在等用户回话的事，「现在」清单和回复入口共用这一份，免得两边对不上。
    每项是 (待办条目或 None, 问话)：要拍板的待办；Codex 的任务里观察到点、可以复核的待办；任务本身记的“等你”。
    assistant 是这台电脑由谁当总管，老任务没写「助手」时按它算。"""
    if task["状态"] == "完成":
        return []
    codex = (task.get("助手") or assistant) == "Codex"
    out = [(i, i["事项"]) for i in task.get("待办", [])
           if not i.get("结果") and (i["类型"] == "决定" or (codex and bool(
               i.get("就绪依据") or (i.get("复核时间") and i["复核时间"] <= now))))]
    if task["状态"] == "等你":
        out.append((None, task.get("提醒") or task["名称"]))
    return out


def reply_round(task, item=None):
    """这一问是第几轮：同一件事再问一次会换一个轮次，页面上按旧一轮写的回复不能发给新一轮。"""
    item = item or {}
    return item.get("回复轮次") or item.get("登记编号") or str(task["开始"])


def waiting_fields(task, item=None):
    source = task if item is None else item
    return {"tid": task.get("任务编号") or "", "iid": (item or {}).get("登记编号") or "", "round": reply_round(task, item),
            "advice": [{"reply": a["回复"], "then": a["之后"], "why": a.get("理由", ""),
                        "rec": bool(a.get("推荐"))} for a in source.get("建议") or []]}


def backup(path):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target = path.with_name(f"{path.stem}_升级前_{stamp}{path.suffix}")
    with target.open("xb") as stream:
        stream.write(path.read_bytes())


def write_json(path, value):
    path = Path(path)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix="." + path.name, delete=False) as f:
        try:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


class SettingsError(ValueError):
    pass


def read_settings(path, default_ai="Claude", migrate=False):
    try:
        original = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        if path.is_symlink():
            raise SettingsError(f"{path} 指向的设置文件找不到。保存已停用，请先恢复原文件。")
        original = {}
    except (ValueError, OSError) as exc:
        raise SettingsError(f"读不了 {path}。保存已停用，请从最近的设置副本恢复后刷新页面。") from exc
    ai = original.get("助手", default_ai) if isinstance(original, dict) else None
    codex = ai == "Codex"
    defaults = {"助手": ai, "扫描文件夹": [], "手动添加": [], "隐藏": [], "改名": {},
                "分类顺序": [] if codex else ["记账同步"], "归类": {}, "项目归类": {}, "分类图标": {},
                "本机模块": [], "自动发现模块": not codex, "纳入Codex项目": codex,
                "记账同步": not codex, "订单模块": codex, "回复方式": "直接发给Codex" if codex else "打开Claude对话"}
    if (ai not in ("Claude", "Codex") or any(k in original and not isinstance(original[k], type(v))
                                            for k, v in defaults.items())
            or not isinstance(original.get("首页模块顺序", []), list)
            or original.get("回复方式", defaults["回复方式"]) not in ("直接发给Codex","打开Claude对话","复制回复")
            or not isinstance(original.get("另一台", {}), dict)
            or not all(isinstance(x, dict) and isinstance(x.get("root"), str) and isinstance(x.get("name"), str)
                       for x in original.get("本机模块", []))
            or any(not isinstance(x, str) for k in ("扫描文件夹", "隐藏", "分类顺序", "首页模块顺序")
                   for x in (original.get(k) if isinstance(original.get(k), list) else []))
            or not all(isinstance(x, dict) for x in original.get("手动添加", []))):
        raise SettingsError(f"{path} 的内容有误。保存已停用，请从最近的设置副本恢复后刷新页面。")
    result = {**defaults, **original}
    if migrate and (result != original or not path.exists()):
        if path.exists():
            backup(path)
        write_json(path, result)
    return result
