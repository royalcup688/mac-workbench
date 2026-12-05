"""离线回归。所有写入位于临时副本，项目程序、外部服务和远端账户以样例代替。"""
import contextlib
import hashlib
import http.client
import io
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import sqlite3
import uuid
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True

SOURCE = Path(__file__).resolve().parent
with tempfile.TemporaryDirectory(dir=SOURCE) as empty, patch.dict(os.environ, {"WORKBENCH_DATA_DIR": empty}):
    import 工作台 as wb
import 工作台文件 as files
import 工作台运行 as control
import 流程 as flow
import 对话接续 as transport
import 现在 as current
import 订单模块 as orders

PACKAGE = (SOURCE.parent if SOURCE.name == "本机工作台" else SOURCE) / "mac16安装包"


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=SOURCE, prefix=".工作台测试-")))
        self.project = self.tmp / "项目"
        self.project.mkdir()
        self.replace(flow, "BASE", self.tmp)
        for name, value in dict(DATA_DIR=self.tmp, MODULE_MEMO=self.tmp/"模块记录.json",
                                SETTINGS_FILE=self.tmp/"设置.json", STATE_FILE=self.tmp/"运行记录.json",
                                LOG_DIR=self.tmp/"日志", SCAN_INFO={"time": 0, "roots": [], "projects": []},
                                PROGRAMS={}, MODULES=[], MOD_STATUS={}, STATUS_CACHE={},
                                CODEX_DIR=self.tmp/"codex", SESS_DIR=self.tmp/"claude",
                                TRANSCRIPT_DIR=self.tmp/"对话", BOT_DIR=self.tmp/"机器人",
                                WEEKLY_DIR=self.tmp/"每周", JD_DIR=self.tmp/"报表").items():
            self.replace(wb, name, value)
        self.replace(current, "SESSION_CACHE", {})
        self.replace(current, "SNAPSHOT", {})
        self.replace(current, "REMOTE", {})
        self.replace(flow, "scan_roots", lambda: [self.tmp])
        # 保险：测试只许动临时文件夹里的进度文件。往上找到了真项目的进度文件就立刻报错，不让它写。
        real_find = flow.find_file
        def safe_find(start):
            found = real_find(start)
            if found is not None and self.tmp not in found.parents:
                raise AssertionError(f"测试要动临时文件夹以外的进度文件：{found}")
            return found
        self.replace(flow, "find_file", safe_find)
        self.replace(flow.chat, "identify", lambda *a: None)
        self.replace(flow.chat, "HOME", self.tmp/"codex")
        self.replace(wb, "ThreadingHTTPServer", Mock(side_effect=PermissionError("离线测试直接调用处理函数")))
        self.replace(flow.chat, "CLI", self.tmp/"未提供模拟程序")
        self.replace(transport, "GUARD_POLICY", self.tmp/"模拟代理策略.json")
        self.replace(wb.replies, "OPEN", str(self.tmp/"未提供模拟打开程序"))
        self.use_ai("Claude")

    def replace(self, obj, key, value):
        self.stack.enter_context(patch.object(obj, key, value))

    def use_ai(self, ai):
        self.replace(flow, "ASSISTANT", ai)
        self.replace(flow, "STEPS", flow.STEP_SETS[ai])

    def invoke(self, *args, cwd=None):
        out = io.StringIO()
        with patch.object(os, "getcwd", return_value=str(cwd or self.project)), contextlib.redirect_stdout(out):
            code = flow.main(list(args))
        self.output = out.getvalue()
        return code

    def command(self, *args, ok=True, cwd=None):
        f = self.project / flow.FILE_NAME
        before = f.read_bytes() if f.exists() else None
        code = self.invoke(*args, cwd=cwd)
        self.assertEqual(code, 0 if ok else 1, args)
        if not ok:
            self.assertEqual(f.read_bytes() if f.exists() else None, before)
        return flow.load(f).get("当前任务")


class WorkflowTests(IsolatedCase):
    card = ("做好汇总", "首页显示条数", "无")

    def test_first_two_steps_reminder(self):
        """新任务要打出前两步的四件事，到最后一步要提醒逐条给证据；流程图上前两步的字两套一起守着。"""
        for ai in flow.STEP_SETS:
            self.use_ai(ai)
            last = flow.STEP_SETS[ai][-1]["号"]
            self.assertEqual([s["提示"] for s in flow.STEP_SETS[ai][:2]], ["说一句，再核对复述", "补全、问清、查清、定验收"])
            out = io.StringIO()
            with patch.object(os, "getcwd", return_value=str(self.project)), contextlib.redirect_stdout(out):
                self.assertEqual(flow.main(["新任务", "前两步" + ai]), 0)
                self.assertEqual(flow.main(["到", "3"]), 0)
            self.assertEqual(out.getvalue().count(flow.FIRST_TWO), 1)
            self.assertNotIn(flow.PROOF, out.getvalue())
            for word in ("复述", "借专家脑", "反向采访", "高目标和铁证", "最可能翻车的 3 处", "等用户确认再动手"):
                self.assertIn(word, flow.FIRST_TWO)
            if ai == "Claude":
                self.command("免审", "只改文字")
            out = io.StringIO()
            with patch.object(os, "getcwd", return_value=str(self.project)), contextlib.redirect_stdout(out):
                self.assertEqual(flow.main(["到", str(last)]), 0)
            self.assertIn(flow.PROOF, out.getvalue())

    def test_claude_review_and_verification(self):
        self.command("新任务", "汇总")
        for target in ("9", "10"):
            self.command("到", target, ok=False)
        self.command("跳过", "8", "小改动")
        self.command("到", "9", ok=False)
        self.command("到", "8")
        self.command("跳过", "8", "无需审", ok=False)
        self.command("记", " ", ok=False)
        self.command("记", "已核对写入条件")
        self.command("到", "9")
        self.command("完成", *self.card, ok=False)
        self.command("到", "10")
        self.command("卡住", "等核验")
        self.command("完成", *self.card, ok=False)
        self.command("记", "用副本打开，看到三条记录")
        for args in [(), ("只写一段",), ("结果", "变化"), ("结果", " ", "无"), (*self.card, "")]:
            self.command("完成", *args, ok=False)
        t = self.command("完成", *self.card, "等待实机验收")
        self.assertEqual(list(t["结果卡"].values()), [*self.card, "等待实机验收"])
        self.command("记", "继续", ok=False)

    def test_issue_needs_a_name_when_owner_is_unclear(self):
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "aaaaaaaa-0000-4000-8000-000000000001"}):
            self.command("新任务", "甲的事")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "bbbbbbbb-0000-4000-8000-000000000002"}):
            self.command("新任务", "乙的事")
            self.command("免审", "只改字")
            self.command("到", "10")
            self.command("记", "看过")
            self.command("完成", *self.card)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}):
            self.command("记错", "纠正", "漏了一处", ok=False)
            self.assertIn("认不准", self.output)
            self.command("--任务", "甲的事", "记错", "纠正", "漏了一处")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "aaaaaaaa-0000-4000-8000-000000000001"}):
            self.command("记错", "纠正", "又漏一处")
            self.command("--任务", "甲的事", "免审", "只改字")
            self.command("--任务", "甲的事", "到", "10")
            self.command("--任务", "甲的事", "记", "看过")
            self.command("--任务", "甲的事", "完成", *self.card)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}):
            self.command("记错", "其他", "没有在办的任务时记项目级的")
        book = flow.load(self.project / flow.FILE_NAME)["账本"]
        self.assertEqual([(e["任务"], e["是什么"]) for e in book],
                         [("甲的事", "漏了一处"), ("甲的事", "又漏一处"), ("", "没有在办的任务时记项目级的")])

    def test_step_note_is_not_evidence(self):
        """到 带的那句“现在在做什么”不算审查结论、也不算核实依据，要用 记 写下才算。"""
        self.command("新任务", "只写了打算")
        self.command("到", "8", "准备送审")
        self.command("到", "9", ok=False)
        self.command("记", "审查结论：没有严重问题")
        self.command("到", "10", "准备核实")
        self.command("完成", *self.card, ok=False)
        self.command("记", "打开看过，三条都在")
        self.command("完成", *self.card)

    def test_waiver_and_old_task_beyond_gate(self):
        t = self.command("新任务", "页面")
        self.command("免审", " ", ok=False)
        self.command("免审", "只修改样式")
        self.command("到", "10", "已打开页面看见新版")
        self.command("记", "已打开页面看见新版")
        self.assertEqual(self.command("完成", *self.card)["免审理由"], "只修改样式")
        t["当前步骤"] = 9
        t["步骤"]["9"]["情况"] = "进行中"
        files.write_json(self.project/flow.FILE_NAME, {"当前任务":t})
        self.command("补记", "8", "核对过写入路径")
        self.command("到", "10", "重新打开，记录存在")
        self.command("记", "重新打开，记录存在")
        self.command("完成", *self.card)

    def test_codex_steps_and_pending(self):
        self.use_ai("Codex")
        self.command("新任务", "甲")
        self.command("免审", "无审查步", ok=False)
        self.command("等你", "执行时间", "选项：今天｜今天执行")
        self.command("观察", "条数", "读到报告")
        self.command("新任务", "乙")
        self.command("--任务", "甲", "可复核", "条数", "报告已生成")
        self.command("--任务", "甲", "办结", "条数", "三条")
        self.command("接续", "甲")
        # 还有等你决定的事没办结：不许进上线步骤
        self.command("到", "7", ok=False)
        self.command("办结", "执行时间", "今天")
        self.command("到", "7")
        self.command("到", "8")
        self.command("完成", *self.card, ok=False)
        self.command("记", "打开报告，看见三条")
        self.assertEqual(len(self.command("完成", *self.card)["结果卡"]), 3)
        self.assertEqual(self.command("接续", "乙")["名称"], "乙")

    def test_rework_in_both_step_sets(self):
        for ai, threshold in (("Claude", 7), ("Codex", 6)):
            self.use_ai(ai)
            self.command("新任务", ai)
            self.command("到", "4")
            self.assertFalse(self.command("到", "2").get("返工次数"))
            for n in range(1, 4):
                self.command("到", str(threshold))
                self.command("到", str(threshold))
                t = self.command("到", "3")
                self.assertEqual(t["返工次数"], n)
                self.assertEqual(t["状态"], "卡住" if n == 3 else "进行中")
            self.assertIn("换思路", t["提醒"])

    def test_rework_invalidates_old_evidence(self):
        self.command("新任务", "审查")
        self.command("到", "8")
        self.command("记", "已审查")
        self.command("到", "10", "看见结果")
        self.command("到", "8")
        self.command("到", "9", ok=False)
        self.command("记", "重审通过")
        self.command("到", "10")
        self.command("完成", *self.card, ok=False)

    def test_lock_blocks_every_writer(self):
        f = self.project / flow.FILE_NAME
        self.replace(flow, "hook_payload", lambda:{"cwd":str(self.project),"session_id":"session","transcript_path":"/example"})
        with flow.locked(f):
            self.command("初始化", ok=False)
            self.assertFalse((self.project/flow.NOTES_NAME).exists())
        self.command("新任务", "锁")
        self.command("活动", "开始")
        with flow.locked(f):
            for args in [("活动","停止"), ("记","不能写"), ("初始化",)]:
                self.command(*args, ok=False)
        self.assertEqual(flow.load(f)["Claude"]["对话"], "session")
        self.assertEqual(self.command("等你","请决定","选项：开始｜继续执行")["状态"], "等你")

    def test_old_flow_copies(self):
        for state in ("进行中", "等你", "完成"):
            f = self.project/flow.FILE_NAME
            task = flow.new_task("旧任务")
            task.pop("任务编号")
            task["状态"] = state
            files.write_json(f, {"当前任务": task, "以往任务": [dict(task, 状态="完成")]})
            original = f.read_bytes()
            old = json.loads(original)
            flow.migrate_project(f)
            upgraded = flow.load(f)
            self.assertEqual(upgraded.get("以往任务"),old.get("以往任务"))
            task = old.get("当前任务")
            if task and task["状态"] != "完成" and not task.get("任务编号"):
                self.assertTrue(upgraded["当前任务"]["任务编号"])
                self.assertTrue(any(b.read_bytes()==original for b in self.project.glob("流程进度_升级前*")))
            self.command("看")

    def test_legacy_codex_cli_fixture(self):
        self.use_ai("Codex")
        prior, active = flow.new_task("原任务"), flow.new_task("新任务")
        for task in (prior, active):
            task.pop("任务编号")
        prior["待办"] = [{"事项": "等报告", "类型": "观察", "条件": "报告就绪"}]
        files.write_json(self.project/flow.FILE_NAME, {"当前任务": active, "待续任务": [prior]})
        t=self.command("接续","原任务")
        self.assertTrue(t["任务编号"])
        self.assertEqual(t["待办"][0]["条件"],"报告就绪")
        self.command("办结","等报告","报告已生成")


class FlowUpdateTests(IsolatedCase):
    card = ("完成核对", "可见结果", "无")
    option = "选项：可以｜继续执行"

    def script(self, name, body):
        path = self.project / (name + ".py")
        path.write_text(body, encoding="utf-8")
        # 故意用相对路径。命令在临时项目根目录以外运行就会失败。
        return shlex.join([sys.executable, "-B", path.name])

    def register(self, name, body):
        self.command("体检", "登记", name, self.script(name, body))

    def test_registry_per_project_without_task(self):
        sub = self.project / "子目录"
        sub.mkdir()
        other = self.tmp / "乙"
        other.mkdir()
        a = self.script("核对 条数", "print('好')")
        b = self.script("汇总", "print('汇总')")
        self.command("体检", "登记", "条数", a, cwd=sub)
        self.command("体检", "登记", "汇总", b)
        self.command("体检", "登记", "条数", b, "12", cwd=sub)
        self.command("体检", "登记", "条数", a, "0", ok=False)
        self.command("--任务", "甲", "体检", "取消", "条数", ok=False)
        self.command("体检", "看", cwd=sub)
        self.assertIn("条数（限时 12 秒）", self.output)
        self.assertIn("汇总（限时 300 秒）", self.output)
        self.assertEqual(flow.read_checks()[str(self.project)], [
            {"名": "条数", "命令": b, "限时": 12}, {"名": "汇总", "命令": b, "限时": 300}])
        self.command("体检", "看", cwd=other)
        self.assertIn(flow.NO_CHECKS, self.output)
        self.command("体检", "跑", cwd=sub)
        self.assertIn("条数：通过", self.output)
        self.command("体检", "取消", "条数")
        self.assertEqual([c["名"] for c in flow.read_checks()[str(self.project)]], ["汇总"])
        self.assertFalse((self.project / flow.FILE_NAME).exists())

    def test_subfolder_and_retreat_cannot_dodge_checks(self):
        for ai in ("Claude", "Codex"):
            self.use_ai(ai)
            release = next(s["号"] for s in flow.STEP_SETS[ai] if s["名"] == "正式写入或上线")
            last = flow.STEP_SETS[ai][-1]["号"]
            sub = self.project / ("深处" + ai)
            sub.mkdir()
            flag = self.project / "可过"
            flag.touch()
            self.command("新任务", "绕路" + ai)
            # 进度文件建好以后，当作项目不在扫描的文件夹里：从子文件夹操作，认的仍是进度文件所在的项目
            self.assertTrue((self.project / flow.FILE_NAME).is_file())
            self.replace(flow, "scan_roots", lambda: [])
            check = self.script("要有标记", "import os, sys\nsys.exit(0 if os.path.exists('可过') else 1)")
            self.command("体检", "登记", "要有标记", check, cwd=sub)
            self.command("免审", "只验关卡") if ai == "Claude" else None
            flag.unlink()
            self.command("到", str(release), cwd=sub, ok=False)
            self.assertIn("要有标记：没过", self.output)
            self.command("体检", "看", cwd=sub)
            self.assertIn("要有标记", self.output)
            flag.touch()
            code = self.invoke("到", str(last), cwd=sub)
            self.assertEqual(code, 0, self.output)
            # 从核实退回上线步骤：上次的体检作废，体检不过就退不回去、也完成不了
            flag.unlink()
            self.command("到", str(release), ok=False)
            self.assertIn("要有标记：没过", self.output)
            flag.touch()
            self.assertEqual(self.command("到", str(release))["当前步骤"], release)
            flag.unlink()
            self.command("到", str(last))  # 这一轮体检过了以后没再退回，不用重跑
            self.command("记", "核实过")
            # 带着免体检的旧理由退回上线步骤：旧理由不算数，照样要体检；往前走时理由才管用
            self.command("免体检", "只改文字")
            self.command("到", str(release), ok=False)
            self.assertIn("要有标记：没过", self.output)
            flag.touch()
            t = self.command("到", str(release))
            self.assertNotIn("免体检理由", t)
            self.command("到", str(last))
            self.command("记", "再核实过")
            self.command("完成", *self.card)
        # 认不出项目文件夹时（不在扫描范围、还没有进度文件）不给登记，免得登记到子文件夹名下
        loose = self.tmp / "没建流程" / "子文件夹"
        loose.mkdir(parents=True)
        with patch.object(flow, "find_file", return_value=None):
            self.command("体检", "登记", "金额检查", "true", cwd=loose, ok=False)
            self.assertIn("先在项目的根文件夹运行", self.output)
            # 项目文件夹本身就是扫描的文件夹、或里面已经有进度文件：照常能登记
            self.replace(flow, "scan_roots", lambda: [self.project])
            self.command("体检", "登记", "根上登记", "true")
            self.replace(flow, "scan_roots", lambda: [])
            self.command("体检", "登记", "有进度文件", "true")
        self.assertNotIn(str(loose), flow.read_checks())

    def test_checks_pass_only_at_release_and_log_leaving_step(self):
        for name in ("甲", "乙"):
            self.register(name, f"with open('顺序', 'a') as f: f.write('{name}')")
        self.command("新任务", "交付")
        self.command("到", "8")
        self.command("记", "审查通过")
        t = self.command("到", "9")
        self.assertEqual(t["步骤"]["8"]["记录"][-1][1], "自动体检通过：甲、乙")
        self.assertFalse(t["步骤"]["9"]["记录"])
        self.command("到", "10")
        self.command("记", "亲眼看见结果")
        self.command("完成", *self.card)
        self.assertEqual(self.output.splitlines()[-1], "更新 项目进度.md：只留现状；这次做了什么写进 项目进度_历史.md。")
        self.assertEqual((self.project / "顺序").read_text(), "甲乙")

    def test_failed_checks_show_last_15_lines_and_run_every_entry(self):
        self.register("坏项", "import sys\nfor n in range(20): print(f'输出{n:02}', file=sys.stderr)\nsys.exit(5)")
        self.register("好项", "print('通过')")
        self.command("新任务", "交付")
        self.command("到", "8", "审过数据")
        for args in (("体检", "跑"), ("到", "10")):
            self.command(*args, ok=False)
            self.assertIn("坏项：没过", self.output)
            self.assertIn("好项：通过", self.output)
            self.assertEqual([line for line in self.output.splitlines() if line.startswith("输出")],
                             [f"输出{n:02}" for n in range(5, 20)])
        self.assertIn(flow.FIX_CHECKS, self.output)

    def test_check_timeout_is_a_failure(self):
        cmd = self.script("慢", "import time\nprint('已经开始', flush=True)\ntime.sleep(15)")
        self.command("体检", "登记", "慢", cmd, "1")
        self.command("体检", "跑", ok=False)
        self.assertIn("超时", self.output)
        self.assertIn("已经开始", self.output)

    def test_empty_registry_and_broken_registry(self):
        self.command("新任务", "发布")
        self.command("免审", "只改文案")
        self.command("到", "9")
        self.assertIn(flow.NO_CHECKS, self.output)
        self.command("到", "8")
        registry = self.tmp / flow.CHECKS_NAME
        for content in (b"broken", b"[]", json.dumps({str(self.project): [{"名": "空命令"}]}).encode()):
            registry.write_bytes(content)
            self.command("到", "9", ok=False)
            self.assertIn("体检登记文件读不出来", self.output)
            self.assertIn(flow.FIX_CHECKS, self.output)
            self.command("体检", "跑", ok=False)
            self.command("体检", "登记", "核对", self.script("核对", "pass"), ok=False)
            self.assertEqual(registry.read_bytes(), content)
        registry.unlink()
        registry.symlink_to(self.tmp / "失联的登记文件")
        self.command("到", "9", ok=False)
        self.command("免体检", "只改文案")
        self.assertEqual(self.command("到", "9")["当前步骤"], 9)

    def test_waiver_expires_on_retreat_and_every_new_crossing_runs(self):
        self.command("免体检", "没有任务", ok=False)
        self.register("记录次数", "from pathlib import Path\nwith open('次数','a') as f: f.write('1')\n"
                             "raise SystemExit(0 if Path('可过').exists() else 1)")
        self.command("新任务", "退回")
        self.command("免体检", " ", ok=False)
        self.command("免审", "已单独审过")
        self.command("免体检", " 与文案无关 ")
        t = self.command("到", "10", "已核实")
        self.assertIn("免体检：与文案无关", [r[1] for r in t["步骤"]["2"]["记录"]])
        self.assertFalse((self.project / "次数").exists())
        t = self.command("到", "7")
        self.assertNotIn("免体检理由", t)
        self.assertEqual(t["免审理由"], "已单独审过")
        self.command("到", "9", ok=False)
        (self.project / "可过").touch()
        self.command("到", "9")
        self.command("到", "8")
        self.command("到", "10")
        self.command("记", "再核实")
        self.command("完成", *self.card)
        self.command("免体检", "已经结束", ok=False)
        self.assertEqual((self.project / "次数").read_text(), "111")

    def test_direct_completion_jump_and_skip_on_both_step_sets(self):
        self.register("拦住", "raise SystemExit(1)")
        for ai, previous, release in (("Claude", "8", "9"), ("Codex", "6", "7")):
            with self.subTest(assistant=ai):
                self.use_ai(ai)
                self.command("新任务", ai)
                if ai == "Claude":
                    self.command("到", "7")
                    self.command("免审", "审过")
                for args in (("完成", *self.card), ("到", release)):
                    self.command(*args, ok=False)
                    self.assertIn("拦住：没过", self.output)
                self.command("到", previous, "审过")
                self.command("跳过", previous, "跳过当前步", ok=False)
                self.assertIn("拦住：没过", self.output)
                self.command("免体检", "这项和改动无关")
                t = self.command("跳过", previous, "保留原核对结果")
                self.assertEqual(t["当前步骤"], int(release))
                self.assertIn("免体检：这项和改动无关", [r[1] for r in t["步骤"][previous]["记录"]])

    def test_checks_finish_before_progress_lock(self):
        self.register("查锁", "import fcntl\nfrom pathlib import Path\nwith open('.流程进度.lock', 'a') as f:\n"
                            "    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\nPath('体检已结束').touch()")
        self.command("新任务", "查锁")
        self.command("到", "8")
        self.command("记", "审查结论")
        original = flow.locked
        def after_check(path):
            self.assertTrue((self.project / "体检已结束").is_file())
            return original(path)
        with patch.object(flow, "locked", side_effect=after_check):
            self.assertEqual(self.command("到", "9")["当前步骤"], 9)

    def test_stale_check_cannot_advance_another_task_or_skip_a_new_check(self):
        self.command("新任务", "原任务")
        self.command("免审", "原任务已审")
        self.register("原体检", "pass")
        run = flow.run_checks
        def change_registry(project, checks):
            passed = run(project, checks)
            self.register("新体检", "raise SystemExit(1)")
            return passed
        with patch.object(flow, "run_checks", side_effect=change_registry):
            self.command("到", "9", ok=False)
        self.assertIn("体检登记已变", self.output)
        self.command("体检", "取消", "新体检")
        def change_task(project, checks):
            passed = run(project, checks)
            self.command("新任务", "另一件事")
            return passed
        with patch.object(flow, "run_checks", side_effect=change_task):
            self.assertEqual(self.invoke("到", "9"), 1)
        data = flow.load(self.project / flow.FILE_NAME)
        self.assertEqual([t["当前步骤"] for t in [data["当前任务"], *data["待续任务"]]], [2, 2])

    def test_automatic_notes_do_not_count_as_review_or_final_evidence(self):
        self.register("通过", "pass")
        self.command("新任务", "双关")
        self.command("到", "8")
        self.command("记错", "审查", "尚未给出结论")
        self.command("到", "9", ok=False)
        self.assertIn("需要审查结论", self.output)
        self.command("免体检", "测试无关")
        self.command("跳过", "8", "理由", ok=False)
        self.assertIn("需要审查结论", self.output)
        self.command("记", "确实核对过")
        self.command("到", "10")
        self.command("记错", "纠正", "没有核实证据")
        self.command("免审", "已审过")
        self.command("完成", *self.card, ok=False)
        self.assertIn("怎么核实的", self.output)

    def test_manual_and_rework_ledger_follow_named_task(self):
        self.replace(flow, "now", lambda: 1234)
        self.command("记错", "纠正", "表头漏字", "对照样例")
        self.command("记错", "拼错", "无效", ok=False)
        self.command("新任务", "甲")
        self.command("新任务", "乙")
        self.command("--任务", "甲", "记错", "审查", "漏看一项")
        self.command("--任务", "甲", "到", "4")
        self.command("--任务", "甲", "到", "2", "早期调整")
        self.command("--任务", "甲", "到", "7")
        self.command("--任务", "甲", "到", "3", "重新核对条数")
        data = flow.load(self.project / flow.FILE_NAME)
        self.assertEqual(data["账本"], [
            {"时间":1234, "任务":"", "来源":"纠正", "是什么":"表头漏字", "怎么拦":"对照样例"},
            {"时间":1234, "任务":"甲", "来源":"审查", "是什么":"漏看一项", "怎么拦":""},
            {"时间":1234, "任务":"甲", "来源":"返工", "是什么":"从第 7 步退回第 3 步：重新核对条数", "怎么拦":""}])
        self.assertFalse(data["当前任务"]["步骤"]["2"]["记录"])
        self.assertEqual(data["待续任务"][0]["步骤"]["2"]["记录"],
                         [[1234, "记错（审查）：漏看一项"], [1234, "早期调整"]])
        self.assertEqual(data["待续任务"][0]["返工次数"], 1)

    def test_claude_identical_question_only_updates_changed_advice(self):
        self.command("新任务", "去重")
        self.command("等你", "  核对了吗  ", self.option)
        path = self.project / flow.FILE_NAME
        before = path.read_bytes()
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "aaaaaaaa"}):
            self.command("--任务", "去重", "等你", "核对了吗", self.option)
            self.assertEqual(path.read_bytes(), before)
            t = self.command("--任务", "去重", "等你", "核对了吗", "选项：再看｜重新核对")
        self.assertEqual(t.pop("建议")[0]["回复"], "再看")
        old = json.loads(before)["当前任务"]
        old.pop("建议")
        self.assertEqual(t, old)
        changed = self.command("等你", "请核对第二项", self.option)
        self.assertEqual(len(changed["步骤"]["2"]["记录"]), 2)
        for steps in flow.STEP_SETS.values():
            self.assertEqual(next(s["提示"] for s in steps if s["名"] == "拍板"), "要你点头的才等")
        self.assertEqual(next(s["提示"] for s in flow.STEP_SETS["Claude"] if s["名"] == "把关审查"), "只看不改，至多 3 轮")


    def test_codex_uses_selected_tasks_gate_and_logs_after_completion(self):
        self.use_ai("Codex")
        self.register("失败", "raise SystemExit(1)")
        with patch.object(flow.chat, "identify", return_value="甲对话"):
            self.command("新任务", "甲")
            self.command("到", "6")
        with patch.object(flow.chat, "identify", return_value="乙对话"):
            self.command("新任务", "乙")
            self.command("免体检", "仅乙适用")
        with patch.object(flow.chat, "identify", return_value="甲对话"):
            self.command("到", "7", ok=False)
            self.assertIn("失败：没过", self.output)
            self.command("--任务", "甲", "免体检", "仅甲适用")
            self.command("到", "8")
            self.command("记", "已核实甲")
            self.command("完成", *self.card)
        with patch.object(flow.chat, "identify", return_value="乙对话"):
            self.command("到", "8")
            self.command("记", "已核实乙")
            self.command("完成", *self.card)
        with patch.object(flow.chat, "identify", return_value="丙对话"):
            before = flow.load(self.project / flow.FILE_NAME)
            self.command("记错", "其他", "任务外的反馈")
            data = flow.load(self.project / flow.FILE_NAME)
            self.assertEqual(data.pop("账本")[-1]["任务"], "")
            self.assertEqual(data, before)
        self.assertIn("免体检：仅甲适用", [r[1] for r in data["以往任务"][0]["步骤"]["6"]["记录"]])


class RecapTests(IsolatedCase):
    option = "选项：好｜接着做"
    today = 1_800_000_000

    def setUp(self):
        super().setUp()
        self.stamp = self.today
        self.replace(flow, "now", lambda: self.stamp)

    def test_recap_six_sections_dates_categories_and_debts(self):
        self.stamp -= 8 * 86400
        self.command("新任务", "旧任务")
        self.command("等你", "过期问题", self.option)
        self.command("免审", "过期理由")
        self.command("记错", "其他", "过期账目")
        self.command("到", "10")
        self.command("记", "旧证据")
        self.command("完成", "旧结果", "旧变化", "无")
        self.stamp = self.today
        self.command("新任务", "交付")
        for n in range(1, 5):
            self.command("等你", f"审查第{n}轮，看方案后扫码", self.option)
        for question in ("看完后扫码", "扫码发给我", "转交后重启", "双击这里", "长" * 41 + "截断处"):
            self.command("等你", question, self.option)
        self.command("到", "7")
        self.command("到", "3", "补遗漏")
        self.command("卡住", "材料不齐")
        self.command("记错", "纠正", "漏了表头", "比较列名")
        self.command("免审", "只改字")
        self.command("免体检", "这次只核文字")
        self.command("到", "10")
        self.command("记", "已核实")
        self.command("完成", "已订正", "表头一致", "无")
        self.command("新任务", "停工")
        self.command("卡住", "等材料")
        (self.project / flow.NOTES_NAME).write_text("大" * 7000, encoding="utf-8")
        other = self.tmp / "第二项目"
        other.mkdir()
        self.use_ai("Codex")
        self.command("新任务", "确认时间", cwd=other)
        # 建议里的“审查”不属于问话。Codex 的决定待办也算在等人。
        self.command("等你", "几点开会", "选项：明早｜审查资料", cwd=other)
        script = other / "核对.py"
        script.write_text("pass")
        self.command("体检", "登记", "核对", shlex.join([sys.executable, "-B", script.name]), cwd=other)
        self.assertEqual(self.invoke("复盘", cwd=self.tmp.parent), 0)
        out = self.output
        headings = ["概况（最近 7 天）", "停下来等你的事", "重复问的", "返工和卡住", "账本", "欠账"]
        self.assertEqual([s for s in out.splitlines() if s in headings], headings)
        self.assertIn("2 个项目有动静，完成了 1 个任务，现在有 1 个任务在等你，1 个任务卡住。", out)
        counts = ["审查轮次：4 次", "说开始：1 次", "本人确认：1 次", "转交：1 次", "动手操作：1 次", "其他：2 次"]
        self.assertEqual([s for s in out.splitlines() if s in counts], counts)
        self.assertIn("审查第3轮", out)
        self.assertNotIn("审查第4轮", out)
        self.assertIn("长" * 40, out)
        self.assertNotIn("长" * 41, out)
        self.assertIn("项目／交付：审查第1轮，看方案后扫码（4 次）", out)
        self.assertIn("项目／交付：返工过、卡住过", out)
        self.assertIn("项目／停工：卡住过", out)
        for word in ("项目／纠正\n  漏了表头｜比较列名", "从第 7 步退回第 3 步：补遗漏｜无",
                     "项目：没登记体检", "项目／交付：免审：只改字", "项目／交付：免体检：这次只核文字",
                     "项目进度.md 有 21000 字节"):
            self.assertIn(word, out)
        for word in ("第二项目：没登记体检", "过期", "旧任务"):
            self.assertNotIn(word, out)
        self.assertEqual(self.invoke("复盘", "9"), 0)
        self.assertIn("过期账目", self.output)

    def test_recap_cap_boundary_and_older_waiver(self):
        self.stamp -= 9 * 86400
        self.command("新任务", "跨期任务")
        self.command("免审", "九天前登记")
        self.command("到", "7")
        self.command("到", "3", "九天前返工")
        self.stamp = self.today - 86400
        self.command("记", "恰好一天")
        self.command("记错", "纠正", "恰好一天的问题")
        self.stamp -= 1
        self.command("记错", "纠正", "超过一天的问题")
        self.stamp = self.today
        self.command("复盘", "1")
        self.assertIn("恰好一天的问题", self.output)
        for text in ("九天前", "超过一天的问题", "返工过"):
            self.assertNotIn(text, self.output)
        for n in range(42):
            self.command("记错", "其他", f"条目 {n}")
        self.command("复盘", "1")
        self.assertIn("还有 3 条", self.output)
        self.assertEqual(self.output.count("｜"), 40)
        for args in (("复盘", "0"), ("复盘", "坏"), ("复盘", "1", "2"), ("--任务", "甲", "复盘")):
            self.command(*args, ok=False)

    def test_recap_damaged_project_empty_sections_and_no_writes(self):
        f = self.project / flow.FILE_NAME
        files.write_json(f, {"当前任务": flow.new_task("正常任务")})
        bad = self.tmp / "深一层" / "损坏项目"
        bad.mkdir(parents=True)
        (bad / flow.FILE_NAME).write_bytes(b"broken")
        odd = self.tmp / "结构损坏"
        odd.mkdir()
        files.write_json(odd / flow.FILE_NAME, {"待续任务": [42]})
        # 项目里更深处的进度文件是备份和副本，不能当成另一个项目再数一遍。
        copy = self.project / "改前备份" / "某天"
        copy.mkdir(parents=True)
        files.write_json(copy / flow.FILE_NAME, {"当前任务": flow.new_task("备份里的任务")})
        # 在干净的模块副本上走真正的命令行，连 __pycache__、锁和升级备份也不能出现。
        cli = self.tmp / "临时工具"
        cli.mkdir()
        for name in ("流程.py", "工作台对话.py", "工作台文件.py"):
            shutil.copyfile(SOURCE / name, cli / name)
        files.write_json(cli / "设置.json", {"扫描文件夹": [str(self.tmp), str(bad.parent)]})
        files.write_json(cli / flow.CHECKS_NAME, [])
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in self.tmp.rglob("*")}
        before = snapshot()
        self.replace(flow, "scan_roots", lambda: [self.tmp, bad.parent])
        with patch.object(flow, "locked", side_effect=AssertionError("复盘不能拿锁")):
            self.command("复盘", cwd=self.tmp)
        self.assertIn("1 个项目有动静", self.output)
        for title in ("停下来等你的事", "重复问的", "返工和卡住", "账本"):
            self.assertIn(title + "\n无\n", self.output)
        self.assertEqual(self.output.split("读不出来的项目\n")[1].count(str(bad / flow.FILE_NAME)), 1)
        self.assertIn(str(odd), self.output)
        env = {**os.environ, "WORKBENCH_DATA_DIR": str(cli)}
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        env.pop("PYTHONPYCACHEPREFIX", None)
        proc = subprocess.run([sys.executable, str(cli / "流程.py"), "复盘"], cwd=self.tmp.parent, env=env,
                              capture_output=True, text=True, timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("体检登记文件读不出来", proc.stdout)
        self.assertNotIn("没登记体检", proc.stdout)
        self.assertIn(str(bad), proc.stdout)
        self.assertEqual(snapshot(), before)


def fake_http(method, route, body=None, headers=None):
    h = object.__new__(wb.Handler)
    h.path, h.client_address = route, ("127.0.0.1", 1)
    payload = json.dumps(body or {}).encode()
    h.headers = {"Host":"localhost","X-Token":wb.TOKEN,"Content-Length":str(len(payload))}
    h.headers.update(headers or {})
    h.rfile = io.BytesIO(payload)
    h.send = lambda code, data, *args:(code,data)
    return getattr(h, "do_"+method)()


class ServerTests(IsolatedCase):
    def test_settings_missing_broken_and_backup(self):
        p=wb.SETTINGS_FILE
        self.assertEqual(files.read_settings(p)["助手"],"Claude")
        self.assertFalse(p.exists())
        for bad in (b"{", b"null", b"[]", '{"隐藏":123}'.encode()):
            p.write_bytes(bad)
            with self.assertRaises(files.SettingsError):
                files.read_settings(p,migrate=True)
            self.assertIn("恢复",wb.get_settings()["设置错误"])
            self.assertFalse(fake_http("POST","/api/roots",{"roots":[]})[1]["ok"])
            with self.assertRaises(files.SettingsError):
                wb.save_json(p,{})
            self.assertEqual(p.read_bytes(),bad)
        p.write_text('{"助手":"Codex","自定义":3}')
        original=p.read_bytes()
        settings=files.read_settings(p,migrate=True)
        self.assertTrue(settings["纳入Codex项目"])
        self.assertEqual(next(self.tmp.glob("设置_升级前*")).read_bytes(),original)
        self.assertEqual(files.read_settings(p,migrate=True)["自定义"],3)
        self.assertEqual(len(list(self.tmp.glob("设置_升级前*"))),1)

    def isolate_status(self):
        self.replace(wb,"compute_status",lambda:{p:{"running":False,"ports":[]} for p in wb.PROGRAMS})
        self.replace(wb,"module_status",lambda m:{"data":None,"err":"","time":0})
        self.replace(wb,"probe_result",lambda *a,**kw:{})
        self.replace(wb,"order_module_info",lambda s:{"status":None,"root":s["本机模块"][0]["root"],"added":True})
        self.replace(wb,"live_sessions",lambda:[])
        self.replace(wb,"chat_info",lambda *a:{"bound":None,"others":[]})
        self.replace(wb,"codex_project_paths",lambda:[])
        self.replace(wb,"computer_name",lambda:"测试电脑")

    def profile_fixtures(self):
        # 页面回归用两种设置和模块形状，全部路径都在这次测试的临时目录中。
        source, audit = self.tmp/"样例", self.tmp/"旧设置"
        source.mkdir()
        (audit/"mac16现况").mkdir(parents=True)
        root = self.project/"本地数据库"
        root.mkdir()
        files.write_json(root/flow.FILE_NAME, {"当前任务": flow.new_task("检查目录")})
        cfg = {"名称":root.name, "功能":[{"名称":"打开目录","文件夹":"."}]}
        files.write_json(root/wb.MODULE_FILE, cfg)
        files.write_json(source/"模块记录.json", {str(root):cfg})
        files.write_json(source/"设置.json", {"扫描文件夹":[str(self.project)], "隐藏":[], "记账同步":True})
        order = self.project/"订单写出工作台"
        order.mkdir()
        files.write_json(order/wb.MODULE_FILE, {"name":order.name, "items":[]})
        files.write_json(audit/"mac16现况/设置.json", {"助手":"Codex", "隐藏":[], "扫描文件夹":[str(self.project)],
                         "本机模块":[{"name":order.name, "root":str(order)}],
                         "首页模块顺序":[wb.make_id(str(order), "module")]})
        return source, audit

    def test_two_existing_profiles(self):
        self.isolate_status()
        SOURCE, AUDIT = self.profile_fixtures()
        for path in (SOURCE/"设置.json", AUDIT/"mac16现况/设置.json"):
            shutil.copyfile(path,wb.SETTINGS_FILE)
            shutil.copyfile(SOURCE/"模块记录.json",wb.MODULE_MEMO)
            original=json.loads(wb.SETTINGS_FILE.read_bytes())
            migrated=files.read_settings(wb.SETTINGS_FILE,migrate=True)
            for k,v in original.items():
                self.assertEqual(migrated[k],v)
            wb.scan()
            code,data=fake_http("GET","/api/data")
            self.assertEqual(code,200)
            self.assertEqual(data["ai"],original.get("助手","Claude"))
            self.assertEqual(data["catIcons"],original.get("分类图标",{}))
            for prog in data["programs"]:
                self.assertEqual(prog["hidden"],prog["id"] in original["隐藏"])
                if prog["project"] in original.get("项目归类",{}):
                    self.assertEqual(prog["category"],original["项目归类"][prog["project"]])
            if data["ai"]=="Codex":
                self.assertEqual([m["id"] for m in data["modules"]], original["首页模块顺序"])
                self.assertEqual({m["root"] for m in data["modules"]},{m["root"] for m in original["本机模块"]})
                self.assertTrue(any(m.get("orderPortal") for m in data["modules"]))
            else:
                self.assertIn("记账同步",data["categories"])
                cfg=json.loads((SOURCE/"模块记录.json").read_bytes())
                self.assertTrue(set(m["名称"] for m in cfg.values()) <= {m["name"] for m in data["legacyModules"]})
                ids={p["id"] for p in data["programs"]}
                for root,mod in cfg.items():
                    for item in mod["功能"]:
                        self.assertIn(wb.make_id(root,"模块|"+mod["名称"]+"|"+item["名称"]),ids)
            self.render_page(data)

    def render_page(self,data):
        node=shutil.which("node")
        if not node:
            self.skipTest("未找到 Node")
        js=wb.PAGE_FILE.read_text().split("<script>")[1].split("</script>")[0]
        js=js[:js.index("// ------------------------------------------------------------ 开始\n")]
        pre="""const assert=require('node:assert/strict');
const elements=new Map(), element=()=>({value:'',innerHTML:'',closest:()=>null,contains:()=>false,addEventListener(){},
 querySelectorAll:()=>[],classList:{add(){},remove(){},contains(){return true}}});
global.document={addEventListener(){},querySelectorAll:()=>[],activeElement:element(),getElementById(id){if(!elements.has(id))elements.set(id,element());return elements.get(id)}};
global.window={addEventListener(){}};global.location={hostname:'localhost',port:'8765'};global.matchMedia=()=>({matches:false});
document.documentElement={dataset:{}};"""
        checks="""
renderHome();
assert.ok(/class="prow|class="empty"/.test($('projRows').innerHTML));   // 两台电脑的项目页都是一行一个
assert.ok(moduleList.innerHTML.includes(DATA.ai==='Codex'?'订单写出工作台':'本地数据库'));
assert.ok(resultCard({'做成了什么':'<已完成>'}).includes('&lt;已完成&gt;'));
assert.ok(modulePill({statusErr:true,statusTime:123}).includes('最后一次读成功'));
assert.ok(modPill({statusErr:true,status:{圆标:'正常'}},[]).includes('状态读取失败'));
assert.ok(!modPill({statusErr:true,status:{圆标:'正常'}},[]).includes('正常'));
NOW={computers:[{host:'甲',doing:[{kind:'Claude',cwd:'/x',sid:'s1',summary:'对话名',note:'后台等待结果',start:1}],
  waiting:[{kind:'流程',cwd:'/x',summary:'任务',prompt:'<要你定>'}],done:[{kind:'Codex',cwd:'/y',summary:'活',end:9,reply:'**做完**'}],claudeUsage:{}}],
  codexUsage:{percent:19,reset:123}};
assert.ok(usageBox().includes('已重置') && !usageBox().includes('19%'));   // 过了重置时间，不再显示重置前的旧数
NOW.codexUsage.reset=DATA.now+3600; assert.ok(usageBox().includes('19%'));
NOW.codexUsage.reset=123;
NOW.computers[0].waiting.push({kind:'流程',cwd:'/x',summary:'任务',prompt:'第二问',tid:'',iid:'i2',
  advice:[{reply:'开始',then:'今晚改',why:'最稳',rec:true},{reply:'先不开',then:'不动',why:'',rec:false}]});
const groups=nowItems(), list=listMarkup(groups);
// 同一个任务的两问合成一格，数字仍按两件算
assert.equal(groups.waiting.length,1); assert.equal(groups.count,2);
assert.ok(list.includes('等你 2') && list.includes('2 件事等你定') && list.includes('&lt;要你定&gt;') && list.includes('后台等待结果'));
assert.ok(!staticBody(groups.done[0]).includes('**'));
assert.ok(!usageBox().includes('Pro') && !usageBox().includes('Max'));
assert.equal(pcLabel('mac24的Mac mini'),'Mac24'); assert.equal(pcLabel('mac16'),'Mac16'); assert.equal(pcLabel('别的电脑'),'别的电脑');
assert.notEqual(pcHue('Mac24'),pcHue('Mac16'));
// 到 Claude 对话里回的事：给建议回复，不给输入框
const g=groups.waiting[0], k1=askKey(g,g.asks[0]), k2=askKey(g,g.asks[1]);
pane={key:g.key,t:g,ch:'claude',chat:{ok:true,sid:'s',project:'/x',messages:[],replies:['旧快捷']},src:null,sending:''};
let html=paneHtml();
assert.ok(html.includes('建议回复') && html.includes('推荐') && html.includes('选了会：今晚改') && html.includes('复制并打开对话'));
assert.ok(!html.includes('<textarea') && !html.includes('旧快捷'));          // 一个任务有两问时，不拿对话里的快捷回答去猜是答哪一问
assert.equal(pickedReply(k2),'开始'); assert.equal(pickedReply(k1),'');
picks.set(k2,'先不开'); assert.equal(pickedReply(k2),'先不开');
// 记的是选了哪句话，不是第几个：建议调了顺序，选中的还是那一句；自己改过字就算没选
g.asks[1].advice.reverse(); assert.equal(pickedReply(k2),'先不开'); g.asks[1].advice.reverse();
picks.set(k2,null); assert.equal(pickedReply(k2),''); picks.set(k2,'先不开');
pane.t={...g,asks:[g.asks[0]]}; assert.ok(paneHtml().includes('旧快捷'));   // 只有一问、对话认得准，才用旧的快捷回答
// 清单变了（第一问办完，只剩第二问）：按钮认的是这一问自己的记号，不会错到别的问上
pane.t={...g,asks:[g.asks[1]]}; assert.equal(askByKey(k2).prompt,'第二问'); assert.equal(askByKey(k1),null);
// 同一件事再问一轮：记号跟着变，按上一轮选的、写的都不会跟到新一轮上
assert.notEqual(askKey(g,{...g.asks[1],round:'第二轮'}),k2);
pane.t=g; pane.chat={ok:true,sid:'s',unsure:true,project:'/x',messages:[],replies:['旧快捷']};
html=paneHtml(); assert.ok(html.includes('分不清这件事是 Claude 里的哪条对话') && html.includes('打开这个项目最近的对话') && html.includes('复制这条回复') && !html.includes('复制并打开对话'));
let opened=0; claudeReply=()=>{opened++}; paneCopyGo(k2); assert.equal(opened,0);    // 分不清对话时，绝不带着回复去打开
pane.chat={ok:false,msg:'这条对话没读出来'};
assert.ok(paneHtml().includes('这条对话没读出来') && !paneHtml().includes('复制并打开对话'));
// 能直接送到 Codex 的事：才有输入框和发送按钮，而且只听后台说能不能发
const form=(extra)=>({iid:'i2',advice:[],choices:[],state:null,notice:'',target:{path:'/x',key:'k',issue:'第二问',epoch:'i2'},...extra});
const src=(extra,status)=>({ok:true,replyMode:'直接发给Codex',flows:[{path:'/x',data:{当前任务:{名称:'任务',Codex对话:'t1',_chat:{status,forms:[form(extra)]}}}}]});
pane={key:g.key,t:{...g,asks:[g.asks[1]]},ch:'codex',src:src({canSend:true,blockReason:''},'idle'),sending:''};
html=paneHtml(); assert.ok(html.includes('<textarea') && html.includes('发给 Codex') && !html.includes('maxlength'));
assert.equal(drafts.get(k2),'先不开');                                        // 选中的那句先填进框里：发出去的就是框里看到的
pane.src=src({},'idle'); assert.ok(!paneHtml().includes('<textarea'));         // 后台没说能发，就不给输入框
pane.src=src({canSend:true},'busy');
html=paneHtml(); assert.ok(html.includes('<textarea') && html.includes('发给 Codex'));
pane.src=src({canSend:false,blockReason:'暂时读不到对话清单。'},'unavailable');
html=paneHtml(); assert.ok(html.includes('暂时读不到对话清单') && html.includes('复制这条回复') && html.includes('打开 Codex 对话'));
// 从另一台电脑隔着通道看这一页：那台电脑上的 Codex 点不开，就不摆“打开 Codex 对话”和“复制”
DATA.servePort=8765; location.port='8777';
html=paneHtml(); assert.ok(viaTunnel() && !html.includes('打开 Codex 对话') && !html.includes('复制这条回复') && html.includes('暂时读不到对话清单'));
pane.src=src({canSend:false,blockReason:'x'},'unbound'); assert.ok(paneHtml().includes('那台电脑上'));
location.port='8765'; assert.ok(!viaTunnel());
assert.ok(askedYou({状态:'等你'}) && !askedYou({状态:'进行中',助手:'Claude',待办:[{类型:'观察',就绪依据:'有了'}]}) && askedYou({状态:'待办中',助手:'Codex',待办:[{类型:'观察',就绪依据:'有了'}]}));
// 选中的事没了：停在原地说明，不自动换成别的事；刚打开页面还没点过，才替你选第一件
nowPicked=false; nowSel=''; drawNow(); assert.equal(nowSel,g.key);
pickNow('已经不在清单里的事'); assert.equal(nowSel,'已经不在清单里的事'); assert.ok($('nowPane').innerHTML.includes('不在清单里了'));
goChat('/x','还没登记上的任务编号',''); assert.ok(nowSel.includes('还没登记上的任务编号') && $('nowPane').innerHTML.includes('刚记下'));
wantSel.until=0; drawNow(); assert.ok(nowSel.includes('还没登记上的任务编号') && $('nowPane').innerHTML.includes('不在清单里了'));
DATA.peerName='乙';
const far={group:'waiting',kind:'流程',local:false,host:'乙',cwd:'/p',summary:'任务甲',asks:[{}]};
assert.equal(channelOf(far),'peer'); assert.equal(channelOf({...far,host:'丙'}),'other'); assert.equal(channelOf({...far,group:'done'}),'none');
const oneAsk={cwd:'/p',summary:'任务甲',prompt:'要你定',tid:'',iid:''};
const hit=findForm({flows:[{path:'/p',data:{当前任务:{名称:'任务甲',_chat:{status:'idle',forms:[{target:{issue:'别的'}},{target:{issue:'要你定',path:'/p'}}]}}}}]},oneAsk);
assert.equal(hit.form.target.path,'/p'); assert.equal(hit.status,'idle');
assert.equal(findForm({flows:[{path:'/q',data:{当前任务:{名称:'任务甲',_chat:{forms:[{target:{issue:'要你定'}}]}}}}]},oneAsk),null);
// 两件同名任务问同一句话：按编号对，不会对到另一件上
const two={flows:[{path:'/p',data:{当前任务:{名称:'同名',任务编号:'A',_chat:{status:'idle',forms:[{iid:'1',target:{issue:'问',epoch:'1',n:'甲'}}]}},
  待续任务:[{名称:'同名',任务编号:'B',_chat:{status:'busy',forms:[{iid:'2',target:{issue:'问',epoch:'2',n:'乙'}}]}}]}}]};
assert.equal(findForm(two,{cwd:'/p',summary:'同名',prompt:'问',tid:'B',iid:'2'}).form.target.n,'乙');
assert.equal(findForm(two,{cwd:'/p',summary:'同名',prompt:'问',tid:'A',iid:'1'}).form.target.n,'甲');
// 同一个任务里两件事问话一样：只认编号。编号对不上（那件事已经没了）就当没找到，不顶替到另一件上
const same={flows:[{path:'/p',data:{当前任务:{名称:'任务',任务编号:'T',_chat:{status:'idle',forms:[{iid:'1',target:{issue:'确认',n:'旧'}},{iid:'2',target:{issue:'确认',n:'新'}}]}}}}]};
assert.equal(findForm(same,{cwd:'/p',summary:'任务',prompt:'确认',tid:'T',iid:'2'}).form.target.n,'新');
assert.equal(findForm(same,{cwd:'/p',summary:'任务',prompt:'确认',tid:'T',iid:'9'}),null);
assert.equal(findForm(same,{cwd:'/p',summary:'任务',prompt:'确认',tid:'T',iid:''}),null);
// 轮次对不上（页面上还是上一轮的问话）也当没找到
const again={flows:[{path:'/p',data:{当前任务:{名称:'任务',任务编号:'T',_chat:{status:'idle',forms:[{iid:'1',target:{issue:'确认',epoch:'第二轮'}}]}}}}]};
assert.equal(findForm(again,{cwd:'/p',summary:'任务',prompt:'确认',tid:'T',iid:'1',round:'第一轮'}),null);
assert.ok(findForm(again,{cwd:'/p',summary:'任务',prompt:'确认',tid:'T',iid:'1',round:'第二轮'}));
// 任务状态看任务自己的那条对话：项目里另一条对话在干活，不算这个任务在做
const flx=(task,extra)=>({path:'/t',name:'项目',data:{当前任务:task,Claude:{在干活:true,时间:DATA.now,对话:'别的'}},task,chat:{bound:{id:'别的',open:true,busy:true},others:[]},...extra});
const tk=(claude,extra)=>({名称:'事',状态:'进行中',当前步骤:2,助手:'Claude',步骤:{2:{开始:DATA.now-120}},Claude对话:'我的',_claude:claude,...extra});
const mine=(extra)=>({id:'我的',open:true,busy:false,working:false,time:DATA.now,ask:'',bg:null,timer:null,...extra});
assert.equal(flowState(flx(tk(mine({busy:true,working:true})))).kind,'run');
assert.equal(flowState(flx(tk(mine()))).text,'Claude 停下了，等你回话');
assert.equal(flowState(flx(tk(mine({wrapped:true})))).kind,'held');                          // 正常收尾、没问你：不算等你回话
assert.ok(flowState(flx(tk(mine({wrapped:true,ask:'要你定'})))).text.includes('等你回话'));      // 收尾时问了你：照样等你
assert.equal(flowState(flx(tk(mine({wrapped:true,lostTimer:true})))).kind,'stuck');             // 约的定时随对话重开丢了：标出来
assert.ok(flowState(flx(tk(mine({timer:{n:1,due:DATA.now+7200,since:DATA.now-60}})))).text.includes('约 2 小时后'));
assert.ok(flowState(flx(tk(mine({timer:{n:1,due:DATA.now+30,since:DATA.now-60}})))).text.includes('不到 1 分钟就'));   // 还没到点，不说“时间到了”
assert.ok(flowState(flx(tk(mine({bg:{n:1,since:DATA.now-600}})))).text.includes('已等 10 分钟'));
// 待续的任务：它自己的对话正在办，就不再写“待接续”；没有自己的对话，照旧
assert.equal(flowState(flx(tk(mine({busy:true,working:true})),{held:true})).kind,'run');
assert.equal(flowState(flx(tk(undefined,{Claude对话:''}),{held:true})).kind,'held');
assert.equal(flowState(flx(tk(mine({ask:'要你定'})),{held:true})).text,'Claude 停下了，等你回话');   // 待续的任务，它自己的对话问了你、停着等回话
assert.equal(flowState(flx(tk(mine({ask:'要你定'}),{待办:[{事项:'看看',类型:'观察'}]}))).kind,'wait');      // 还挂着观察事项，也先说等你
assert.equal(flowState(flx(tk(mine({ask:'要你定'}),{当前步骤:6,步骤:{6:{开始:DATA.now-5}}}))).kind,'wait');   // 这一步轮到 Codex，也先说等你
assert.equal(flowState(flx(tk(mine({ask:'要你定',busy:true,working:true})))).kind,'run');                     // 它又在忙了，就不算等你
assert.ok(goReplyBtn(flx(tk(mine(),{任务编号:'T9'})),{kind:'wait'}).includes('data-own="1"'));   // 去回复：去这件事自己的对话
// 清单里的时长：在做的报“已做”，后台等结果的报“已等”，定好时间回来的和不知道开始时间的不报
const row=(note,extra)=>listRow({group:'doing',kind:'Claude',cwd:'/x',summary:'活',host:'甲',note,start:DATA.now-600,...extra},false);
assert.ok(row('').includes('已做 10 分钟') && row('后台等待结果').includes('已等 10 分钟'));
assert.ok(!row('已设定时唤醒').includes('10 分钟') && !row('',{start:undefined}).includes('已做'));
// 新界面：清单前的状态记号、只给另一台的事标机器名、一格一步的进度、按钮字去掉 ▶、表情符号换成线条图标
assert.ok(row('').includes('nl-g run') && row('后台等待结果').includes('nl-g bg') && row('已设定时唤醒').includes('nl-g timer'));
assert.ok(listRow({group:'waiting',kind:'流程',cwd:'/x',summary:'事',host:'甲',local:true,asks:[{prompt:'问'}]},true).includes('nl-g wait'));
assert.ok(!listRow({group:'doing',kind:'Claude',cwd:'/x',summary:'活',host:'甲',local:true},true).includes('class="pc'));
assert.ok(listRow({group:'doing',kind:'Claude',cwd:'/x',summary:'活',host:'乙',local:false},true).includes('class="pc'));
assert.equal(sbar(3,10).split('<i').length-1,10); assert.ok(sbar(3,10).includes('class="cur"') && sbar(3,10).includes('class="done"'));
assert.equal(bare('▶ 开始对账'),'开始对账'); assert.equal(bare('■ 停止'),'停止'); assert.equal(bare('打开文件夹'),'打开文件夹');
assert.ok(glyph('📦').includes('<svg') && glyph('⚙️').includes('<svg') && glyph('🦄')==='🦄' && glyph('<b>')==='&lt;b&gt;');
assert.ok(lead('📁 机器人文件夹').includes('<svg') && lead('📁 机器人文件夹').endsWith('机器人文件夹') && lead('使用说明')==='使用说明');
// 清单说法：定好时间的写多久后接着做；你让先放着的显示“暂停”；定时单独认出来；正在做的写这一步做了多久
assert.equal(noteText({note:'已设定时唤醒',due:DATA.now+7200}),'约 2 小时后接着做'); assert.equal(noteText({note:'已设定时唤醒'}),'到点自动接着做');
const paused=flowState(flx(tk(undefined,{状态:'卡住',提醒:'用户要求先挂起：等下周二再做',Claude对话:''})));
assert.ok(paused.pause && paused.kind==='held' && paused.text==='暂停 · 你说先放着：等下周二再做');
assert.equal(flowState(flx(tk(undefined,{状态:'卡住',提醒:'接口报错',Claude对话:''}))).kind,'stuck');
assert.ok(flowState(flx(tk(mine({timer:{n:1,due:DATA.now+7200,since:DATA.now-60}})))).timer);
assert.ok(flowState(flx(tk(mine({busy:true,working:true})))).text.includes('这一步已做 2 分钟'));
// 菜单：文件夹不重复摆“打开所在文件夹”；属于某一块的程序不摆“放到分类”
menuOpen='m1';
assert.ok(!menuHtml({id:'m1',kind:'文件夹'}).includes('打开所在文件夹') && menuHtml({id:'m1',kind:'脚本'}).includes('打开所在文件夹'));
assert.ok(!menuHtml({id:'m1',kind:'脚本',moduleId:'x'}).includes('放到分类') && menuHtml({id:'m1',kind:'脚本'}).includes('放到分类'));
menuOpen=null;
// 用量的重置时间没读到：不显示成 1970 年
NOW.codexUsage={percent:19,reset:null}; assert.ok(usageBox().includes('19%') && !usageBox().includes('1970') && !usageBox().includes(' 重置'));
// 隔着通道看另一台：订单详情点不开，明说要到那台电脑上打开，不去加载一个打不开的页面
location.port='8777'; let asked=''; const ask0=ask; ask=(title)=>{asked=title;return Promise.resolve(true)};
enterOrders(); assert.ok(viaTunnel() && asked.includes('上打开')); ask=ask0;
// 隔着通道、带着订单页的记号进来（刷新、收藏、前进后退）：去掉记号，不加载订单页
let frames=0; const render0=renderOrders; renderOrders=()=>{frames++}; const close0=closeView; closeView=()=>{};
DATA.orderModule={added:true}; location.hash='#orders'; global.history={replaceState(){location.hash=''}};
syncOrderRoute(); assert.equal(location.hash,''); assert.equal(frames,0);
renderOrders=render0; closeView=close0; location.port='8765';
assert.ok(/class="prow|class="empty"/.test(projRows('')));
// 卡住了、办它的 Claude 对话又问了你：照样写卡住原因，同时算等你（有“去回复”）
{ const t={'当前步骤':7,'步骤':{7:{}},'状态':'卡住','提醒':'缺资料','待办':[],'任务编号':'t1','名称':'甲',_claude:{open:true,busy:false,ask:'怎么办？'}};
  const fl={data:{},task:t,path:'/p'}; let st=flowState(fl);
  assert.equal(st.kind,'wait'); assert.ok(st.text.includes('缺资料')); assert.ok(goReplyBtn(fl,st).includes('去回复'));
  t._claude.ask=''; st=flowState(fl); assert.equal(st.kind,'stuck'); }
// 两条对话最近几句一模一样、不用重画：也记成屏幕上换成了新的那条；正在用输入法打字时不算
{ const ph=paneHtml; paneHtml=()=>'同样的内容';
  pane={key:'K',t:{chatTarget:{row:'这行'}},html:'同样的内容',hist:{ok:true,after:0},histFor:'乙',shownFor:'甲'};
  composing=true; renderPane(); assert.equal(pane.shownFor,'甲');
  composing=false; renderPane(); assert.equal(pane.shownFor,'乙');
  pane.hist={ok:false}; renderPane(); assert.equal(pane.shownFor,undefined);
  paneHtml=ph; pane={key:''}; }
// 换了对话：新那条的前因后果一直读不出来，点几次都不发；显示出来之后再点才发
(async()=>{
  const keep={findForm,askByKey,loadPane,paneErr,api,toast,refresh};
  let sent=0, err='', sess='甲';
  document.getElementById('nowPane').querySelectorAll=()=>[{dataset:{k:'a'},value:'回复内容'}];
  findForm=()=>({form:{canSend:true,target:{binding:sess}}}); askByKey=()=>({tid:'t1'});
  loadPane=()=>{}; paneErr=(k,m)=>{err=m}; toast=()=>{}; refresh=async()=>{};
  api=async()=>{sent++;return {ok:true,msg:'已发出'}};
  pane={key:'K',ch:'codex',sending:'',src:{ok:true},shownFor:'甲'}; draftFor.set('a','甲'); drafts.set('a','回复内容');
  sess='乙';
  await paneSend('a'); assert.equal(sent,0); assert.ok(err.includes('换成另一个'));
  pane.shownFor=undefined;
  await paneSend('a'); await paneSend('a'); assert.equal(sent,0); assert.ok(err.includes('还没显示'));
  pane.shownFor='乙';
  await paneSend('a'); assert.equal(sent,1);
  ({findForm,askByKey,loadPane,paneErr,api,toast,refresh}=keep);
})().catch(e=>{console.error(e);process.exit(1)});
"""
        r=subprocess.run([node],input=pre+"\n"+js+"\nDATA="+json.dumps(data,ensure_ascii=False)+";\n"+checks,
                         text=True,capture_output=True)
        self.assertEqual(r.returncode,0,r.stderr[-2500:])

    def test_modules_and_filtered_entries(self):
        self.isolate_status()
        root=self.project
        chinese=root/"甲"
        english=root/"乙"
        chinese.mkdir()
        english.mkdir()
        for d in ("改前","版本备份","旧版","_试跑"):
            (english/d).mkdir()
            (english/d/"不要运行.sh").touch()
        (english/"打开工作台.command").touch()
        (english/"start.sh").touch()
        cfg={"名称":"中文","首页":["甲"],"功能":[{"名称":"甲","运行":"/bin/bash a.sh","确认":"确认写入","结果":{"3":"待核对"}}]}
        files.write_json(chinese/wb.MODULE_FILE,cfg)
        files.write_json(english/wb.MODULE_FILE,dict(name="英文",programs={"run":{"command":"/bin/bash start.sh","exitCodes":{"2":"等确认"},"danger":"请确认"}},
                                                   tiles=["run"],items=[]))
        key=wb.make_id(str(english),"/bin/bash start.sh")
        files.write_json(wb.SETTINGS_FILE,{"扫描文件夹":[str(root)],"本机模块":[{"root":str(english),"name":"英文"}],
                                          "项目归类":{"乙":"归类"},"归类":{key:"单独归类"},"隐藏":[key],"记账同步":False})
        wb.scan()
        self.assertEqual(len(wb.PROGRAMS),2)
        en=wb.PROGRAMS[key]
        self.assertTrue(en["hidden"] and en["exclusive"])
        self.assertEqual(en["category"],"单独归类")
        self.assertEqual(en["exitCodes"]["2"],"等确认")
        cn=wb.PROGRAMS[wb.make_id(str(chinese),"模块|中文|甲")]
        self.assertEqual(cn["exitCodes"]["3"],"待核对")
        self.assertEqual(cn["confirm"],"确认写入")
        for prog in (cn,en):
            self.assertFalse(fake_http("POST","/api/start",{"id":prog["id"]})[1]["ok"])
        root.rename(self.tmp/"已断开")
        wb.scan()
        self.assertTrue(wb.SCAN_INFO["modules"][0]["missing"])

    def test_status_success_then_failure(self):
        mod={"path":str(self.tmp),"script":"状态.py","name":"测试","missing":False}
        (self.tmp/"状态.py").touch()
        rec={"err":"","time":0,"running":False,"data":None}
        with patch.object(subprocess,"run",return_value=Mock(stdout='{"状态":"ok","圆标":"正常","数字":[7]}',returncode=0)):
            wb._run_module_status(mod,rec)
        success=rec["lastSuccess"]
        with self.assertLogs(level="ERROR"), patch.object(subprocess,"run",return_value=Mock(stdout="not json",stderr="failed",returncode=1)):
            wb._run_module_status(mod,rec)
        wb.SCAN_INFO["modules"]=[mod]
        self.replace(wb,"module_status",lambda m:rec)
        out=wb.modules_data()[0]
        self.assertNotIn("正常",str(out))
        self.assertEqual((out["statusErr"],out["statusTime"],out["status"]["数字"]),("状态读取失败",success,[7]))
        probe=(str(self.tmp/"状态.py"),"incorrect")
        with self.assertLogs(level="ERROR"), patch.object(subprocess,"run") as runner:
            self.assertTrue(wb.probe_result(probe)["failed"])
            runner.assert_not_called()

    def test_identity_fail_closed(self):
        path=SOURCE/"工作台.py"
        answer=control.identity(path)
        conn=Mock()
        response=conn.getresponse.return_value
        response.status=200
        self.replace(control,"HTTPConnection",lambda *a,**kw:conn)
        self.replace(control,"listener",lambda port:{answer["pid"]})
        self.replace(control,"window_app",lambda folder:None)       # 只测核对，不去开真的窗口应用
        response.read.return_value=json.dumps(answer).encode()
        self.assertEqual(control.check(12345,path),os.getpid())
        with patch.object(os,"kill") as kill, patch.object(subprocess,"Popen") as spawn:
            for bad in [b"ok",b'{}', *[json.dumps({**answer,k:v}).encode() for k,v in
                                       (("pid",42),("applicationId","other"),("path","/other"))]]:
                response.read.return_value=bad
                for action in ("--检查","--打开","--启动","--关闭","--重启"):
                    with self.assertRaisesRegex(RuntimeError,"端口被别的程序占用"):
                        control.manage(action,path,12345)
            kill.assert_not_called()
            spawn.assert_not_called()

    def test_http_routes(self):
        self.isolate_status()
        files.write_json(wb.SETTINGS_FILE,{"扫描文件夹":[str(self.project)],"记账同步":False})
        cases=[("/",None),("/ping","applicationId"),("/api/data","flows"),("/api/now","computers"),("/api/log?id=abc","text")]
        try:
            server=wb.ThreadingHTTPServer(("127.0.0.1",0),wb.Handler)
        except PermissionError:
            for route,key in cases:
                code,data=fake_http("GET",route)
                self.assertEqual(code,200)
                self.assertIn(key or "本机工作台",data)
            print("临时端口受沙箱限制，已直接测试相同的 HTTP 处理函数。")
            return
        with server:
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                for route,key in cases:
                    conn=http.client.HTTPConnection(*server.server_address,timeout=3)
                    conn.request("GET",route,headers={"X-Token":wb.TOKEN})
                    res=conn.getresponse()
                    self.assertEqual(res.status,200)
                    payload=res.read()
                    if key:
                        self.assertIn(key,json.loads(payload))
                    else:
                        self.assertIn("本机工作台",payload.decode())
                    conn.close()
            finally:
                server.shutdown()
                thread.join()
        print("页面与四个只读接口通过了随机本机端口的 HTTP 请求。")

    def test_order_warnings(self):
        rows=[dict(text="波波仓登记：permission expired",ref="bobo",level="err"),
              dict(text="波波仓登记未完成",task="bobo",startedAt=90)]
        status={"warnings":[dict(text="波波仓登记异常",task="bobo",startedAt=100),
                            dict(text="发货 connection refused",task="shipping",startedAt=120)],
                "runs":{"bobo":{"startedAt":100}}}
        with self.assertLogs():
            out=orders.merge_warnings(rows,status)
        self.assertEqual(len(out),3)
        self.assertEqual(sum("授权" in w["text"] for w in out),1)
        self.assertTrue(all(w["action"]=="orders" for w in out))
        self.assertNotIn("refused",str(out))

    def test_package_and_install_preflight(self):
        package = PACKAGE
        if not (package/"打包.sh").is_file() and (SOURCE.parent.parent/"mac16安装包/打包.sh").is_file():
            package = self.tmp/"mac16安装包"
            package.mkdir()
            original = SOURCE.parent.parent/"mac16安装包"
            shutil.copy2(original/"打包.sh", package/"打包.sh")
            (package/"工作台").symlink_to(original/"工作台", target_is_directory=True)
            (self.tmp/"本机工作台").symlink_to(SOURCE, target_is_directory=True)
        if not (package/"打包.sh").is_file():
            self.skipTest("后台副本没有 mac16 安装包，本次范围不含外部打包和试装")
        dest=self.tmp/"装配"
        subprocess.run(["bash",str(package/"打包.sh"),str(dest)],check=True,capture_output=True)
        self.assertEqual(len(list(dest.iterdir())),21)
        self.assertTrue((dest/"HX售后模块.py").is_file())   # 工作台.py 要导入它，两台都得装上
        self.assertTrue((dest/"刷新额度.py").is_file())   # 工作台.py 也要导入它
        self.assertEqual((dest/"工作台应用").read_bytes(),(SOURCE/"工作台应用").read_bytes())
        self.assertTrue(os.access(dest/"工作台应用",os.X_OK))
        for p in dest.glob("*.py"):
            self.assertEqual(p.read_bytes(),(SOURCE/p.name).read_bytes())
        self.assertFalse((dest/"设置.json").exists())
        # 试装只用临时文件夹，使用真实安装脚本的无启动分支。
        home=self.tmp/"测试用户"
        (home/"本机工作台").mkdir(parents=True)
        script=(dest/"安装.command").read_text().replace('$HOME',str(home))
        installer=dest/"测试安装.command"
        installer.write_text(script)
        env={**os.environ,"INSTALL_TEST_NO_START":"1","PYTHONDONTWRITEBYTECODE":"1"}
        settings=home/"本机工作台/设置.json"
        settings.write_bytes(b"broken")
        bad=subprocess.run(["bash",str(installer)],env=env,capture_output=True,text=True)
        self.assertNotEqual(bad.returncode,0)
        self.assertIn(str(settings),bad.stdout+bad.stderr)
        self.assertEqual(settings.read_bytes(),b"broken")
        self.assertEqual(list(settings.parent.iterdir()),[settings])
        settings.unlink()
        installed=subprocess.run(["bash",str(installer)],env=env,capture_output=True,text=True)
        self.assertEqual(installed.returncode,0,installed.stdout+installed.stderr)
        self.assertEqual(files.read_settings(settings)["助手"],"Codex")
        self.assertTrue((home/".codex/AGENTS.md").exists())
        # 桌面图标是独立窗口应用，指着装好的工作台，图标用安装包里那个
        apps=list((home/"Desktop").glob("*工作台.app"))
        self.assertEqual(len(apps),1,installed.stdout)
        with patch.object(Path,"home",return_value=home):
            self.assertEqual(control.window_app(home/"本机工作台"),apps[0])
        self.assertEqual((apps[0]/"Contents/Resources/AppIcon.icns").read_bytes(),(dest/"AppIcon.icns").read_bytes())
        self.assertIn("双击开自己的窗口",installed.stdout)
        for name in ("工作台回复.py","工作台对话.py","对话接续.py","订单模块.py"):
            path=dest/name
            path.rename(dest/"缺件")
            fail=subprocess.run(["bash",str(installer)],env=env,capture_output=True,text=True)
            self.assertNotEqual(fail.returncode,0)
            self.assertIn("缺少："+name,fail.stdout)
            (dest/"缺件").rename(path)


    def test_claude_background_and_timer(self):
        from datetime import datetime, timezone
        stamp=datetime.now(timezone.utc).isoformat()
        path=self.tmp/"对话.jsonl"
        rows=[{"timestamp":stamp,"message":{"content":[{"type":"tool_result","content":"Command running in background with ID: abc12345"}]}},
              {"timestamp":stamp,"message":{"content":[]},"toolUseResult":{"id":"scheduled","nextFireAt":int(time.time()+60)*1000}}]
        path.write_text("".join(json.dumps(row)+"\n" for row in rows))
        self.assertEqual(wb.bg_waits(path)["n"],1)
        self.assertEqual(wb.timer_waits(path)["n"],1)
        with path.open("a") as f:
            for name,args in (("TaskStop",{"task_id":"abc12345"}),("CronDelete",{"id":"scheduled"})):
                f.write(json.dumps({"timestamp":stamp,"message":{"content":[{"type":"tool_use","name":name,"input":args}]}})+"\n")
        self.assertIsNone(wb.bg_waits(path))
        self.assertIsNone(wb.timer_waits(path))

    def test_codex_history_and_login_group(self):
        chats=flow.chat
        home=self.tmp/"对话资料"
        folder=home/"sessions"
        folder.mkdir(parents=True)
        path=folder/"对话.jsonl"
        rows=[{"type":"event_msg","payload":{"type":"user_message","message":str(n)}} for n in range(15)]
        path.write_text("".join(json.dumps(row)+"\n" for row in rows))
        self.replace(chats,"HOME",home)
        self.replace(chats,"thread",lambda tid:{"history_mode":"old","rollout_path":str(path)})
        first=chats.history("test")
        earlier=chats.history("test",first["before"])
        self.assertEqual([m["text"] for m in earlier["messages"]+first["messages"]],[str(n) for n in range(15)])
        item={"类型":"决定","事项":"在 Chrome 窗口 A1 登录 某某旗舰店，进入千牛后台"}
        groups=[wb.replies.group_key(item,{"path":"样例","key":k}) for k in ("甲","乙")]
        self.assertEqual(groups[0][0],"login")
        self.assertEqual(*groups)
        separate=wb.replies.group_key({**item,"事项":item["事项"]+"并下单"},{"path":"样例","key":"乙"})
        self.assertNotEqual(groups[0],separate)

    def test_queue_preserves_desktop_ownership_and_custom_permissions(self):
        chats = flow.chat
        self.replace(chats,"thread",lambda tid:dict(archived=False,approval_mode="on-request"))
        self.replace(chats,"latest",lambda tid:dict(status="completed"))
        self.replace(chats,"held_by_writer",lambda tid:True)
        self.replace(chats,"queued",lambda tid:False)
        task = flow.new_task("确认")
        task.update(Codex对话="样例对话", 状态="等你", 提醒="同意吗")
        wb.replies.decorate(str(self.project), {"当前任务":task})
        self.assertEqual(task["_chat"]["status"],"idle")
        self.assertTrue(task["_chat"]["forms"][0]["canSend"])

    def test_separate_reply_actions(self):
        files.write_json(wb.SETTINGS_FILE, {"助手":"Claude","回复方式":"复制回复"})
        with patch.object(subprocess,"run",return_value=Mock(returncode=0)) as run, \
                patch.object(wb.replies,"send_group") as send, patch.object(wb,"open_chat") as open_chat:
            reply={"text":"确认"}
            self.assertTrue(fake_http("POST","/api/copy-reply",reply)[1]["ok"])
            self.assertEqual(run.call_args.args, (["pbcopy"],))
            self.assertFalse(fake_http("POST","/api/chat-reply",reply)[1]["ok"])
            self.assertFalse(fake_http("POST","/api/openchat",reply)[1]["ok"])
            open_chat.assert_not_called()
            send.assert_not_called()
            files.write_json(wb.SETTINGS_FILE, {"助手":"Codex"})
            send.return_value={"ok":True}
            self.assertTrue(fake_http("POST","/api/chat-reply",reply)[1]["ok"])
            send.assert_called_once()
            files.write_json(wb.SETTINGS_FILE, {"助手":"Claude"})
            open_chat.return_value={"ok":True}
            self.assertTrue(fake_http("POST","/api/openchat",{"path":"x","id":"test"})[1]["ok"])
            open_chat.assert_called_once_with("x","test","","")

    def test_timestamped_log_rotation(self):
        path=self.tmp/"日志"/"模拟.log"
        path.parent.mkdir()
        path.write_bytes(b"x" * 5_000_000)
        for content in ("第一行\n第二行\n","再次启动\n"):
            subprocess.run([sys.executable,"-B",str(SOURCE/"工作台运行.py"),"--日志",str(path)],
                           input=content,text=True,check=True)
        lines=path.read_text().splitlines()
        self.assertEqual([s[20:] for s in lines],["第一行","第二行","再次启动"])
        for line in lines:
            self.assertRegex(line,r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} ")
        self.assertEqual(path.with_suffix(".log.1").stat().st_size,5_000_000)

    def test_old_ids_and_named_completion(self):
        t=self.command("新任务","早期任务")
        t.pop("任务编号")
        f=self.project/flow.FILE_NAME
        files.write_json(f,{"当前任务":t,"以往任务":[]})
        original=f.read_bytes()
        flow.migrate_project(f)
        first=flow.load(f)["当前任务"]["任务编号"]
        flow.migrate_project(f)
        self.assertEqual(flow.load(f)["当前任务"]["任务编号"],first)
        self.assertEqual([b.read_bytes() for b in self.project.glob("流程进度_升级前*")],[original])
        self.command("新任务","正在做的")
        self.command("--任务","早期任务","免审","只改文字")
        self.command("--任务","早期任务","到","10")
        self.command("--任务","早期任务","记","读回了文字")
        self.command("--任务","早期任务","完成","订正文字","标题更新","无")
        data=flow.load(f)
        self.assertEqual(data["当前任务"]["名称"],"正在做的")
        self.assertEqual(data["以往任务"][0]["任务编号"],first)
        self.assertEqual(data["以往任务"][0]["状态"],"完成")

    def test_readonly_entry_and_ssh_arguments(self):
        snapshot={"host":"样例电脑","label":"样例电脑","checked":time.time(),"doing":[],"waiting":[],"done":[],"codexUsage":{}}
        path=self.tmp/"现在快照.json"
        files.write_json(path,snapshot)
        before={p.name:p.stat().st_mtime_ns for p in self.tmp.iterdir()}
        result=subprocess.run([sys.executable,"-B",str(SOURCE/"工作台.py"),"--现在"],
                              env={**os.environ,"WORKBENCH_DATA_DIR":str(self.tmp)},capture_output=True,
                              text=True,check=True,timeout=5)
        self.assertEqual(json.loads(result.stdout),snapshot)
        launcher = subprocess.run(["/bin/bash",str(SOURCE/"启动器.sh"),"--现在"],
                                  env={**os.environ,"WORKBENCH_DATA_DIR":str(self.tmp)},
                                  capture_output=True,text=True,check=True,timeout=5)
        self.assertEqual(json.loads(launcher.stdout),snapshot)
        self.assertEqual(before,{p.name:p.stat().st_mtime_ns for p in self.tmp.iterdir()})
        with patch.object(subprocess,"run",return_value=Mock(stdout=result.stdout)) as call:
            self.assertEqual(current.read_peer({"ssh主机名":"test-host"}),snapshot)
            args=call.call_args.args[0]
            self.assertIn("BatchMode=yes",args)
            self.assertIn("ConnectTimeout=5",args)
            self.assertTrue(args[-1].endswith("--现在"))
            self.assertLess(call.call_args.kwargs["timeout"],60)
            with self.assertRaises(ValueError):
                current.read_peer({"ssh主机名":"-bad"})
            self.assertEqual(call.call_count,1)


class AdviceTests(IsolatedCase):
    recommended = "推荐: 今天 | 时间充足｜ 今天开始 "
    option = "选项：明天｜明天开始"
    expected = [{"回复":"今天", "之后":"今天开始", "推荐":True, "理由":"时间充足"},
                {"回复":"明天", "之后":"明天开始", "推荐":False, "理由":""}]

    def test_invalid_wait_preserves_progress_and_prints_example(self):
        invalid = [(), ("确认",), (" ", self.option), ("确认", ""), ("确认", "今天|现在"),
                   ("确认", "推荐：今天｜理由"), ("确认", "推荐：今天｜ ｜之后"),
                   ("确认", "推荐：今天｜原因｜ "), ("确认", "选项： ｜之后"), ("确认", "选项：好"),
                   ("确认", "选项:好|后|多余"), ("确认", "选项:"+"字"*201+"|之后"),
                   ("确认", self.recommended, "推荐：明天｜原因｜之后"),
                   ("确认", self.option, "选项: 明天 |别的结果"),
                   ("确认", self.recommended, "选项:今天|现在")]
        for ai in ("Claude", "Codex"):
            self.use_ai(ai)
            self.command("新任务", ai)
            self.command("等你", "原问话", "选项:已登录|我接着往下做")
            for args in invalid:
                with self.subTest(ai=ai, args=args):
                    with patch("builtins.print", wraps=print) as output:
                        self.command("等你", *args, ok=False)
                    self.assertIn("python3 流程.py 等你", str(output.call_args_list))
            self.command("等你", "边界", "选项:"+"字"*200+"|接着做")

    def test_claude_wait_replaces_and_clears_advice(self):
        self.command("新任务","改页面")
        self.command("免审","只改样式")
        task = self.command("等你","何时开始", self.recommended,self.option)
        self.assertEqual(task["建议"], self.expected)
        self.assertIn("提醒：何时开始\n  推荐：今天｜时间充足｜今天开始", flow.describe({"当前任务":task}))
        self.assertEqual(self.command("等你","何时开始",self.option)["建议"], self.expected[1:])
        self.assertNotIn("建议", self.command("卡住","缺资料"))
        self.command("等你","请扫码","选项：已登录｜接着做")
        self.assertNotIn("建议", self.command("到","10","查到结果"))
        self.command("记","查到结果")
        self.command("等你","确认结果",self.option)
        self.assertNotIn("建议", self.command("完成","结果","变化","无"))

    def test_settled_name_cannot_be_reused(self):
        self.use_ai("Codex")
        self.replace(flow.chat, "identify", lambda *a: "绑定的对话")
        self.command("新任务", "任务")
        first = self.command("等你", "确认", self.option)["待办"][0]["登记编号"]
        self.command("办结", "确认", "同意")
        # 办结过的名字不能再登记：办结和回复都是按名字认的，同名会混在一起
        with patch("builtins.print", wraps=print) as output:
            self.command("等你", "确认", self.recommended, self.option, ok=False)
            self.command("观察", "确认", "有结果", ok=False)
        self.assertIn("换个说法", str(output.call_args_list))
        t = self.command("等你", "确认（第二次）", self.recommended, self.option)
        self.assertEqual([(i["事项"], bool(i.get("结果"))) for i in t["待办"]], [("确认", True), ("确认（第二次）", False)])
        # 重试旧的办结命令：只核对旧结果，不会把新的一问关掉
        t = self.command("办结", "确认", "同意")
        self.assertEqual([(i["登记编号"] == first, bool(i.get("结果"))) for i in t["待办"]], [(True, True), (False, False)])
        rows = current.collect([self.project], "mac16", self.tmp, self.tmp / "没有", [])["waiting"]
        self.assertEqual([(r["prompt"], r["iid"], r["round"], r["ready"]) for r in rows],
                         [("确认（第二次）", t["待办"][1]["登记编号"], t["待办"][1]["登记编号"], False)])

    def test_ready_observation_waits_for_reply_only_on_codex_tasks(self):
        self.command("新任务", "甲")
        self.command("观察", "等资料", "收到结果")
        self.command("可复核", "等资料", "已收到")
        collect = lambda: [(r["summary"], r["prompt"], r["ready"]) for r in
                           current.collect([self.project], "电脑", self.tmp, self.tmp / "没有", [])["waiting"]]
        self.assertEqual(collect(), [])                       # Claude 的任务：到点由 Claude 自己接着查，不摆给用户
        self.use_ai("Codex")
        self.command("新任务", "乙")
        self.command("观察", "等货", "到货")
        self.assertEqual(collect(), [])
        self.command("可复核", "等货", "已到")
        self.assertEqual(collect(), [("乙", "等货", True)])   # Codex 的任务：要用户回一句“接着做”，和回复入口同一个判断
        task = flow.load(self.project / flow.FILE_NAME)["当前任务"]
        self.assertEqual([i["事项"] for i in wb.replies.pending(task)], ["等货"])

    def test_codex_updates_one_registration_and_keeps_receipts_distinct(self):
        self.use_ai("Codex")
        self.replace(flow.chat, "identify", lambda *a:"绑定的对话")
        t = self.command("新任务","任务")
        t = self.command("等你","何时开始", self.recommended,self.option)
        original = t["待办"][0]["登记编号"]
        self.assertEqual(t["待办"][0]["建议"], self.expected)
        self.assertIn("选项：明天｜明天开始", flow.describe({"当前任务":t}))
        # 旧版按问话保存的发件回执也要兼容。
        f = self.project/flow.FILE_NAME
        d = flow.load(f)
        d["当前任务"]["工作台回复"] = {"何时开始":{"state":"sent"}}
        d["当前任务"]["待办"][0]["条件"] = ""  # 旧决定记录可能带着空的观察字段
        flow.save(f,d)
        t = self.command("等你","何时开始",self.option)
        self.assertEqual([(i["登记编号"], i["建议"]) for i in t["待办"]], [(original, self.expected[1:])])
        self.assertFalse(t["工作台回复"])
        self.assertTrue(t["待办"][0]["回复轮次"])
        self.command("观察","何时开始","有空档",ok=False)
        t = self.command("观察","等资料","收到结果","2030-01-02 12:10")
        self.assertNotIn("建议", t["待办"][1])

    def test_now_list_uses_task_names(self):
        # 「现在」页的名字和「项目」页对上：对话办着某件任务就用任务名；Codex 帮某件任务干的活归到那件任务
        t = self.command("新任务", "整理存储")
        t["Claude对话"] = "会话甲"
        flow.save(self.project/flow.FILE_NAME, {"当前任务": t})
        claude = [{"busy": True, "cwd": str(self.project), "id": "会话甲", "name": "对话自己的名字"}]
        row = current.collect([self.project], "本机", self.tmp, self.tmp/"没有", claude)["doing"][0]
        self.assertEqual((row["summary"], row["tid"]), ("整理存储", t["任务编号"]))
        flows = [(self.project, {"当前任务": t})]
        doing = [{"kind": "Codex", "cwd": str(self.project/"子文件夹"), "start": t["开始"] + 5, "summary": "背景：一大段指令"}]
        done = [{"kind": "Codex", "cwd": str(self.project), "start": t["开始"] + 9, "end": t["开始"] + 99, "summary": "只读审查"},
                {"kind": "Codex", "cwd": "/别的项目", "start": t["开始"] + 9, "end": t["开始"] + 99, "summary": "别的活"},
                {"kind": "流程", "cwd": str(self.project), "summary": "做完的任务", "end": 1}]
        current.name_rows(doing, done, flows)
        self.assertEqual(doing[0]["summary"], "Codex 帮忙：整理存储")
        self.assertEqual([d["summary"] for d in done], ["Codex：别的活", "做完的任务"])   # 帮这件任务的那条不再单列
        self.assertIsNone(current.owner_task(flows, str(self.project), t["开始"] - 60))   # 任务开始前的活不算它的
        # 机器人日志：普通英文记录不显示，出错的写“出错了”，中文的照常
        self.assertEqual(wb.friendly("heartbeat ok"), "")
        self.assertEqual(wb.friendly("upload failed: timeout"), wb.BOT_ERROR)
        self.assertEqual(wb.friendly("收到文件 /甲/乙.xlsx"), "收到文件：乙.xlsx")

    def test_waiting_preserves_same_prompt_and_old_entries(self):
        t = self.command("新任务","任务")
        t.update(状态="等你", 提醒="确认", 建议=self.expected,
                 待办=[{"事项":"确认","登记编号":"第一件","类型":"决定"},
                       {"事项":"确认","登记编号":"第二件","类型":"决定","建议":self.expected[1:]}])
        old = dict(t, 名称="旧条目", 待办=[])
        old.pop("任务编号")
        old.pop("建议")
        flow.save(self.project/flow.FILE_NAME, {"当前任务":t,"待续任务":[old]})
        snapshot = current.collect([self.project],"办公室-mAc24",self.tmp,self.tmp/"sessions",[])
        rows = snapshot["waiting"]
        self.assertEqual([(r["tid"], r["iid"]) for r in rows],
                         [(t["任务编号"],"第一件"),(t["任务编号"],"第二件"),(t["任务编号"],""),("","")])
        self.assertEqual(rows[2]["advice"][0], {"reply":"今天","why":"时间充足","then":"今天开始","rec":True})
        self.assertEqual(rows[1]["advice"], [dict(reply="明天", why="", then="明天开始", rec=False)])
        self.assertEqual(rows[3]["advice"], [])
        self.assertEqual(snapshot["label"],"Mac24")
        old_snapshot = dict(host="old", doing=[], done=[], waiting=[{"prompt":"确认"}])
        peer = {"名字":"mac16","ssh主机名":"alias","显示名":"仓库"}
        with patch.object(subprocess,"run",return_value=Mock(stdout=json.dumps(old_snapshot))):
            current.refresh_peer(peer)
        current.SNAPSHOT.update(snapshot)
        result = fake_http("GET", "/api/now")[1]["computers"]
        self.assertEqual([x["label"] for x in result],["Mac24","仓库"])
        self.assertEqual(result[1]["waiting"],[{"prompt":"确认", "tid":"", "iid":"", "round":"", "advice":[]}])


class ReplyTargetTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.replace(wb, "project_dirs", lambda roots: {str(self.project)})
        self.path = str(self.project)
        self.file = self.project/flow.FILE_NAME
        self.use_ai("Codex")
        files.write_json(wb.SETTINGS_FILE, {"助手":"Codex"})
        self.tasks = [flow.new_task("采购") for _ in range(2)]
        for i, task in enumerate(self.tasks):
            task.update(Codex对话=f"对话{i}", 待办=[{"事项":"确认","类型":"决定","登记编号":f"事项{i}",
                        "建议":[{"回复":"同意","理由":"已核对","之后":"执行","推荐":True}]}])
        flow.save(self.file, {"当前任务":self.tasks[0], "待续任务":self.tasks[1:]})
        self.replace(wb, "SCAN_INFO", {"projects":[{"path":self.path,"name":"样例"}]})
        self.replace(flow.chat,"status",lambda tid:"idle")
        self.replace(flow.chat,"held_by_writer",lambda tid:True)
        self.session = Mock()
        self.session.return_value.add.return_value = "模拟排队项"
        self.replace(wb.replies,"Session",self.session)
        self.replace(wb.replies.threading,"Thread",Mock())

    def form(self, index=0):
        flow_data = wb.flows_data()[0]["data"]
        t = flow_data["当前任务"] if index == 0 else flow_data["待续任务"][0]
        return t["_chat"]["forms"][0]

    def post(self, target, **fields):
        return fake_http("POST","/api/chat-reply",{"targets":[target], "text":"同意", **fields})[1]

    def test_local_ids_pin_the_right_task_and_item(self):
        form = self.form(1)
        self.assertTrue(form["canSend"])
        self.assertEqual(form["blockReason"], "")
        self.assertEqual(form["advice"], [dict(reply="同意", why="已核对", then="执行", rec=True)])
        target = form["target"]
        wrong = self.form(0)
        before = self.file.read_bytes()
        for body in ({"tid":wrong["tid"]}, {"iid":wrong["iid"]}, {"iid":""}):
            self.assertFalse(self.post(target, **body)["ok"])
        for change in (dict(tid="过期"),dict(iid="过期"),dict(key=wrong["tid"]),dict(epoch="旧轮次")):
            self.assertFalse(self.post(dict(target, **change))["ok"])
        legacy = {k:v for k,v in target.items() if k not in ("tid","iid")}
        self.assertFalse(self.post(legacy)["ok"])
        self.assertEqual(self.file.read_bytes(), before)
        self.session.assert_not_called()
        self.assertTrue(self.post(target,tid=form["tid"],iid=form["iid"])["ok"])
        self.session.assert_called_once_with("对话1")
        self.assertNotIn("工作台回复", flow.load(self.file)["当前任务"])
        self.assertFalse(self.form(1)["canSend"])
        self.assertFalse(self.post(target)["ok"])

    def test_reply_outcome_is_told_apart(self):
        form = self.form(1)
        done = self.post(form["target"], tid=form["tid"], iid=form["iid"])
        self.assertEqual((done["ok"], done["msg"]), (True, "回复已发出，排队等 Codex 处理。"))
        # Codex 收没收到确认不了：照实说“还没确认”，不说“0/1”，免得人以为没发、再发一遍
        self.session.return_value.add.side_effect = TimeoutError("回执超时")
        form = self.form(0)
        late = self.post(form["target"], tid=form["tid"], iid=form["iid"])
        self.assertFalse(late["ok"])
        self.assertIn("还没确认", late["msg"])
        self.assertNotIn("0/1", late["msg"])
        self.assertEqual(self.form(0)["state"], "unknown")
        self.assertFalse(self.form(0)["canSend"])

    def test_remote_reply_verifies_outer_and_nested_ids(self):
        right, wrong = self.form(1), self.form(0)
        def forward(port, method, path, body, expected):
            self.assertEqual((method,path),("POST","/api/chat-reply"))
            return fake_http(method,path,body)[1]
        with patch.object(wb,"open_peer",return_value=PeerProxyTests.opened), patch.object(wb,"peer_call",side_effect=forward):
            packet = {"action":"reply","text":"同意","targets":[wrong["target"]],"tid":right["tid"],"iid":right["iid"]}
            self.assertFalse(fake_http("POST","/api/peer",packet)[1]["ok"])
            self.session.assert_not_called()
            packet["targets"] = [right["target"]]
            self.assertTrue(fake_http("POST","/api/peer",packet)[1]["ok"])
        self.session.assert_called_once_with("对话1")

    def test_accepted_reply_stays_sent_when_record_cannot_be_written(self):
        """Codex 已经收下、记录却一时写不上：照实说已发出、请不要重发，不能让人以为没发。"""
        form = self.form(1)
        real = wb.replies.mark
        def flaky(targets, projects, receipt, state, notice='', queue_id=None):
            if state == 'queued':
                raise OSError("进度文件正被别的程序占着")
            return real(targets, projects, receipt, state, notice, queue_id)
        self.replace(wb.replies, "mark", flaky)
        out = self.post(form["target"], tid=form["tid"], iid=form["iid"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["accepted"], 1)
        self.assertIn("请不要重发", out["msg"])
        self.assertFalse(self.form(1)["canSend"])      # 回执还留着“待确认”，工作台里不会放行重发
        entry = list(flow.load(self.file)["待续任务"][0]["工作台回复"].values())[0]
        self.assertEqual((entry["state"], entry["session"]), ("pending", "对话1"))   # 记着发给了哪条对话，补记时去那条里核对

    def test_queue_never_starts_a_follow_thread(self):
        form = self.form(1)
        with patch.object(wb.replies.threading, "Thread", side_effect=RuntimeError("线程开不出来")):
            out = self.post(form["target"], tid=form["tid"], iid=form["iid"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["accepted"], 1)

    def test_rebound_session_rejected_before_record_or_delivery(self):
        target = self.form()["target"]
        self.assertEqual(target["binding"], wb.replies.binding("对话0"))
        self.assertNotIn("session",target)
        data = flow.load(self.file)
        data["当前任务"]["Codex对话"] = "刚接续的对话"
        flow.save(self.file, data)
        before = self.file.read_bytes()
        for stale in (target, {k:v for k,v in target.items() if k != "binding"}):
            result = self.post(stale)
            self.assertFalse(result["ok"])
            self.assertIn("没发出去：这件事已换成另一个 Codex 对话在办", result["msg"])
        self.assertEqual(self.file.read_bytes(), before)
        self.session.assert_not_called()
        self.assertTrue(self.post(self.form()["target"])["ok"])
        self.session.assert_called_once_with("刚接续的对话")

    def test_sent_reply_refreshes_memory_and_recent_snapshot(self):
        snapshot = self.tmp/"现在快照.json"
        files.write_json(snapshot, {"checked":time.time(), "waiting":[{"prompt":"旧"}]})
        result = self.post(self.form()["target"])
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(wb.readonly_now(), current.combined()["computers"][0])
        self.assertEqual({r["iid"] for r in wb.readonly_now()["waiting"]}, {"事项0", "事项1"})
        self.assertEqual(json.loads(snapshot.read_bytes()), wb.readonly_now())
        with patch.object(wb.replies, "send_group", return_value={"ok":False, "accepted":1}), \
                patch.object(wb, "refresh_local_snapshot") as refresh:
            self.post(self.form()["target"])
            refresh.assert_called_once_with(force=True)

    def test_sendability_matches_sender_for_mode_status_and_delivery(self):
        target = self.form()["target"]
        for status in ("unbound","missing","archived","unavailable"):
            with self.subTest(status=status), patch.object(flow.chat,"status",return_value=status):
                form = self.form()
                self.assertFalse(form["canSend"])
                self.assertEqual(form["blockReason"],self.post(target)["msg"])
        data = flow.load(self.file)
        records = data["当前任务"].setdefault("工作台回复",{})
        for state in ("pending","queued","unknown","sent","answered","failed","stopped","cancelled"):
            records["确认"] = {"state":state, "version":0}
            flow.save(self.file,data)
            form = self.form()
            self.assertEqual(form["canSend"], state in ("failed","stopped","cancelled"))
            if not form["canSend"]:
                self.assertEqual(form["blockReason"],self.post(target)["msg"])
        files.write_json(wb.SETTINGS_FILE, {"助手":"Codex", "回复方式":"复制回复"})
        self.assertFalse(self.form()["canSend"])
        self.assertEqual(self.form()["blockReason"],self.post(target)["msg"])
        self.session.assert_not_called()

    def test_same_prompt_reminder_and_two_items_have_independent_receipts(self):
        data = flow.load(self.file)
        task = data["当前任务"]
        task.update(状态="等你",提醒="确认")
        task["待办"].append(dict(task["待办"][0], 登记编号="第二项"))
        flow.save(self.file, data)
        forms = wb.flows_data()[0]["data"]["当前任务"]["_chat"]["forms"]
        self.assertEqual([f["iid"] for f in forms],["事项0","第二项",""])
        self.assertTrue(self.post(forms[1]["target"])["ok"])
        forms = wb.flows_data()[0]["data"]["当前任务"]["_chat"]["forms"]
        self.assertEqual([f["canSend"] for f in forms],[True,False,True])
        self.assertTrue(self.post(forms[2]["target"])["ok"])
        forms = wb.flows_data()[0]["data"]["当前任务"]["_chat"]["forms"]
        self.assertEqual([f["canSend"] for f in forms],[True,False,False])

    def test_legacy_target_still_works_when_unambiguous(self):
        data = flow.load(self.file)
        data["待续任务"] = []
        flow.save(self.file, data)
        legacy = {k:v for k,v in self.form()["target"].items() if k not in ("tid","iid")}
        self.assertTrue(self.post(legacy)["ok"])
        self.session.assert_called_once_with("对话0")

    def test_history_checks_requested_task_and_origin_message_uses_label(self):
        target = self.form(1)["target"]
        with patch.object(flow.chat,"history",return_value={"messages":[]}) as history:
            body = {"target":dict(target,tid=self.tasks[0]["任务编号"])}
            self.assertFalse(fake_http("POST","/api/chat-history",body)[1]["ok"])
            history.assert_not_called()
            self.assertTrue(fake_http("POST","/api/chat-history",{"target":target})[1]["ok"])
            history.assert_called_once_with("对话1",None)
            files.write_json(wb.SETTINGS_FILE, {"助手":"Codex","本机名字":"仓库"})
            with patch.object(wb,"computer_name",return_value="MAC16"):
                code, error = fake_http("POST","/api/chat-history",body,headers={"Origin":"http://别处"})
            self.assertEqual(code,403)
            self.assertIn("仓库 工作台",error["msg"])


class ButtonTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        files.write_json(wb.SETTINGS_FILE, {"扫描文件夹":[str(self.project)], "记账同步":False})
        self.replace(wb,"compute_status",lambda:{})
        self.replace(wb,"live_sessions",lambda:[])
        self.replace(wb,"computer_name",lambda:"办公室-mAC24")

    def post(self, api, **body):
        return fake_http("POST","/api/"+api,body)[1]

    def test_labels_and_reply_limit_in_data_and_local_now(self):
        self.assertEqual(files.display_name("小白的电脑","  "), "小白的电脑")
        base = wb.get_settings()
        for custom, other, pc, far in [
            ("", {}, "Mac24", ""),
            ("前台", {"名字":"mac16","ssh主机名":"alias"},"前台","Mac16"),
            ("", {"名字":"mac16","ssh主机名":"alias","显示名":"仓库"},"Mac24","仓库")]:
            files.write_json(wb.SETTINGS_FILE, dict(base, 本机名字=custom, 另一台=other))
            data = fake_http("GET","/api/data")[1]
            self.assertEqual((data["pcLabel"],data["peerLabel"],data["replyMax"]), (pc,far,12000))
            self.assertEqual(wb.now_local()["label"],pc)

    def test_folder_checks_id_directory_and_finder(self):
        p = wb.new_prog("资料",str(self.project),"","文件夹","固定")
        wb.PROGRAMS[p["id"]] = p
        with patch.object(subprocess,"run",return_value=Mock(returncode=0)) as run:
            self.assertFalse(self.post("openfolder",id="未知")["ok"])
            self.assertTrue(self.post("openfolder",id=p["id"])["ok"])
            run.assert_called_once()
            run.return_value.returncode=1
            self.assertFalse(self.post("openfolder",id=p["id"])["ok"])
            self.project.rmdir()
            self.assertFalse(self.post("openfolder",id=p["id"])["ok"])
            self.assertEqual(run.call_count,2)
        error = self.post("start",id="未知")
        self.assertIn("刷新页面",error["msg"])
        self.assertNotIn("重新扫描",error["msg"])

    def test_manual_add_rejects_blank_and_duplicate_and_supports_removal(self):
        entry = dict(name="样例", folder=str(self.project), command="python3 'a b.py'")
        for folder in ("", "  ", str(self.tmp/"没这个目录")):
            self.assertFalse(self.post("add", **dict(entry,folder=folder))["ok"])
        self.assertTrue(self.post("add",**entry)["ok"])
        self.assertFalse(self.post("add", **dict(entry,folder=entry["folder"]+"/.", command='python3 "a b.py"'))["ok"])
        self.assertEqual(len(wb.get_settings()["手动添加"]),1)
        pid = next(iter(wb.PROGRAMS))
        self.assertTrue(self.post("rename",id=pid,name="工具")["ok"])
        self.assertEqual(wb.PROGRAMS[pid]["name"], "工具")
        self.assertTrue(self.post("setcat",id=pid,cat="临时")["ok"])
        self.assertTrue(self.post("hide",id=pid,hide=True)["ok"])
        self.assertTrue(wb.PROGRAMS[pid]["hidden"])
        self.assertTrue(self.post("remove",id=pid)["ok"])
        self.assertFalse(wb.get_settings()["手动添加"])
        self.assertFalse(self.post("remove",id=pid)["ok"])

    def test_category_order_matches_data_and_moves_discovered_categories(self):
        for name in ("乙","丙"):
            root = self.project/name
            root.mkdir()
            files.write_json(root/wb.MODULE_FILE, {"名称":name,"功能":[{"名称":"清单","文件夹":"."}]})
        files.write_json(wb.SETTINGS_FILE,dict(wb.get_settings(), 分类顺序=["甲"]))
        def order():
            return fake_http("GET","/api/data")[1]["categories"]
        first = order()
        self.assertEqual(set(first),{"甲","乙","丙"})
        self.assertTrue(self.post("catmove",name=first[1],step=-1)["ok"])
        self.assertEqual(order(),[first[1],first[0],first[2]])
        self.assertEqual(wb.get_settings()["分类顺序"],order())
        self.assertFalse(self.post("catmove",name=first[1],step=-1)["ok"])
        self.assertFalse(self.post("catmove",name=first[2],step=1)["ok"])
        self.assertFalse(self.post("catmove",name="甲",step=0)["ok"])
        self.assertFalse(self.post("catrename",old="甲",new="乙")["ok"])
        self.assertFalse(self.post("catrename",old="乙",new="仓库")["ok"])
        self.assertFalse(self.post("catdelete",name="乙")["ok"])
        self.assertTrue(self.post("catrename",old="甲",new="仓库")["ok"])
        self.assertIn("仓库",order())
        self.assertTrue(self.post("catdelete",name="仓库")["ok"])
        self.assertNotIn("仓库",order())

    def test_failed_edits_report_reasons_and_preserve_settings(self):
        before = wb.SETTINGS_FILE.read_bytes()
        for api,body in [("rename",dict(id="失效",name="新名")),("setcat",dict(id="失效",cat="甲")),
                         ("hide",dict(id="失效",hide=True)),("remove",dict(id="失效")),
                         ("catrename",dict(old="失效",new="新")),("catdelete",dict(name="失效")),
                         ("catmove",dict(name="失效",step=1)),("clearlog",dict(id="../失效"))]:
            with self.subTest(api=api):
                result = self.post(api,**body)
                self.assertFalse(result["ok"])
                self.assertTrue(result["msg"])
        wb.PROGRAMS["固定"] = dict(source="固定",kind="脚本")
        self.assertFalse(self.post("remove",id="固定")["ok"])
        self.assertFalse(self.post("hide",id="固定",hide="yes")["ok"])
        self.assertEqual(wb.SETTINGS_FILE.read_bytes(),before)
        with self.assertLogs(level="ERROR"), patch.object(wb,"save_json",side_effect=OSError("磁盘只读")):
            self.assertFalse(self.post("rename",id="固定",name="新")["ok"])

    def test_clearlog_archives_and_live_writer_changes_file(self):
        pid = "test"
        wb.PROGRAMS[pid] = dict(kind="脚本")
        path = wb.log_path(pid)
        self.assertFalse(self.post("clearlog",id=pid)["ok"])
        logger = logging.Logger("测试")
        handler = control.rotating_handler(path)
        self.addCleanup(handler.close)
        logger.addHandler(handler)
        saved = []
        for line in ("第一段", "第二段", "三", "四", "五", "六", "七"):
            logger.info(line)
            before = path.read_bytes()
            self.assertIn(line.encode(),before)
            self.assertTrue(self.post("clearlog",id=pid)["ok"])
            saved.append(before)
            archives = sorted(path.parent.glob("test_清空前_*.log"))
            self.assertEqual([p.read_bytes() for p in archives], saved[-5:])
            self.assertRegex(archives[-1].name,r"清空前_\d{8}_\d{6}_\d+")
            self.assertEqual(archives[-1].read_bytes(),before)
            self.assertFalse(self.post("clearlog",id=pid)["ok"])
        logger.info("清空后")
        self.assertNotIn("第二段",wb.read_log(pid))
        self.assertIn("清空后",wb.read_log(pid))
        with self.assertLogs(level="ERROR"), patch.object(Path,"rename",side_effect=OSError("只读")):
            self.assertFalse(self.post("clearlog",id=pid)["ok"])
        self.assertIn("清空后",wb.read_log(pid))

    def test_service_stop_checks_script_and_actual_state(self):
        (self.project/"stop.sh").touch()
        p = {"id":"bot","folder":str(self.project),"kind":"后台服务","stop_script":"stop.sh"}
        wb.PROGRAMS["bot"]=p
        stopped = dict(running=False,loaded=False,autostart=False,launchKnown=True)
        cases = [(0, {}, True), (7,{},False), ("timeout",{},False),
                 (0,dict(running=True),False), (0,dict(loaded=True),False),
                 (0,dict(autostart=True),False), (0,dict(launchKnown=False),False)]
        for code, delta, ok in cases:
            with self.subTest(code=code,delta=delta), patch.object(subprocess,"run") as script, \
                    patch.object(wb,"launch_status",return_value=dict(stopped,**delta)) as probe, \
                    patch.object(control,"log_pipe",return_value=Mock(stdin=io.BytesIO())):
                if code == "timeout":
                    script.side_effect = subprocess.TimeoutExpired("模拟停止",60)
                else:
                    script.return_value = Mock(stdout="",stderr="",returncode=code)
                result = self.post("stop",id="bot")
                self.assertEqual(result["ok"],ok)
                self.assertTrue(result["msg"])
                probe.assert_called_once_with(p)

    def test_service_probe_distinguishes_unloaded_from_unknown(self):
        p = dict(label="test.bot",folder=str(self.project))
        with patch.object(Path,"home",return_value=self.tmp), patch.object(subprocess,"run") as run:
            run.return_value = Mock(returncode=113, stdout="", stderr='Could not find service "test.bot" in domain')
            self.assertTrue(wb.launch_status(p)["launchKnown"])
            plist = self.tmp/"Library/LaunchAgents/test.bot.plist"
            plist.parent.mkdir(parents=True)
            plist.touch()
            run.return_value = Mock(returncode=0, stdout="state = running\npid = 123\n", stderr="")
            status = wb.launch_status(p)
            self.assertTrue(status["running"] and status["autostart"])
            run.side_effect = subprocess.TimeoutExpired("launchctl",5)
            self.assertFalse(wb.launch_status(p)["launchKnown"])

    def test_module_only_offers_implemented_start_actions(self):
        items = [dict(key=name, type="service",service=name,canStart=True) for name in ("shipping","bobo","other")]
        module = dict(id="m", items=items, warnings=[], programIds=[])
        wb.MODULES.append(module)
        with patch.object(wb,"probe_result",return_value={}):
            offered = wb.module_snapshot(module,{})["items"]
        self.assertEqual([i["canStart"] for i in offered],[True, True, False])
        with patch.object(subprocess,"run",return_value=Mock(returncode=0)) as run:
            for item in offered:
                result = self.post("module-action", module="m", key=item["key"], action="start", confirmed=True)
                self.assertEqual(result["ok"], item["canStart"])
            self.assertEqual(run.call_count,2)

    def test_explicit_stale_chat_refused_before_copy_or_open(self):
        self.replace(wb, "SCAN_INFO", {"projects":[{"path":str(self.project)}]})
        files.write_json(self.project/flow.FILE_NAME, {"Claude":{"对话":"aaaaaaaa"}})
        info = {"bound":{"id":"aaaaaaaa","open":True},"others":[]}
        with patch.object(wb,"chat_info",return_value=info), patch.object(subprocess,"run") as run:
            for api, text in (("chat-view",""),("openchat",""),("openchat","同意")):
                result = self.post(api,path=str(self.project),id="过期",text=text)
                self.assertEqual(result, {"ok":False,"msg":wb.CHAT_GONE})
            self.assertTrue(self.post("chat-view",path=str(self.project))["ok"])
            info["bound"]["open"] = False
            self.assertFalse(self.post("openchat",path=str(self.project),id="aaaaaaaa")["ok"])
            run.assert_not_called()

    def test_all_reply_routes_reject_oversize_and_preserve_exact_limit(self):
        self.replace(wb, "SCAN_INFO", {"projects":[{"path":str(self.project)}]})
        body = dict(path=str(self.project), id="aaaaaaaa",text="文"*12000+" ")
        with patch.object(wb,"chat_info",return_value={"bound":{"id":"aaaaaaaa","open":True},"others":[]}), \
                patch.object(wb,"open_peer") as peer, patch.object(subprocess,"run",return_value=Mock(returncode=0)) as run:
            for api,extra in (("openchat",{}),("copy-reply",{}),("peer",{"action":"reply"})):
                result = self.post(api,**body,**extra)
                self.assertFalse(result["ok"])
                self.assertIn("12001",result["msg"])
                self.assertIn("12000",result["msg"])
            peer.assert_not_called()
            run.assert_not_called()
            allowed = "文"*11999+" "
            self.assertTrue(self.post("openchat",**dict(body,text=allowed))["ok"])
            self.assertEqual(run.call_args_list[0].kwargs["input"],allowed)
            files.write_json(wb.SETTINGS_FILE, {"助手":"Codex"})
            self.assertIn("12001",self.post("chat-reply",**body)["msg"])


class ChatViewTests(IsolatedCase):
    def test_recent_messages_keep_talk_only(self):
        with tempfile.TemporaryDirectory(dir=self.tmp) as d:
            f = Path(d) / "a.jsonl"
            rows = [
                {"type": "user", "message": {"content": "第一句"}, "timestamp": "2026-12-03T01:00:00Z"},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "先说一句"}, {"type": "tool_use", "name": "Bash", "input": {}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "content": "工具结果"}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "最后的回答" + "长" * 2000}]}, "timestamp": "2026-12-03T01:00:05Z"},
                {"type": "user", "message": {"content": "<system-reminder>别显示</system-reminder>"}},
                {"type": "user", "message": {"content": "[SYSTEM NOTIFICATION - NOT USER INPUT] 后台通知"}},
                {"type": "user", "isMeta": True, "message": {"content": "元信息"}},
                {"type": "assistant", "isSidechain": True, "message": {"content": [{"type": "text", "text": "子任务的话"}]}},
            ]
            f.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), "utf-8")
            out = wb.recent_messages(f)
        self.assertEqual([m["who"] for m in out], ["you", "ai"])
        self.assertEqual(out[0]["text"], "第一句")
        self.assertTrue(out[1]["text"].startswith("最后的回答") and out[1].get("cut") and len(out[1]["text"]) <= 1501)

    def test_task_remembers_its_own_claude_chat(self):
        sid_a, sid_b = "aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002"
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": sid_a}):
            self.command("新任务", "甲任务")
            self.command("免审", "只改样式")
            self.assertEqual(self.command("等你", "甲要定什么", "选项：好｜接着做")["Claude对话"], sid_a)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": sid_b}):
            self.assertEqual(self.command("新任务", "乙任务")["Claude对话"], sid_b)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "不是编号 ; rm"}):
            # 对话编号不像样：认不准是谁，不带任务名不给记；点名记可以，也不会把归属改掉
            self.command("记", "照常", ok=False)
            self.assertEqual(self.command("--任务", "乙任务", "记", "照常")["Claude对话"], sid_b)
        data = flow.load(self.project / flow.FILE_NAME)
        self.assertEqual(data["待续任务"][0]["Claude对话"], sid_a)
        rows = current.collect([self.project], "mac24的Mac mini", self.tmp, self.tmp / "没有", [])["waiting"]
        self.assertEqual([(r["summary"], r["sid"]) for r in rows], [("甲任务", sid_a)])
        # 甲的对话现在没开着，也不是这个项目最近那条：照样认得，不会换成别的对话
        (self.tmp / "对话" / "项目").mkdir(parents=True)
        (self.tmp / "对话" / "项目" / (sid_a + ".jsonl")).write_text(
            json.dumps({"type": "user", "message": {"content": "甲的话"}, "timestamp": "2026-12-03T01:00:00Z"}), "utf-8")
        with patch.object(wb, "SCAN_INFO", {"projects": [{"path": str(self.project)}]}), \
                patch.object(wb, "chat_info", return_value={"bound": {"id": sid_b, "name": "乙"}, "others": []}), \
                patch.object(wb, "live_sessions", return_value=[]):
            seen = wb.chat_view(str(self.project), sid_a)
            gone = wb.chat_view(str(self.project), "cccccccc-0000-4000-8000-000000000003")
        self.assertEqual((seen["ok"], seen["sid"], [m["text"] for m in seen["messages"]]), (True, sid_a, ["甲的话"]))
        self.assertFalse(gone["ok"])
        # 只给任务编号也能对上甲自己的对话；什么都没给、项目里又有两件事在办：给项目最近那条，但要标“认不准”
        data["Claude"] = {"对话": sid_b}
        flow.save(self.project / flow.FILE_NAME, data)
        with patch.object(wb, "SCAN_INFO", {"projects": [{"path": str(self.project)}]}), \
                patch.object(wb, "chat_info", return_value={"bound": {"id": sid_b, "name": "乙"}, "others": []}), \
                patch.object(wb, "live_sessions", return_value=[]):
            by_tid = wb.chat_view(str(self.project), "", data["待续任务"][0]["任务编号"])
            vague = wb.chat_view(str(self.project))
        self.assertEqual((by_tid["sid"], by_tid["unsure"]), (sid_a, False))
        self.assertEqual((vague["sid"], vague["unsure"]), (sid_b, True))
        tid_a = data["待续任务"][0]["任务编号"]
        with patch.object(wb, "SCAN_INFO", {"projects": [{"path": str(self.project)}]}), \
                patch.object(wb, "chat_info", return_value={"bound": {"id": sid_b, "name": "乙"}, "others": []}), \
                patch.object(wb, "live_sessions", return_value=[]), patch.object(wb.subprocess, "run") as run:
            # 页面带来的是旧的对话编号：以任务现在记着的为准
            self.assertEqual(wb.chat_view(str(self.project), sid_b, tid_a)["sid"], sid_a)
            self.assertFalse(wb.chat_view(str(self.project), "", "已经不在办的任务")["ok"])
            # 带着这件事的回复去打开：对话不是这件事现在记着的那条，就不打开、也不复制
            self.assertFalse(wb.open_chat(str(self.project), sid_b, "同意", tid_a)["ok"])
            self.assertFalse(wb.open_chat(str(self.project), sid_a, "同意", "已经不在办的任务")["ok"])
            run.assert_not_called()
        # 别的对话不带任务名记进度：记到它自己名下那件事上，不碰当前这件；要接手这件事，先 接续
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": sid_a}):
            self.assertEqual(self.command("记", "顺手记一笔")["Claude对话"], sid_b)
            after = flow.load(self.project / flow.FILE_NAME)
            self.assertIn("顺手记一笔", json.dumps(after["待续任务"][0], ensure_ascii=False))
            self.assertNotIn("顺手记一笔", json.dumps(after["当前任务"], ensure_ascii=False))
            self.assertEqual(self.command("--任务", "乙任务", "记", "点名记一笔")["Claude对话"], sid_b)
        # 名下一件事都没有的对话，不带任务名就不给记（免得免体检的理由、错账落到别人的任务上）
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "cccccccc-0000-4000-8000-000000000003"}):
            for args in (("记", "路过"), ("免体检", "只改文字"), ("记错", "纠正", "漏了"), ("到", "3")):
                self.command(*args, ok=False)
                self.assertIn("是另一条对话在办的", self.output)
        # 当前任务没绑对话（建它的那次调用没带编号）、甲名下又另有一件：分不清该记哪件，不猜，一个字都不改；点名才记
        held = flow.load(self.project / flow.FILE_NAME)
        bound = held["当前任务"].pop("Claude对话")
        flow.save(self.project / flow.FILE_NAME, held)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": sid_a}):
            for args in (("免体检", "仅甲改文字"), ("记", "路过"), ("到", "3"), ("等你", "定一下", "选项：好｜接着做"),
                         ("完成", "结果", "变化", "无")):
                self.command(*args, ok=False)
                self.assertIn("认不准这一条该记到哪件事上（「乙任务」、「甲任务」）", self.output)
            t = self.command("--任务", "甲任务", "免体检", "仅甲改文字")
            self.assertNotIn("免体检理由", t)
            self.assertNotIn("Claude对话", t)
            self.assertEqual(flow.load(self.project / flow.FILE_NAME)["待续任务"][0]["免体检理由"], "仅甲改文字")
        held = flow.load(self.project / flow.FILE_NAME)
        held["当前任务"]["Claude对话"] = bound
        flow.save(self.project / flow.FILE_NAME, held)
        # 没带对话编号的调用（比如定时跑的脚本）也认不准是谁：一样不给记
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}):
            self.command("免体检", "只改文字", ok=False)
            self.assertIn("是另一条对话在办的", self.output)
            self.command("--任务", "乙任务", "记", "点名就能记")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": sid_a}):
            self.assertEqual(self.command("接续", "乙任务")["Claude对话"], sid_a)
        # 换一条对话来接续同一个任务：就算别的都没变，也要改记成新的这条
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": sid_b}):
            self.assertEqual(self.command("接续", "乙任务")["Claude对话"], sid_b)

    def test_chat_view_outside_projects_refused(self):
        with patch.object(wb, "SCAN_INFO", {"projects": [{"path": "/项目/甲"}]}):
            self.assertFalse(wb.chat_view("/别处/乙")["ok"])
            with patch.object(wb, "chat_info", return_value={"bound": None, "others": []}), \
                    patch.object(wb.flow, "load", return_value={}):
                r = wb.chat_view("/项目/甲/子目录")
        self.assertTrue(r["ok"])
        self.assertEqual((r["project"], r["sid"], r["messages"]), ("/项目/甲", "", []))


class PeerOpenTests(IsolatedCase):
    def test_forwarding_port_must_match_instance_on_configured_ssh_host(self):
        verified = fake_http("GET","/ping")[1]
        self.assertEqual(wb.peer_instance(verified), wb.INSTANCE_ID)
        files.write_json(wb.SETTINGS_FILE, {"另一台":{"名字":"mac16","ssh主机名":"office-alias"}})
        reply = {"action":"reply","targets":[],"text":"同意"}
        conn = Mock()
        conn.getresponse.return_value.status = 200
        with patch.object(subprocess,"run", return_value=Mock(stdout=json.dumps(verified))) as ssh, \
                patch.object(wb,"port_taken",return_value=True), patch.object(http.client,"HTTPConnection",return_value=conn), \
                patch.object(wb,"peer_call") as forward, patch.object(subprocess,"Popen") as tunnel:
            for reported in (dict(applicationId=control.APP_ID), dict(verified,instanceId="b"*64),
                             dict(verified,applicationId="其他应用")):
                conn.getresponse.return_value.read.return_value = json.dumps(reported).encode()
                self.assertFalse(fake_http("POST","/api/peer",reply)[1]["ok"])
            self.assertIn("office-alias",ssh.call_args.args[0])
            self.assertIn("StrictHostKeyChecking=yes",ssh.call_args.args[0])
            forward.assert_not_called()
            tunnel.assert_not_called()
            conn.getresponse.return_value.read.return_value = json.dumps(verified).encode()
            self.assertTrue(wb.open_peer()["ok"])

    def test_peer_identity_missing_blocks_open_and_reply(self):
        files.write_json(wb.SETTINGS_FILE, {"另一台":{"名字":"mac16","ssh主机名":"alias","显示名":"仓库"}})
        with patch.object(subprocess,"run",return_value=Mock(stdout='{"applicationId":"local.workbench.console.v1"}')), \
                patch.object(wb,"peer_call") as forward, patch.object(wb,"port_taken") as port:
            for route, body in (("/api/peer-open",{}),("/api/peer",{"action":"reply","text":"同意"})):
                result = fake_http("POST",route,body)[1]
                self.assertFalse(result["ok"])
                self.assertIn("仓库 连不上",result["msg"])
            forward.assert_not_called()
            port.assert_not_called()

    def test_swapped_peer_page_cannot_receive_reply(self):
        conn = Mock()
        conn.getresponse.return_value.read.return_value = b'const TOKEN = "another";'
        with patch.dict(wb._PEER,token=None), patch.object(http.client,"HTTPConnection",return_value=conn), \
                patch.object(wb,"open_peer",return_value={"ok":True,"url":"http://127.0.0.1:8777/","instanceId":wb.INSTANCE_ID}):
            out = fake_http("POST","/api/peer",{"action":"reply","text":"同意","targets":[]})[1]
            self.assertFalse(out["ok"])
            self.assertIn("身份",out["msg"])
            conn.request.assert_called_once_with("GET", "/")

    def run_open(self, settings, taken=False, answers=(), exits=None):
        proc = Mock()
        proc.poll.return_value = exits
        proc.returncode = exits
        seq = list(answers)
        with patch.object(wb, "get_settings", return_value=settings), \
                patch.object(wb, "port_taken", return_value=taken), \
                patch.object(wb, "trusted_peer_instance", return_value="a"*64), \
                patch.object(wb, "peer_answers", side_effect=lambda port, expected: seq.pop(0) if seq else False), \
                patch.object(wb.subprocess, "Popen", return_value=proc) as popen, \
                patch.object(wb, "DATA_DIR", Path(self.tmp)), patch.object(wb.time, "sleep"), \
                patch.dict(wb._TUNNEL, {"proc": None, "key": None}):
            return wb.open_peer(), popen

    def test_not_configured_or_bad_port(self):
        r, popen = self.run_open({})
        self.assertFalse(r["ok"]); popen.assert_not_called()
        r, popen = self.run_open({"另一台": {"名字": "mac16", "ssh主机名": "mac16; rm"}})
        self.assertFalse(r["ok"]); popen.assert_not_called()
        r, popen = self.run_open({"另一台": {"名字": "mac16", "ssh主机名": "mac16", "转发端口": 8765}})
        self.assertFalse(r["ok"]); popen.assert_not_called()

    def test_port_held_by_something_else(self):
        r, popen = self.run_open({"另一台": {"名字": "mac16", "ssh主机名": "mac16"}}, taken=True, answers=[False])
        self.assertFalse(r["ok"]); self.assertIn("8777", r["msg"]); popen.assert_not_called()

    def test_reuse_existing_tunnel(self):
        r, popen = self.run_open({"另一台": {"名字": "mac16", "ssh主机名": "mac16"}}, taken=True, answers=[True])
        self.assertEqual(r, {"ok": True, "url": "http://127.0.0.1:8777/", "instanceId":"a"*64}); popen.assert_not_called()

    def test_open_new_tunnel_local_only(self):
        r, popen = self.run_open({"另一台": {"名字": "mac16", "ssh主机名": "mac16"}}, answers=[False, True])
        self.assertTrue(r["ok"])
        args = popen.call_args[0][0]
        self.assertEqual(args[0], "ssh")
        self.assertIn("127.0.0.1:8777:127.0.0.1:8765", args)       # 只给本机用，不对局域网开放
        self.assertIn("BatchMode=yes", args); self.assertEqual(args[-1], "mac16")
        self.assertIn("ControlPath=none", args)

    def test_handed_to_shared_connection(self):
        r, _ = self.run_open({"另一台": {"名字": "mac16", "ssh主机名": "mac16"}}, answers=[False, False, True], exits=0)
        self.assertTrue(r["ok"])

    def test_ssh_fails_plain_message(self):
        r, _ = self.run_open({"另一台": {"名字": "mac16", "ssh主机名": "mac16"}}, exits=255)
        self.assertFalse(r["ok"]); self.assertIn("Mac16 连不上", r["msg"]); self.assertNotIn("ssh", r["msg"].lower())


class PeerProxyTests(IsolatedCase):
    opened = {"ok": True, "url": "http://127.0.0.1:8777/", "instanceId":"a"*64}
    def setUp(self):
        super().setUp()
        self.addCleanup(wb._PEER.update, {"token": None, "data": None, "time": 0})
        wb._PEER.update(token=None, data=None, time=0)

    def test_peer_rejects_unlisted_actions(self):
        with patch.object(wb, "open_peer") as op:
            for bad in ("start", "stop", "settings", None, "../api/start"):
                self.assertFalse(wb.peer_proxy({"action": bad})["ok"])
            op.assert_not_called()

    def test_forwarded_payload_is_whitelisted(self):
        calls = []
        with patch.object(wb, "open_peer", return_value=self.opened), \
                patch.object(wb, "peer_call", side_effect=lambda port, m, path, body, expected: calls.append((port, m, path, body)) or {"ok": True, "msg": "已发给 1/1 条对话。"}):
            r = wb.peer_proxy({"action": "reply", "targets": [{"path": "/甲"}], "text": "好", "id": "x", "path": "/别处"})
        self.assertFalse(r["ok"])
        self.assertFalse(calls)
        with patch.object(wb,"open_peer",return_value=self.opened), patch.object(wb,"peer_call",side_effect=lambda port,m,path,body,expected:calls.append((port,m,path,body)) or {"ok":True}):
            self.assertTrue(wb.peer_proxy({"action":"reply","targets":[{"path":"/甲"}],"text":"好"})["ok"])
        self.assertEqual(calls, [(8777, "POST", "/api/chat-reply", {"targets": [{"path": "/甲"}], "text": "好"})])

    def test_data_cached_and_reply_clears_cache(self):
        n = []
        def call(port, m, path, body, expected):
            n.append(path)
            return {"flows": [{"path": "/甲"}], "replyMode": "直接发给Codex", "programs": ["不该转出来"]}
        with patch.object(wb, "open_peer", return_value=self.opened), \
                patch.object(wb, "peer_call", side_effect=call):
            a = wb.peer_proxy({"action": "data"}); b = wb.peer_proxy({"action": "data"})
            self.assertEqual(n, ["/api/data"]); self.assertNotIn("programs", a); self.assertEqual(a, b)
            wb.peer_proxy({"action": "reply", "targets": [], "text": "x"})
            wb.peer_proxy({"action": "data"})
        self.assertEqual(n, ["/api/data", "/api/chat-reply", "/api/data"])

    def test_reply_lost_answer_is_honest(self):
        with patch.object(wb, "open_peer", return_value=self.opened), \
                patch.object(wb, "peer_call", side_effect=OSError("断了")), \
                patch.object(wb, "get_settings", return_value={"另一台": {"名字": "mac16"}}):
            r = wb.peer_proxy({"action": "reply", "targets": [], "text": "x"})
        self.assertFalse(r["ok"]); self.assertIn("还不确定", r["msg"])

    def test_token_refetched_once_after_restart(self):
        pages = iter([b'<script>const TOKEN = "new";</script>'] * 2)
        seen = []
        class Conn:
            def __init__(self, *a, **k): pass
            def request(self, method, path, body=None, headers=None):
                self.path, self.headers = path, headers or {}
            def getresponse(self):
                if self.path == "/":
                    return Mock(status=200, read=lambda n=None: next(pages))
                seen.append(self.headers.get("X-Token"))
                ok = len(seen) == 2
                return Mock(status=200 if ok else 403, read=lambda n=None: b'{"ok": true}' if ok else b'{"ok": false}')
            def close(self): pass
        import http.client
        with patch.object(http.client, "HTTPConnection", Conn):
            self.assertEqual(wb.peer_call(8777, "GET", "/api/data", None, hashlib.sha256(b"new").hexdigest()), {"ok": True})
        self.assertEqual(seen, ["new", "new"])


class OverviewTests(IsolatedCase):
    def test_recent_sessions_and_cache(self):
        now=int(time.time())
        nested=self.tmp/"sessions/2020/01/01"
        nested.mkdir(parents=True)
        (self.project/"任务 单.md").write_text('先读规则并照做。\n\n# 合并工作台\n接下来验证。')
        def event(kind,p,at=now):
            return json.dumps({"timestamp":at,"type":kind,"payload":p},ensure_ascii=False)
        def make(name,origin="codex_exec",done=False):
            rows=[event("session_meta",dict(cwd=str(self.project),originator=origin)),
                  event("event_msg",dict(type="task_started",started_at=now-120)),
                  event("response_item",dict(type="message",role="user",content=[dict(text="# AGENTS.md instructions\n规则")])),
                  event("turn_context",dict(effort="high",sandbox_policy={"type":"read-only"})),
                  event("response_item",dict(type="message",role="user",content=[dict(text="先读规则并照做。\n读 任务 单.md 并照做。")]))]
            rows.extend([event("padding",dict(dummy="."*70000))]*14)
            rows.append(event("event_msg",dict(type="token_count",rate_limits={"secondary":{"used_percent":14,"resets_at":now+300}})))
            if done:
                rows.append(event("event_msg",dict(type="task_complete",last_agent_message="核对完成。下一句。",completed_at=now)))
            p=nested/(name+".jsonl")
            p.write_text("\n".join(rows)+"\n")
            return p
        make("进行中")
        make("完成",done=True)
        make("互动","desktop")
        stale=make("停写")
        os.utime(stale,(now-3600,now-3600))
        old=make("旧文件")
        os.utime(old,(now-4*86400,now-4*86400))
        work,done,limits=current.codex_sessions(self.tmp/"sessions",now)
        self.assertEqual(len(work),1)
        self.assertEqual((work[0]["summary"],work[0]["effort"],work[0]["access"],work[0]["duration"]),("合并工作台","high","只读",120))
        self.assertEqual([(v["reply"],v["duration"]) for v in done],[("核对完成",120)])
        self.assertEqual(limits,{"percent":14,"reset":now+300,"checked":now})
        self.assertNotIn(old,current.SESSION_CACHE)
        with patch.object(current,"parse_session",side_effect=AssertionError):
            self.assertEqual(current.codex_sessions(self.tmp/"sessions",now),(work,done,limits))
        self.assertEqual(current.permission({"sandbox_policy":{"type":"workspace-write"}}),"可写")

    def test_usage_and_peer(self):
        now=int(time.time())
        with contextlib.redirect_stdout(io.StringIO()):
            args=["Claude","5小时=8","每周=5","Fable每周=1","5小时重置=今天 18:00","每周重置=周一","Fable每周重置=周三"]
            self.assertEqual(flow.main(["用量",*args]),0)
            original=(self.tmp/"Claude用量.json").read_bytes()
            self.assertEqual(flow.usage([*args,"每周=101"]),1)
            self.assertEqual(flow.usage([*args,"每周重置=周一 29:00"]),1)
            self.assertEqual((self.tmp/"Claude用量.json").read_bytes(),original)
            self.assertEqual(flow.reset_time("今天18点"), flow.reset_time("今天 18:00"))
            self.assertEqual(flow.usage(args[:-1]),0)
            default=json.loads((self.tmp/"Claude用量.json").read_bytes())
            self.assertEqual(default["每周重置"],default["Fable每周重置"])
            self.assertEqual(flow.usage(args),0)
        t=self.command("新任务","测试")
        self.command("等你","请确认条数","选项：已确认｜继续")
        self.command("新任务","另一件")
        self.command("免审","样式")
        self.command("到","10")
        self.command("记","看到页面")
        self.command("完成","页面","条数","无")
        def collect(at):
            return current.collect([self.project],"本机",self.tmp,self.tmp/"sessions",[],at)
        local=collect(now+10)
        self.assertEqual(local["waiting"][0]["prompt"],"请确认条数")
        self.assertEqual(local["done"][0]["card"]["要你做什么"],"无")
        self.assertEqual(time.localtime(local["claudeUsage"]["Fable每周重置"]).tm_wday,2)
        self.assertTrue(collect(now+21610)["claudeUsage"]["stale"])
        self.assertFalse(collect(now+86410)["done"])
        peer={"名字":"对方","ssh主机名":"peer"}
        current.SNAPSHOT.update(local,codexUsage={"percent":10,"checked":now})
        remote=dict(local,codexUsage={"percent":14,"checked":now+2})
        with patch.object(current,"read_peer",return_value=remote):
            current.refresh_peer(peer)
        data=current.combined()
        self.assertEqual([pc["host"] for pc in data["computers"]],["本机","对方"])
        self.assertEqual(data["codexUsage"]["percent"],14)
        with self.assertLogs(), patch.object(current,"read_peer",side_effect=OSError("connection failed")):
            current.refresh_peer(peer)
        self.assertTrue(current.combined()["lastConnected"] and current.combined()["computers"][1]["stale"])
        self.assertEqual(current.combined()["offline"],"对方")
        with patch.object(current,"read_peer",return_value=remote):
            current.refresh_peer(peer)
        self.assertIsNone(current.combined()["offline"])
        self.assertFalse(current.combined()["computers"][1]["stale"])
        current.refresh_peer(None)
        self.assertEqual(len(current.combined()["computers"]),1)


class BackendFixTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.path = str(self.project)
        self.progress = self.project / flow.FILE_NAME
        wb.SCAN_INFO["projects"] = [{"name": self.project.name, "path": self.path, "count": 1}]
        self.replace(wb, "project_dirs", lambda roots: {self.path})
        files.write_json(wb.SETTINGS_FILE, {"扫描文件夹": [str(self.tmp)], "记账同步": False})

    def post(self, api, **body):
        return fake_http("POST", "/api/" + api, body)[1]

    def transcript(self, sid, rows):
        folder = wb.TRANSCRIPT_DIR / "项目"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (sid + ".jsonl")
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        return path

    def wrap(self, ask):
        return {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "mcp__wrap_up", "input": {"ask": ask} if ask else {}}]}}

    def test_latest_wrap_and_queued_user_turn(self):
        sid = "aaaaaaaa"
        rows = [self.wrap("旧问题"), self.wrap(None)]
        self.assertEqual(wb.last_ask(self.transcript(sid, rows))["ask"], "")
        rows = [self.wrap("新问题"), {"type":"attachment", "attachment":{"type":"queued_command", "prompt":" "}}]
        self.assertEqual(wb.last_ask(self.transcript(sid, rows))["ask"], "新问题")
        rows[1]["attachment"]["prompt"] = "我来确认"
        line = lambda text: {"type":"assistant", "message":{"content":[{"type":"text","text":text}]}}
        path = self.transcript(sid, [line("请确认"), *rows, line("收到")])
        self.assertEqual(wb.last_ask(path), {"ask":"", "replies":[], "text":"收到", "began":0, "wrapped":False})
        self.assertEqual([(m["who"],m["text"]) for m in wb.recent_messages(path)],
                         [("ai","请确认"), ("you","我来确认"), ("ai","收到")])

    def test_odd_session_files_do_not_break_the_list(self):
        wb.SESS_DIR.mkdir()
        self.replace(wb, "_SESS_CACHE", {"time":0, "list":[]})
        files.write_json(wb.SESS_DIR/"坏1.json", dict(sessionId="x1", pid=os.getpid(), startedAt="不是数字", statusUpdatedAt=[1], cwd=5, status="busy"))
        files.write_json(wb.SESS_DIR/"坏2.json", dict(sessionId="x2", pid=["不是编号"]))
        files.write_json(wb.SESS_DIR/"好.json", dict(sessionId="x3", pid=os.getpid(), startedAt=1000, name="好的"))
        got = {s["id"]:s for s in wb.live_sessions()}
        self.assertEqual(set(got), {"x1","x3"})
        self.assertEqual((got["x1"]["started"], got["x1"]["cwd"], got["x1"]["busySince"]), (0, "", None))

    def test_background_notice_is_not_a_user_reply_and_bad_records_are_skipped(self):
        """后台通知、定时到点也会像你插话那样排进来：它们不算你回了话，等你的问题还得摆着。长得不对的记录跳过，不报错。"""
        queued = lambda kind, mode, text: {"type":"attachment","attachment":{"type":"queued_command","commandMode":mode,
                                           "origin":{"kind":kind},"prompt":text}}
        notice = queued("task-notification", "task-notification", "<task-notification>后台跑完了</task-notification>")
        bad = [{"type":"assistant","message":"不是预期的样子"}, {"type":"user","message":None}, {"type":"attachment","attachment":"坏的"}]
        path = self.transcript("dddddddd", [self.wrap("要你定"), notice, *bad])
        self.assertEqual(wb.last_ask(path)["ask"], "要你定")
        self.assertEqual([m["who"] for m in wb.recent_messages(path)], [])
        for origin in ("scheduled", "task_notification"):
            timed = {"type":"user","turnOrigin":origin,"isMeta":origin == "scheduled","message":{"content":"（不是你发的）"}}
            self.assertEqual(wb.last_ask(self.transcript("dddddddd", [self.wrap("要你定"), timed, notice]))["ask"], "要你定")
        # 你本人中途回的话才算；旧记录没写是谁发的，按排队方式认
        for human in (queued("human", "prompt", "照做"), {"type":"attachment","attachment":{"type":"queued_command","prompt":"照做"}}):
            path = self.transcript("dddddddd", [self.wrap("要你定"), human, notice])
            self.assertEqual(wb.last_ask(path)["ask"], "")
            self.assertEqual([(m["who"],m["text"]) for m in wb.recent_messages(path)], [("you","照做")])
        odd = {"type":"assistant","message":{"content":[{"type":"tool_use","name":"x__wrap_up","input":{"ask":"问","actions":"null"}}]}}
        self.assertEqual(wb.last_ask(self.transcript("dddddddd", [odd]))["replies"], [])
        odd["message"]["content"][0]["input"] = "坏的"
        self.assertEqual(wb.last_ask(self.transcript("dddddddd", [odd]))["ask"], "")

    def test_unreadable_state_or_process_table_blocks_start_and_keeps_records(self):
        """进程表读不到、或运行记录读不出来：不启动（免得同一个程序跑两份），也不把读不出来当成空的去盖掉记录。"""
        wb.PROGRAMS["甲"] = dict(id="甲", name="甲", kind="脚本", folder=self.path, command="true")
        files.write_json(wb.STATE_FILE, {"运行中":{"乙":{"pid":5,"lstart":"x","started":1}},"上次端口":{},"上次结束":{}})
        before = wb.STATE_FILE.read_bytes()
        self.replace(wb, "listen_ports", lambda:{})
        self.replace(wb, "weekly_busy", lambda *args:{})
        self.replace(wb, "ps_snapshot", lambda:{})
        with patch.object(subprocess, "Popen") as popen:
            out = wb.start_program("甲")
        self.assertFalse(out["ok"])
        self.assertIn("先不启动", out["msg"])
        popen.assert_not_called()
        self.assertEqual(wb.STATE_FILE.read_bytes(), before)
        self.replace(wb, "ps_snapshot", lambda:{1:(0,"boot","init")})
        wb.STATE_FILE.write_text("{坏了")
        with patch.object(subprocess, "Popen") as popen:
            out = wb.start_program("甲")
        self.assertFalse(out["ok"])
        self.assertIn("先不启动", out["msg"])
        popen.assert_not_called()
        wb.compute_status()
        self.assertEqual(wb.STATE_FILE.read_text(), "{坏了")
        # 运行记录读不出来的这一轮：谁在运行都说不准，停止也不动
        self.assertTrue(wb.compute_status()["甲"]["processUnknown"])
        # 工作台这次自己启动的还活着、登记却没写上：算在运行，再点启动不会起第二份
        files.write_json(wb.STATE_FILE, {"运行中":{},"上次端口":{},"上次结束":{}})
        self.replace(wb, "POPENS", {"甲": Mock(pid=77, poll=lambda: None)})
        self.assertTrue(wb.compute_status()["甲"]["running"])
        with patch.object(subprocess, "Popen") as popen:
            out = wb.start_program("甲")
        self.assertFalse(out["ok"])
        self.assertIn("已经在运行", out["msg"])
        popen.assert_not_called()

    def test_external_match_needs_whole_file_name(self):
        """认“在别处打开的同一个程序”：文件名要整个对上，找 app.py 时 myapp.py、app.py.bak 都不算，免得停错。"""
        prog = dict(id="甲", folder=self.path, command="python3 app.py")
        procs = {7:(1,"t","python3 "+self.path+"/myapp.py"), 8:(1,"t","python3 "+self.path+"/app.py.bak")}
        procs[10] = (1,"t","python3 "+self.path+"/report.py "+self.path+"/app.py")     # 跑的是 report.py，app.py 只是它的参数
        procs[11] = (1,"t","python3 -m app.py")
        self.assertIsNone(wb.find_external(prog, procs, {}, {}, {"上次端口":{}}, 0))
        procs[9] = (1,"t","python3 "+self.path+"/app.py --port 1")
        self.assertEqual(wb.find_external(prog, procs, {}, {}, {"上次端口":{}}, 0), 9)
        folder = "/带 空格/的 文件夹"
        self.assertEqual(wb.python_runs("/x/Python.app/Contents/MacOS/Python -u -X dev "+folder+"/app.py", folder, "app.py"), "full")
        self.assertEqual(wb.python_runs("/bin/zsh -lc python3 app.py", folder, "app.py"), "name")
        self.assertEqual(wb.python_runs("python3.12 ./app.py --x", folder, "app.py"), "name")
        self.assertEqual(wb.python_runs("node app.py", folder, "app.py"), "")

    def test_turn_start_comes_from_first_record_of_the_turn(self):
        """这一轮从几点开始：看同一轮编号里最早那条。定时、后台通知起的头也算；一轮很长、开头读不到时用记住的。"""
        from datetime import datetime, timezone
        stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
        said = lambda pid, t, text, **more: {"type":"user", "promptId":pid, "timestamp":stamp(t), "message":{"content":text}, **more}
        result = lambda pid, t: {"type":"user", "promptId":pid, "timestamp":stamp(t),
                                 "message":{"content":[{"type":"tool_result","content":"好"}]}}
        human = [said("甲", 1000, "开始吧"), result("甲", 1100), result("甲", 1200)]
        self.assertEqual(wb.last_ask(self.transcript("bbbbbbbb", human))["began"], 1000)
        timed = [*human, said("乙", 2000, "（定时接续）", isMeta=True, turnOrigin="scheduled"), result("乙", 2100)]
        self.assertEqual(wb.last_ask(self.transcript("bbbbbbbb", timed))["began"], 2000)
        # 一轮很长：文件末尾那一段里只剩工具结果，开头已经读不到。先前记住过就接着用，没记住过就不报时间
        long_turn = [said("丙", 3000, "做个大活"), *[dict(result("丙", 3100 + i), 填充="长" * 9000) for i in range(100)]]
        path = self.transcript("cccccccc", long_turn[:3])
        self.assertEqual(wb.last_ask(path)["began"], 3000)
        path = self.transcript("cccccccc", long_turn)
        self.assertGreater(path.stat().st_size, 800_000)
        self.assertEqual(wb.last_ask(path)["began"], 3000)
        wb._TURN_START.clear(); wb._ASK_CACHE.clear()
        self.assertEqual(wb.last_ask(path)["began"], 0)

    def test_interactive_commands_keep_ids_and_module_dedup(self):
        sub = self.project / "整理脚本"
        sub.mkdir()
        (sub / "录入.py").write_text("from getpass import getpass\ngetpass()\n")
        (sub / "姓名.py").write_text("name = input('名字')\n")
        cases = {"终端.command": ("read -r -p '输入' v", True),
                 "填写.command": ('exec /usr/bin/python3 -I -B "整理脚本/录入.py" 填写', True),
                 "姓名.command": ("python3 整理脚本/姓名.py", True),
                 "普通.command": ("# read abc\necho read\nread line < data", False),
                 "变量.command": ('dir="$(cd "$(dirname "$0")" && pwd)"\npy=python3\nexec "$py" "$dir/整理脚本/姓名.py"', True),
                 "名单.command": ("while IFS= read -r name; do echo ok; done < names.txt", False),
                 "循环.command": ("while read name; do echo ok; done", True),
                 "文档.command": ("cat <<'HELP'\nread -r name\nHELP", False),
                 "子目录.command": ('cd "$(dirname "$0")/整理脚本" && python3 姓名.py', True),
                 "不变.sh": ("read -r v", False)}
        for name, (body, _) in cases.items():
            (self.project / name).write_text(body)
        found = []
        wb.walk(self.project, self.project, 0, found, set())
        by_name = {p["name"]:p for p in found}
        for name, (_, terminal) in cases.items():
            entry = by_name[Path(name).stem]
            self.assertEqual(entry["kind"], "终端脚本" if terminal else "脚本")
            self.assertEqual(entry["id"], wb.make_id(self.path, "/bin/bash " + wb.shlex.quote(name)))
        self.assertFalse(wb.command_needs_terminal(self.project/"不存在", self.project))
        name = "子目录.command"
        (sub/name).write_text("read answer")
        files.write_json(self.project/wb.MODULE_FILE, {"名称":"示例模块", "功能":[
            {"名称":"一次入口", "运行":"/bin/bash 整理脚本/子目录.command"}]})
        preset = wb.new_prog("固定项", self.project, "", "终端脚本", "固定", file="填写.command")
        self.replace(wb, "presets", lambda:[dict(preset, cat="常用", covers=[(self.path, by_name["填写"]["command"])])])
        wb.scan()
        self.assertNotIn(by_name["填写"]["id"], wb.PROGRAMS)
        self.assertNotIn(wb.make_id(str(sub), "/bin/bash "+wb.shlex.quote(name)), wb.PROGRAMS)
        self.assertIn("一次入口", {p["name"] for p in wb.PROGRAMS.values()})

    def test_flow_reads_each_bound_claude_chat_once(self):
        ids = ["aaaaaaaa", "bbbbbbbb", "cccccccc"]
        tasks = [dict(flow.new_task(sid), Claude对话=sid) for sid in [*ids, ids[1]]]
        history = dict(tasks[0], 状态="完成")
        flow.save(self.progress, {"当前任务":tasks[0], "待续任务":tasks[1:], "以往任务":[history],
                                 "Claude":{"对话":ids[0], "在干活":False, "时间":123}})
        for sid in ids[:2]:
            self.transcript(sid, [self.wrap(sid)])
        self.replace(wb, "live_sessions", lambda:[
            dict(id=sid, name=sid, busy=i == 0, cwd=self.path, updated=40+i, started=1)
            for i,sid in enumerate(ids[:2])])
        with patch.object(wb, "last_ask", wraps=wb.last_ask) as ask, \
                patch.object(wb, "bg_waits", return_value={"n":2, "since":3}) as bg, \
                patch.object(wb, "timer_waits", return_value=None) as timer:
            item = wb.flows_data()[0]
            self.assertEqual(ask.call_count, 2)
            bg.assert_called_once()
            self.assertEqual(timer.call_count, 2)   # 同一条对话：一次看现在有效的定时，一次看对话重开前约过、已经丢了的
        a = item["data"]["当前任务"]["_claude"]
        b, missing, duplicate = (t["_claude"] for t in item["data"]["待续任务"])
        self.assertEqual((a["busy"],a["working"],a["time"],a["ask"]), (True,False,123,ids[0]))
        self.assertEqual((b["busy"],b["working"],b["time"],b["bg"]["n"],b["ask"]), (False,False,41,2,ids[1]))
        self.assertEqual(b, duplicate)
        self.assertEqual(missing, dict(id=ids[2], name="", open=False, busy=False, working=False,
                                       time=0, ask="", text="", replies=[], bg=None, timer=None, wrapped=False, lostTimer=False))
        self.assertEqual(item["chat"]["bound"]["id"], ids[0])
        self.assertNotIn("_claude", item["data"]["以往任务"][0])
        with patch("builtins.open", side_effect=AssertionError("重复读取对话正文")):
            self.assertEqual(wb.last_ask(wb.transcript_of(ids[0]))["ask"], ids[0])

    def test_codex_flow_rows_have_own_ids_and_step_start(self):
        files.write_json(wb.SETTINGS_FILE, {"助手":"Codex", "扫描文件夹":[str(self.tmp)]})
        tasks = [dict(flow.new_task(name), Codex对话=name, 开始=10) for name in ("在办","待续","等我","空闲","历史","旧历史")]
        tasks[0]["步骤"]["2"]["开始"] = 20
        tasks[1]["步骤"]["2"].pop("开始")
        tasks[2]["状态"] = "等你"
        for t in tasks[-2:]:
            t.update(状态="完成", 结束=time.time())
        tasks[-1].pop("任务编号")
        flow.save(self.progress, {"当前任务":tasks[0],"待续任务":tasks[1:4],"以往任务":tasks[4:]})
        self.replace(flow.chat, "status", lambda sid:"idle" if sid == "空闲" else "busy")
        data = wb.now_local()
        self.assertEqual([(r["tid"],r["start"],r["kind"],r["cwd"],r["summary"]) for r in data["doing"]],
                         [(t["任务编号"], start, "流程", self.path, t["名称"]) for t,start in zip(tasks,[20,10])])
        self.assertEqual([r["tid"] for r in data["waiting"]], [tasks[2]["任务编号"]])
        self.assertEqual([r["tid"] for r in data["done"]], [tasks[4]["任务编号"],""])
        files.write_json(wb.SETTINGS_FILE, {"助手":"Claude"})
        self.replace(wb, "live_sessions", lambda:[])
        self.assertFalse(wb.now_local()["doing"])

    def test_claude_duration_uses_turn_start_and_wait_event_times(self):
        from datetime import datetime, timezone
        wb.SESS_DIR.mkdir()
        self.replace(wb, "_SESS_CACHE", {"time":0, "list":[]})
        now = int(time.time())
        for i, status in enumerate(("busy","busy","idle","idle")):
            session = dict(sessionId=str(i+1)*8, name=str(i), cwd=self.path, pid=os.getpid(),
                           status=status, startedAt=(now-900)*1000, updatedAt=now*1000)
            if i != 1:
                session["statusUpdatedAt"] = (now-100)*1000
            files.write_json(wb.SESS_DIR/f"{i}.json", session)
        def stamp(ago):
            return datetime.fromtimestamp(now-ago, timezone.utc).isoformat()
        # 在忙的那条：这一轮 100 秒前开始，状态文件里的时间中途被刷新过（20 秒前），要按 100 秒算
        files.write_json(wb.SESS_DIR/"0.json", dict(json.loads((wb.SESS_DIR/"0.json").read_text("utf-8")), statusUpdatedAt=(now-20)*1000))
        self.transcript("11111111", [
            {"type":"user", "promptId":"这一轮", "timestamp":stamp(100), "message":{"content":"开始吧"}},
            {"type":"user", "promptId":"这一轮", "timestamp":stamp(50), "message":{"content":[{"type":"tool_result","content":"好"}]}}])
        self.transcript("33333333", [{"timestamp":stamp(30), "message":{"content":[
            {"type":"tool_result","content":"Command running in background with ID: abc12345"}]}}])
        self.transcript("44444444", [{"timestamp":stamp(20), "toolUseResult":{"id":"定时","nextFireAt":(now+60)*1000}}])
        rows = {r["name"]:r for r in wb.now_local()["doing"]}
        self.assertEqual([rows[str(i)].get("start") for i in range(4)], [now-100, None, now-30, now-20])
        self.assertEqual((rows["2"]["note"],rows["3"]["note"]), ("后台等待结果","已设定时唤醒"))

    def test_peer_reply_schedules_two_fresh_reads_and_returns(self):
        peer = {"ssh主机名":"示例", "名字":"对方"}
        self.replace(wb, "get_settings", lambda:{"另一台":peer})
        self.replace(wb, "open_peer", lambda:PeerProxyTests.opened)
        self.replace(wb, "peer_call", lambda *args:{"ok":False,"accepted":1})
        with patch.object(threading, "Timer") as timer:
            wb.peer_proxy({"action":"reply","text":"同意"})
            calls = timer.call_args_list
            self.assertEqual([c.args for c in calls], [(0,current.refresh_peer),(3,current.refresh_peer)])
            self.assertTrue(all(c.kwargs == {"args":(peer,), "kwargs":{"fresh":True}} for c in calls))
            self.assertEqual(timer.return_value.start.call_count, 2)
        result = {"host":"示例", "doing":[], "done":[], "waiting":[]}
        with patch.object(subprocess, "run", return_value=Mock(stdout=json.dumps(result))) as run:
            current.read_peer({"ssh主机名":"test-peer"}, fresh=True)
            self.assertIn("WORKBENCH_FRESH_NOW=1 /bin/bash 启动器.sh --现在", run.call_args.args[0][-1])
        files.write_json(self.tmp/"现在快照.json", dict(result, checked=time.time()))
        with patch.dict(os.environ, {"WORKBENCH_FRESH_NOW":"1"}), patch.object(wb,"now_local",return_value={"新":1}):
            self.assertEqual(wb.readonly_now(), {"新":1})

    def test_reference_title_in_dispatch(self):
        path = self.project/"有 空格.md"
        path.write_text("# 核实三处按钮\n")
        for ref in (path.name, str(path)):
            for verb in ("按", "照", "依"):
                for noun in ("里面", "它", "任务单"):
                    msg = f"先读 规则.md 并照做。然后读 「{ref}」，{verb}{noun}写的做，写出结果。"
                    self.assertEqual(current.task_summary(msg,self.path), "核实三处按钮")

    def test_open_failures_report_error_or_timeout(self):
        (self.project/flow.NOTES_NAME).touch()
        wb.PROGRAMS["示例"] = dict(kind="终端脚本", folder=self.path, file="启动.command",
                                  links=[["说明",str(self.project/flow.NOTES_NAME)]])
        wb.MODULES.append(dict(id="模块",root=self.path,items=[dict(key="目录",type="folder",path=self.path)]))
        for route, payload in [("flowopen",dict(path=self.path,which="notes")), ("start",dict(id="示例")),
                               ("openlink",dict(id="示例",which=0)), ("openfolder",dict(id="示例")),
                               ("module-action",dict(module="模块",key="目录",action="open"))]:
            with patch.object(subprocess, "run", return_value=Mock(returncode=2,stderr="打不开")) as run:
                out = self.post(route, **payload)
                self.assertFalse(out["ok"])
                self.assertTrue(out["msg"])
                self.assertNotIn("打不开", out["msg"])     # 系统的原话只进日志，给人看的是大白话
                self.assertGreater(run.call_args.kwargs["timeout"], 0)
                run.side_effect = subprocess.TimeoutExpired("open", 10)
                out = self.post(route, **payload)
                self.assertFalse(out["ok"])
                self.assertIn("10 秒", out["msg"])

    def test_stop_verifies_descendants_after_kill(self):
        before = {1:(0,"boot","init"), 22:(1,"one","parent"), 23:(22,"two","child")}
        self.replace(wb, "compute_status", lambda:{"模拟":{"running":True,"pid":22,"external":True}})
        self.replace(time, "sleep", lambda n:None)
        self.replace(os, "kill", Mock())
        self.replace(wb.runtime, "log_pipe", lambda path:Mock(stdin=io.BytesIO()))
        for final, expected in [({1:before[1]}, True), ({1:before[1],23:before[23]},False), ({},False)]:
            seq = iter([before]*51)
            self.replace(wb, "ps_snapshot", lambda:next(seq,final))
            out = wb.stop_program("模拟")
            self.assertEqual(out["ok"], expected)
            self.assertIn(((23,wb.signal.SIGKILL),{}), os.kill.call_args_list)
            os.kill.reset_mock()
        # 动手前进程表这一下读不到：如实说看不出，不说“自己结束了”
        self.replace(wb, "ps_snapshot", lambda:{})
        out = wb.stop_program("模拟")
        self.assertFalse(out["ok"])
        self.assertIn("没有动它", out["msg"])
        os.kill.assert_not_called()
        # 编号还在、启动时刻却不是刚才认的那个（别的程序顶了这个编号）：不动它
        self.replace(wb, "compute_status", lambda:{"模拟":{"running":True,"pid":22,"external":True,"lstart":"别的时刻"}})
        self.replace(wb, "ps_snapshot", lambda:before)
        out = wb.stop_program("模拟")
        self.assertTrue(out["ok"])
        self.assertIn("自己结束", out["msg"])
        os.kill.assert_not_called()
        # 工作台自己启动的：原来那几个都没了，但同一组里还有后来才生出来的，不能说已停止
        self.replace(wb, "compute_status", lambda:{"模拟":{"running":True,"pid":22,"lstart":"one"}})
        gone = {1:before[1]}
        seq = iter([before]); self.replace(wb, "ps_snapshot", lambda:next(seq,gone))
        self.replace(os, "killpg", Mock())
        self.assertFalse(wb.stop_program("模拟")["ok"])
        def group_empty(pid, sig):
            if sig == 0:
                raise ProcessLookupError
        seq = iter([before]); self.replace(wb, "ps_snapshot", lambda:next(seq,gone))
        self.replace(os, "killpg", Mock(side_effect=group_empty))
        self.assertTrue(wb.stop_program("模拟")["ok"])

    def test_status_merges_concurrent_registrations(self):
        def prog(key):
            return dict(id=key, name=key, kind="脚本", folder=self.path, command="")
        wb.PROGRAMS.update({k:prog(k) for k in ("旧","换代","新")})
        initial = wb.get_state()
        record = {"pid":11,"lstart":"旧启动","started":1}
        initial["运行中"].update({"旧":record,"换代":record})
        files.write_json(wb.STATE_FILE, initial)
        def during_scan():
            with wb.LOCK:
                latest = wb.get_state()
                for key in ("换代","新"):
                    latest["运行中"][key] = dict(record, pid=22)
                wb.save_json(wb.STATE_FILE, latest)
            return {1:(0,"boot","init")}
        self.replace(wb, "ps_snapshot", during_scan)
        self.replace(wb, "listen_ports", lambda:{})
        self.replace(wb, "weekly_busy", lambda *args:{})
        wb.compute_status()
        state = wb.get_state()
        self.assertEqual(state["运行中"], {k:dict(record,pid=22) for k in ("换代","新")})
        self.assertEqual(set(state["上次结束"]), {"旧"})

    def test_invalid_settings_paths_leave_settings_untouched(self):
        before = wb.SETTINGS_FILE.read_bytes()
        self.assertIn("没有「缺页.html」", self.post("add",folder=self.path,file="缺页.html")["msg"])
        for word in ("备份","改前","试跑","旧版","已下线_"):
            folder = self.project/word
            folder.mkdir()
            self.assertIn("加不上",self.post("add",folder=str(folder),kind="文件夹")["msg"])
        self.assertIn("找不到这个文件夹",self.post("roots",roots=[self.path,str(self.tmp/"缺目录")])["msg"])
        self.assertEqual(wb.SETTINGS_FILE.read_bytes(), before)
        (self.project/"资料.html").touch()
        self.assertTrue(self.post("add",folder=self.path,file="资料.html")["ok"])

    def test_module_owns_member_and_category(self):
        files.write_json(self.project/wb.MODULE_FILE, {"名称":"报表", "功能":[{"名称":"凭据","文件夹":"."}]})
        wb.scan()
        member = next(p for p in wb.PROGRAMS.values() if p.get("moduleId"))
        before = wb.SETTINGS_FILE.read_bytes()
        for route, payload in [("setcat",dict(id=member["id"],cat="散项")),
                               ("catrename",dict(old="报表",new="散项")), ("catdelete",dict(name="报表"))]:
            out = self.post(route,**payload)
            self.assertFalse(out["ok"])
            self.assertIn("「报表」这一组",out["msg"])
        self.assertEqual(wb.SETTINGS_FILE.read_bytes(), before)

    def test_incomplete_flow_can_be_retried_without_overwrite(self):
        """给项目加流程：已有的文件一律不动；建到一半失败可以再点；D 盘那种不支持硬链接的磁盘也能建。"""
        notes = self.project/flow.NOTES_NAME
        with patch.object(flow,"create_only",side_effect=OSError("磁盘写不进")):
            self.assertFalse(self.post("flowinit",path=self.path)["ok"])
        self.assertFalse(self.progress.exists())
        self.assertFalse(notes.exists())
        flow.save(self.progress, {"当前任务":flow.new_task("保留")})
        before = self.progress.read_bytes()
        self.assertTrue(wb.flows_data()[0]["needsFlowInit"])
        with patch.object(os,"link",side_effect=OSError("这种磁盘不支持硬链接")):
            self.assertTrue(self.post("flowinit",path=self.path)["ok"])
        self.assertIn("项目进度", notes.read_text())
        self.assertEqual(self.progress.read_bytes(), before)
        self.assertFalse(wb.flows_data()[0]["needsFlowInit"])
        # 说明是空的：可能正有人在写，保留原样，不替它填
        notes.write_text("")
        self.assertTrue(self.post("flowinit",path=self.path)["ok"])
        self.assertEqual(notes.read_text(),"")
        notes.write_text("我的说明")
        self.assertTrue(self.post("flowinit",path=self.path)["ok"])
        self.assertEqual(notes.read_text(),"我的说明")
        # 建文件的那一刻别人刚好建好了（说明、进度都一样）：留别人的
        notes.unlink()
        self.progress.unlink()
        real_open = os.open
        def someone_else_first(path, flags, mode=0o777, **kw):
            if flags & os.O_EXCL and Path(path) in (notes, self.progress):
                Path(path).write_text("别人刚写的")
            return real_open(path, flags, mode, **kw)
        with patch.object(os,"open",side_effect=someone_else_first):
            self.assertTrue(self.post("flowinit",path=self.path)["ok"])
        self.assertEqual((notes.read_text(), self.progress.read_text()), ("别人刚写的","别人刚写的"))
        # 进度文件是指到别处的链接、那个位置现在连不上：不拿一份空进度把它换掉
        self.progress.unlink()
        self.progress.symlink_to(self.tmp/"没连上的磁盘"/"流程进度.json")
        self.assertFalse(self.post("flowinit",path=self.path)["ok"])
        self.assertTrue(self.progress.is_symlink())

    def test_odd_records_skip_only_themselves(self):
        """对话状态文件编号太大、时间是无穷大，运行记录里一栏是 null 或一条长得不对：只跳过它，整页照常。"""
        wb.SESS_DIR.mkdir()
        self.replace(wb, "_SESS_CACHE", {"time":0, "list":[]})
        files.write_json(wb.SESS_DIR/"大.json", dict(sessionId="x1", pid=2147483648))
        files.write_json(wb.SESS_DIR/"字.json", dict(sessionId="x2", pid=str(os.getpid())))
        (wb.SESS_DIR/"无穷.json").write_text('{"sessionId":"x3","pid":%d,"startedAt":Infinity}' % os.getpid())
        files.write_json(wb.SESS_DIR/"好.json", dict(sessionId="x4", pid=os.getpid(), startedAt=1000))
        got = {s["id"]:s for s in wb.live_sessions()}
        self.assertEqual(set(got), {"x3","x4"})
        self.assertEqual(got["x3"]["started"], 0)
        json.dumps(got, allow_nan=False)
        wb.PROGRAMS["甲"] = dict(id="甲", name="甲", kind="脚本", folder=self.path, command="true")
        self.replace(wb, "listen_ports", lambda:{})
        self.replace(wb, "weekly_busy", lambda *args:{})
        self.replace(wb, "ps_snapshot", lambda:{1:(0,"boot","init")})
        files.write_json(wb.STATE_FILE, {"运行中":None,"上次端口":{},"上次结束":{}})
        self.assertEqual(wb.get_state()["运行中"], {})
        with self.assertRaises(ValueError):
            wb.get_state(strict=True)
        self.assertTrue(wb.compute_status()["甲"]["processUnknown"])
        files.write_json(wb.STATE_FILE, {"运行中":{"甲":[1],"乙":{"pid":"5"}},"上次端口":{"甲":["x"]},"上次结束":{"甲":3}})
        self.assertEqual(wb.get_state(strict=True), {"运行中":{},"上次端口":{},"上次结束":{}})
        self.assertFalse(wb.compute_status()["甲"]["running"])

    def test_start_registers_later_when_record_cannot_be_written(self):
        """启动后登记时运行记录写不上：先记在手边，能写时补上，重开工作台后也认得出它在运行。"""
        from unittest.mock import MagicMock
        wb.PROGRAMS["甲"] = dict(id="甲", name="甲", kind="脚本", folder=self.path, command="sleep 30")
        files.write_json(wb.STATE_FILE, {"运行中":{},"上次端口":{},"上次结束":{}})
        self.replace(wb, "listen_ports", lambda:{})
        self.replace(wb, "weekly_busy", lambda *args:{})
        self.replace(wb, "POPENS", {})
        self.replace(wb, "PENDING_RUNS", {})
        self.replace(wb, "ps_snapshot", lambda:{1:(0,"boot","init"), 4321:(1,"开始时刻","zsh")})
        proc = Mock(pid=4321, poll=lambda: None)
        with patch.object(subprocess, "Popen", return_value=proc), patch.object(wb.runtime, "log_pipe", return_value=MagicMock()), \
                patch.object(wb, "save_json", side_effect=OSError("写不进")):
            out = wb.start_program("甲")
        self.assertTrue(out["ok"])
        self.assertEqual(wb.PENDING_RUNS["甲"]["pid"], 4321)
        self.assertTrue(wb.compute_status()["甲"]["running"])
        rec = wb.get_state()["运行中"]["甲"]
        self.assertEqual((rec["pid"], rec["lstart"]), (4321, "开始时刻"))
        self.assertEqual(wb.PENDING_RUNS, {})
        self.replace(wb, "POPENS", {})      # 像重开了工作台：只剩运行记录
        self.assertTrue(wb.compute_status()["甲"]["running"])

    def test_external_streamlit_and_other_folder_paths(self):
        """外部用别的端口启动的网页程序也认得出（不再启动第二份）；写着别的文件夹完整位置的同名脚本不认。"""
        folder = self.path
        for cmd in ("/usr/bin/python3 -m streamlit run app.py --server.port 8502",
                    "/opt/py/bin/python3.12 /opt/py/bin/streamlit run app.py",
                    "python3 -u -m streamlit run --server.port 8502 app.py",
                    "python3 -m streamlit run --server.port=8502 app.py",
                    "python3 " + folder + "/子目录/app.py"):
            self.assertEqual(wb.python_runs(cmd, folder, "app.py"), "name", cmd)
        self.assertEqual(wb.python_runs("python3 -m streamlit run " + folder + "/app.py", folder, "app.py"), "full")
        for cmd in ("python3 -m http.server app.py", "python3 -m streamlit hello app.py", "python3 /q/app.py",
                    "python3 -c app.py"):
            self.assertEqual(wb.python_runs(cmd, folder, "app.py"), "", cmd)
        prog = dict(id="网", folder=folder, command="python3 -m streamlit run app.py --server.headless true")
        procs = {20:(1,"t","/usr/bin/python3 -m streamlit run app.py --server.port 8502"), 21:(1,"t","python3 /q/app.py")}
        self.replace(wb, "proc_cwd", lambda pid, cache: folder)
        self.assertEqual(wb.find_external(prog, procs, {}, {}, {"上次端口":{}}, 0), 20)
        del procs[20]
        self.assertIsNone(wb.find_external(prog, procs, {}, {}, {"上次端口":{}}, 0))

    def test_peer_reply_accepted_even_if_quick_reread_cannot_start(self):
        """另一台的 Codex 已经收下：马上重读那一下起不来，也照实说已发出，不让人以为要重发。"""
        peer = {"ssh主机名":"示例", "名字":"对方"}
        self.replace(wb, "get_settings", lambda:{"另一台":peer})
        self.replace(wb, "open_peer", lambda:PeerProxyTests.opened)
        self.replace(wb, "peer_call", lambda *args:{"ok":True,"accepted":1,"msg":"回复已排队。"})
        with patch.object(threading, "Timer", side_effect=RuntimeError("can't start new thread")):
            out = wb.peer_proxy({"action":"reply","text":"同意"})
        self.assertEqual((out["ok"], out["accepted"]), (True, 1))

    def test_half_written_new_file_is_removed_so_retry_works(self):
        """新建的进度文件写到一半失败（比如磁盘满了）：删掉半截，再加一次流程能建好，不会误报已经加好。"""
        notes = self.project/flow.NOTES_NAME
        for path in (self.progress, notes):
            if path.exists():
                path.unlink()
        with patch.object(os, "fsync", side_effect=OSError(28, "磁盘满了")):
            self.assertFalse(self.post("flowinit", path=self.path)["ok"])
        self.assertFalse(self.progress.exists())
        self.assertFalse(notes.exists())
        self.assertTrue(self.post("flowinit", path=self.path)["ok"])
        self.assertIn("当前任务", json.loads(self.progress.read_text()))
        self.assertIn("项目进度", notes.read_text())

    def test_missing_usage_reset_serializes_as_null(self):
        row = {"type":"event_msg","timestamp":time.time(),"payload":{
            "type":"token_count","rate_limits":{"secondary":{"used_percent":17}}}}
        path = self.transcript("aaaaaaaa",[row])
        usage = current.parse_session(path, path.stat())[2]
        self.assertIsNone(usage["reset"])
        self.assertEqual(usage["percent"],17)
        legacy = current.snapshot_defaults({"doing":[{"kind":"流程"}], "done":[{"kind":"流程"}], "waiting":[],
                                            "codexUsage":{"percent":17,"reset":0}})
        self.assertIsNone(legacy["codexUsage"]["reset"])
        self.assertEqual([legacy[k][0]["tid"] for k in ("doing","done")], ["",""])



class LiveConversationTests(IsolatedCase):
    """从真实处理函数走到独立的假程序。临时目录里没有任何 Codex 登录资料。"""
    def setUp(self):
        super().setUp()
        self.use_ai("Codex")
        files.write_json(wb.SETTINGS_FILE, {"助手":"Codex"})
        self.tid = str(uuid.uuid4())
        self.path = flow.chat.HOME/"sessions"/"rollout.jsonl"
        self.path.parent.mkdir(parents=True)
        self.path.touch()
        self.project_file = self.project/flow.FILE_NAME
        self.task = dict(flow.new_task("核对"), Codex对话=self.tid, 状态="等你", 提醒="可以开始吗")
        flow.save(self.project_file, {"当前任务":self.task})
        self.replace(wb,"SCAN_INFO",{"projects":[{"path":str(self.project),"name":"样例"}]})
        self.row = dict(id=self.tid, archived=0, cwd=str(self.project), rollout_path=str(self.path))
        self.replace(flow.chat,"thread",lambda tid:self.row if tid==self.tid else None)
        self.target = dict(path=str(self.project),tid=self.task["任务编号"])
        self.bound = dict(self.target,binding=wb.replies.binding(self.tid))
        self.request_id = str(uuid.uuid4())
        self.receipt = str(uuid.uuid5(uuid.NAMESPACE_URL,'local-workbench/reply/'+self.request_id))
        self.text = " 原样回复\n末尾有空格 "
        self.server = self.tmp/"假接收程序"
        self.server.write_text('''#!/usr/bin/python3
import json, sys, os
from pathlib import Path
base = Path(__file__).parent
assert not any(k.startswith('CODEX_') for k in os.environ)
assert sys.argv[1:]==['app-server','--listen','stdio://','-c','sandbox_mode="read-only"']
def read(name, default):
    path=base/name
    return json.loads(path.read_bytes()) if path.exists() else default
for line in sys.stdin:
    req=json.loads(line)
    m=req['method']
    with (base/'调用').open('a') as f:
        print(m,file=f)
    if m=='initialized':
        continue
    p=req.get('params',{})
    items=read('队列',[])
    flag=read('情形','')
    if m=='initialize':
        result={}
    elif m=='thread/queue/add':
        rid=p['clientUserMessageId']
        saved=read('随手回复.json',{}).get(rid)
        if not saved:
            records=read('项目/流程进度.json',{})['当前任务']['工作台回复']
            saved=next(x for x in records.values() if x.get('id')==rid)
        assert saved['state']=='pending' and saved['text']==p['input'][0]['text']
        assert saved['session']==p['threadId']
        if flag=='拒绝':
            print(json.dumps({'id':req['id'],'error':{'code':1}}),flush=True)
            continue
        item=dict(id='排队-'+rid,clientUserMessageId=rid,input=p['input'])
        items.append(item)
        (base/'队列').write_text(json.dumps(items))
        if flag=='收下后断线':
            sys.exit(0)
        result={'queuedSubmission':item}
    elif m=='thread/queue/list':
        result={'data':items,'nextCursor':None} if p.get('cursor')=='第二页' else {'data':[],'nextCursor':'第二页'}
    elif m=='thread/queue/delete':
        kept=[i for i in items if i['id']!=p['queuedSubmissionId']]
        (base/'队列').write_text(json.dumps(kept))
        result={'deleted':len(kept)<len(items)}
    else:
        raise AssertionError(m)
    print(json.dumps({'id':req['id'],'result':result}),flush=True)
''')
        self.server.chmod(0o700)
        self.replace(flow.chat,"CLI",self.server)
        opener=self.tmp/"假打开程序"
        opener.write_text("#!/usr/bin/python3\nfrom pathlib import Path\nimport sys,json\nwith Path(__file__).with_name('打开').open('a') as f: print(json.dumps(sys.argv[1:]),file=f)\n")
        opener.chmod(0o700)
        self.replace(wb.replies,"OPEN",str(opener))
        self.replace(wb,"refresh_local_snapshot",Mock())
        self.replace(transport,"GUARD_POLICY",self.tmp/"无代理策略")

    def emit(self, kind, **values):
        raw = json.dumps(dict(type='event_msg',timestamp='2026-12-05T01:02:03Z',
                         payload=dict(type=kind,**values)),ensure_ascii=False).encode()+b'\n'
        with self.path.open('ab') as f:
            f.write(raw)

    def message(self, name, text, turn='轮', **extra):
        self.emit('item_completed',thread_id=self.tid,turn_id=turn,completed_at_ms=1234567890000,
                  item=dict(type=name,content=[dict(type='Text' if name=='AgentMessage' else 'text',text=text)],**extra))

    def post(self, action, **body):
        return fake_http("POST","/api/chat-"+action,body)[1]

    def send(self, **changes):
        return self.post("send",**dict(dict(target=self.bound,text=self.text,requestId=self.request_id),**changes))

    def calls(self):
        path=self.tmp/"调用"
        return path.read_text().splitlines() if path.exists() else []

    def opened(self):
        path=self.tmp/"打开"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def live(self, **args):
        return self.post("live",target=self.target,**args)

    def maintain(self):
        wb.replies.maintain({str(self.project)})

    def test_messages_phases_pages_and_append_across_partial_long_line(self):
        for n in range(13):
            self.emit('user_message',message=str(n))
        self.emit('agent_message',message='旧答复')
        self.emit('task_started',turn_id='轮',started_at=100)
        self.message('AgentMessage','中间',phase='commentary')
        first=self.live()
        early=self.live(before=first['before'])
        self.assertEqual([x['text'] for x in early['messages']+first['messages']],
                         [str(n) for n in range(13)]+['旧答复','中间'])
        self.assertEqual((first['status'],first['started']),('inProgress',100))
        self.assertEqual((first['messages'][-1]['phase'],first['messages'][-1]['time']),('commentary',1234567890))
        # 工具的长行尚未写完时，反复读取都不能吃掉半行。
        large=json.dumps(dict(type='event_msg',payload=dict(type='item_completed',thread_id=self.tid,
                         turn_id='轮',item=dict(type='CommandExecution',aggregated_output='x'*(4*1024*1024))))).encode()
        with self.path.open('ab') as f:
            f.write(large[:-1])
        halfway=self.live(after=first['after'])
        self.assertEqual((halfway['after'],halfway['messages']),(first['after'],[]))
        with self.path.open('ab') as f:
            f.write(large[-1:]+b'\n')
        self.message('UserMessage',self.text,client_id=self.receipt)
        self.message('AgentMessage','最后回答',phase='final_answer')
        self.emit('task_complete',turn_id='轮',completed_at=200)
        new=self.live(after=halfway['after'])
        self.assertEqual(new['status'],'completed')
        self.assertEqual([(m['role'],m['text']) for m in new['messages']],[('你',self.text),('Codex','最后回答')])
        self.assertEqual((new['messages'][0]['client'],new['messages'][1]['phase']),(self.receipt,'final_answer'))
        self.assertLess(len(json.dumps(new)),4000)
        self.assertEqual(self.live(after=new['after'])['messages'],[])
        self.emit('task_started',turn_id='二',started_at=300)
        self.emit('item_completed',turn_id='二',item=dict(type='McpToolCall',result="不得显示"))
        self.assertIn('已动手 1 次',self.live()['activity'])
        self.emit('turn_aborted',turn_id='二',completed_at=400)
        self.assertEqual(self.live()['status'],'interrupted')

    def test_bounded_first_read_and_giant_partial_message(self):
        # 缩小窗口，使一行横跨几个窗口。首次不回头扫描，翻页不会卡在同一位置。
        self.replace(flow.chat,"WINDOW",400)
        self.emit('user_message',message='早')
        start=self.path.stat().st_size
        with self.path.open('ab') as f:
            f.write(json.dumps(dict(type='event_msg',payload=dict(type='agent_message',message='x'*4000))).encode())
        page=self.live()
        self.assertGreater(page['after'], start)
        self.assertEqual(page['messages'],[])
        with self.path.open('ab') as f:
            f.write(b'\n')
        new=self.live(after=page['after'])
        self.assertEqual([x['text'] for x in new['messages']],['x'*4000])
        latest=self.live()
        earlier=self.live(before=latest['before'])
        self.assertIn('x'*4000,[m['text'] for m in earlier['messages']])

    def test_record_ids_unknown_results_wake_and_finish(self):
        self.emit('task_started',turn_id='旧轮',started_at=10)
        files.write_json(self.tmp/"情形",'收下后断线')
        with patch.dict(os.environ,{'CODEX_TEST_UNRELATED':'不能继承'}):
            self.assertEqual(self.send()['state'],'unknown')
        self.assertFalse(self.opened())
        self.assertEqual(self.send()['state'],'unknown')
        self.maintain()
        self.assertEqual(self.live()['receipts'][0]['state'],'queued')
        self.assertIn('thread/queue/list',self.calls())
        self.assertEqual(self.calls().count('thread/queue/add'),1)
        self.message('UserMessage',self.text,turn='甲',client_id='别的编号')
        self.emit('task_complete',turn_id='甲')
        self.assertEqual(self.live()['receipts'][0]['state'],'queued')
        self.message('UserMessage',self.text,turn='乙',client_id=self.receipt)
        self.emit('task_complete',turn_id='甲')
        self.assertEqual(self.live()['receipts'][0]['state'],'sent')
        self.maintain()
        self.assertEqual(wb.replies.load_notes()[self.receipt]['turn'],'乙')
        self.emit('task_complete',turn_id='乙')
        self.maintain()
        self.assertEqual(self.live()['receipts'][0]['state'],'answered')
        self.assertEqual(self.send()['state'],'answered')
        self.assertEqual(self.calls().count('thread/queue/add'),1)
        self.assertNotIn('thread/resume',self.calls())

    def test_wake_interval_cap_and_owner_lock(self):
        self.replace(flow.chat,"held_by_writer",lambda tid:True)
        now=time.time()
        with patch.object(time,"time",return_value=now):
            self.assertTrue(self.send()['ok'])
        self.assertFalse(self.opened())
        self.replace(flow.chat,"held_by_writer",lambda tid:False)
        for seconds in (2,10,31,32,61,100,180,300):
            with patch.object(time,"time",return_value=now+seconds):
                self.maintain()
        self.assertEqual(self.opened(),[['-g','codex://threads/'+self.tid]]*wb.replies.WAKE_LIMIT)
        self.assertEqual(self.calls().count('thread/queue/add'),1)

    def test_task_queue_cancel_and_delivery_race(self):
        form=wb.replies.forms(str(self.project),self.task)[0]
        packet=dict(targets=[form['target']],text=self.text)
        first=self.post('reply',**packet)
        receipt=first['receipts'][0]
        self.assertTrue(first['ok'])
        self.assertFalse(self.post('reply',**packet)['ok'])
        self.assertEqual(self.opened(),[['-g','codex://threads/'+self.tid]])
        # 旁边另一条排着的回复不受撤回影响。
        self.send()
        out=self.post('cancel',target=self.bound,receipt=receipt)
        self.assertEqual((out['ok'],out['state']),(True,'cancelled'))
        self.assertEqual([r['clientUserMessageId'] for r in json.loads((self.tmp/'队列').read_bytes())],[self.receipt])
        second=self.post('reply',**packet)
        self.assertTrue(second['ok'])
        self.assertNotEqual(receipt,second['receipts'][0])
        self.message('UserMessage',self.text,client_id=second['receipts'][0])
        result=self.post('cancel',target=self.bound,receipt=second['receipts'][0])
        self.assertFalse(result['ok'])
        self.assertIn('已经开始处理',result['msg'])
        self.emit('task_complete',turn_id='轮')
        self.maintain()
        record=flow.load(self.project_file)['当前任务']
        self.assertEqual(record['工作台回复']['回执/'+second['receipts'][0]]['state'],'answered')
        self.assertEqual(record['工作台回复']['回执/'+receipt]['state'],'cancelled')
        self.assertEqual(sum(line[1]=='你在工作台回复：'+self.text
                             for step in record['步骤'].values() for line in step['记录']),1)

    def test_rejection_is_retryable_but_same_receipt_never_added_twice(self):
        files.write_json(self.tmp/'情形','拒绝')
        first=self.send()
        self.assertEqual(first['state'],'failed')
        self.assertFalse(self.send()['ok'])
        self.assertFalse(self.send(text='换一句')['ok'])
        files.write_json(self.tmp/'情形','恢复')
        self.assertTrue(self.send(requestId=str(uuid.uuid4()))['ok'])
        self.assertEqual(self.calls().count('thread/queue/add'),2)

    def test_concurrent_calls_with_same_receipt(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(2) as pool:
            results=list(pool.map(lambda _:self.send(),range(2)))
        self.assertTrue(all(r['ok'] for r in results))
        self.assertEqual(self.calls().count('thread/queue/add'),1)
        self.assertEqual(len(self.opened()),1)

    def test_resolve_only_project_task_or_latest_snapshot(self):
        other=self.tmp/'乙项目'
        other.mkdir()
        flow.save(other/flow.FILE_NAME,{'当前任务':flow.new_task('同名')})
        wb.SCAN_INFO['projects'].append({'path':str(other),'name':'另一个项目'})
        for bad in (dict(threadId=self.tid),dict(session=self.tid),dict(self.bound,id=self.tid),
                    dict(self.bound,path=str(other)),dict(row=self.tid),dict(row='旧快照')):
            self.assertFalse(self.send(target=bad)['ok'])
            self.assertFalse(self.post('live',target=bad)['ok'])
        self.assertFalse(self.post('live',target=self.target,threadId=self.tid)['ok'])
        self.assertFalse(self.calls())
        target={'row':'本次快照的条目'}
        current.SNAPSHOT.update(doing=[dict(kind='Codex',sid=self.tid,chatTarget=target)])
        self.assertTrue(self.post('live',target=target)['ok'])
        self.assertTrue(self.send(target=dict(target,binding=self.bound['binding']))['ok'])
        current.SNAPSHOT.clear()
        self.assertFalse(self.post('cancel',target=dict(target,binding=self.bound['binding']),receipt=self.receipt)['ok'])

    def test_archived_missing_unverified_and_rebound_targets(self):
        self.row['archived']=1
        self.assertIn('归档',self.send()['msg'])
        self.row['archived']=0
        for changes, why in ((dict(对话归属待核=True),'认不准'),(dict(Codex对话=None),'还没认出'),
                             (dict(Codex对话=str(uuid.uuid4())),'换了对话')):
            flow.save(self.project_file,{'当前任务':dict(self.task,**changes)})
            self.assertIn(why,self.send()['msg'])
        missing=flow.load(self.project_file)['当前任务']['Codex对话']
        self.assertIn('找不到',self.send(target=dict(self.target,binding=wb.replies.binding(missing)))['msg'])
        self.assertFalse(self.calls())

    def test_unreadable_databases_degrade_and_binding_uses_rollout(self):
        def unavailable(name):
            raise sqlite3.OperationalError('unable to open database file')
        self.replace(flow.chat,'database',unavailable)
        self.emit('task_started',turn_id='一',started_at=10)
        self.assertEqual(self.live()['status'],'inProgress')
        self.assertTrue(self.send()['ok'])
        self.message('UserMessage',self.text,client_id=self.receipt)
        self.maintain()
        self.assertEqual(self.live()['receipts'][0]['state'],'sent')
        self.replace(flow.chat,'thread',unavailable)
        self.assertEqual((self.live()['status'],self.live()['canSend']),('unknown',False))
        self.assertIn('确认不了',self.send()['msg'])
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        db.execute('create table threads(id,cwd,rollout_path,created_at,updated_at)')
        db.execute('insert into threads values(?,?,?,?,?)',(self.tid,str(self.project),str(self.path),1,100))
        self.replace(flow.chat,'database',lambda name:contextlib.nullcontext(db) if name==flow.chat.STATE else unavailable(name))
        args=['新任务','甲']
        self.emit('item_completed',thread_id=self.tid,started_at_ms=99000,completed_at_ms=100000,
                  item=dict(type='CommandExecution',cwd=self.project.as_uri(),exit_code=0,
                            command=['/bin/zsh','-lc',shlex.join(['python3',str(SOURCE/'流程.py')]+args)]))
        self.assertEqual(flow.chat.trace_match(self.project,args,100),self.tid)
        self.assertIsNone(flow.chat.trace_match(self.project,['新任务','乙'],100))

    def test_three_peer_actions_and_origin_host_token(self):
        with patch.object(wb,'open_peer',return_value=PeerProxyTests.opened), \
             patch.object(wb,'peer_call',side_effect=lambda port,m,path,body,expected:fake_http(m,path,body)[1]):
            for action, body in [('live',dict(target=self.target)),('send',dict(target=self.bound,text=self.text,requestId=self.request_id)),
                                 ('cancel',dict(target=self.bound,receipt=self.receipt))]:
                req=dict(action=action,**body)
                for path,packet in [('/api/peer',req),('/api/chat-'+action,body)]:
                    for bad in ({'X-Token':'错'},{'Host':'其他站点'},{'Origin':'http://其他站点'}):
                        self.assertEqual(fake_http('POST',path,packet,headers=bad)[0],403)
                self.assertTrue(fake_http('POST','/api/peer',req)[1]['ok'])
        self.assertEqual(self.live()['receipts'][0]['state'],'cancelled')



    def run_live_panel(self, checks, setup=''):
        """运行页面里的实际事件处理函数。替身只提供浏览器节点和接口回包。"""
        js=wb.PAGE_FILE.read_text().split('<script>')[1].split('</script>')[0]
        js=js[:js.index('// ------------------------------------------------------------ 开始\n')]
        harness=r"""
const assert=require('node:assert/strict');
const listeners={}, elements=new Map();
const node=()=>({dataset:{},innerHTML:'',textContent:'',value:'',hidden:false,disabled:false,
  scrollTop:0,clientHeight:180,scrollHeight:800,contains:()=>false,closest:()=>null,
  querySelectorAll:()=>[],querySelector:()=>null,addEventListener(){},
  classList:{contains:()=>true,add(){},remove(){},toggle(){}}});
global.document={documentElement:node(),activeElement:node(),hidden:false,
  addEventListener:(k,f)=>{listeners[k]=f},querySelectorAll:()=>[],
  getElementById:k=>{if(!elements.has(k))elements.set(k,node());return elements.get(k)}};
global.matchMedia=()=>({matches:false});
global.location={port:'8765',hostname:'localhost'};global.window={addEventListener(){}};
const fields=new Map(), field=k=>{if(!fields.has(k))fields.set(k,node());return fields.get(k)};
const root=node(), box=document.getElementById('nowPane'), input=node(), button=node(), log=field('.msgs');
root.querySelector=field; field('[data-compose]').querySelector=()=>button;
box.querySelector=k=>k==='.np-live'?root:k==='.np-live .msgs'?log:null;
box.querySelectorAll=k=>k==='.np-text'?[input]:[];
"""
        node=shutil.which("node")
        if not node:
            self.skipTest("未找到 Node")
        run=subprocess.run([node],input=harness+setup+js+checks,text=True,capture_output=True)
        self.assertEqual(run.returncode,0,run.stderr)

    def test_live_panel_navigation_typing_history_and_peer(self):
        checks=r"""
(async()=>{
  DATA={host:'mac16',ai:'Codex',peerName:'mac24',servePort:8765,flows:[],now:500,replyMax:12000,replyMode:'直接发给Codex'};
  const row={kind:'Codex',cwd:'/样例',summary:'离线任务',start:10,chatTarget:{row:'这行'}};
  NOW={computers:[{host:'mac16',waiting:[],doing:[row],done:[]}]};
  let calls=[],version='A',receipts=[],messages=[{n:8,role:'Codex',text:'最新内容',time:120,phase:'commentary'}];
  api=async(path,body)=>{
    calls.push({path,body});
    const action=body.action || path.split('-').pop();
    if(action==='live') {
      if(body.target.binding && body.target.binding!==version) return {ok:false,msg:'换了对话'};
      const older=body.before!=null;
      return {ok:true,binding:version,file:'1',status:'inProgress',started:10,activity:'最近执行命令',
        before:older?null:8,after:messages.at(-1).n+1,thread:'本机模拟编号',receipts:structuredClone(receipts),canSend:true,
        messages:older?[{n:1,text:'更早的话',role:'你'}]:messages.filter(m=>body.after==null || m.n>=body.after)};
    }
    if(action==='send'){receipts=[{id:'返回的回执',text:body.text,state:'queued'}];return {ok:true,state:'queued'};}
    if(action==='cancel'){receipts[0].state='cancelled';return {ok:true,msg:'已撤回'};}
    throw Error(action);
  };
  toast=()=>{};tab='now';drawNow(); await new Promise(r=>setImmediate(r));
  const local=pane;
  assert.equal(local.ch,'codex');assert.ok(box.innerHTML.includes('随手回复'));
  assert.ok(log.innerHTML.includes('最新内容') && log.innerHTML.includes('过程中'));
  assert.ok(field('[data-open]').innerHTML.includes('打开 Codex 对话'));
  assert.equal(local.shownFor,'A');
  input.dataset.k=freeDraftKey(local);input.value=' 原文\n ';paneTyped(input);
  input.selectionStart=2;input.selectionEnd=3;log.scrollTop=5;
  messages.push({n:15,role:'Codex',text:'新进展',phase:'final_answer'});
  await readLive(local);
  assert.deepEqual(calls.at(-1).body,{target:{row:'这行',binding:'A'},after:9,file:'1'});
  assert.ok(log.innerHTML.includes('回话'));assert.equal(log.scrollTop,5);
  assert.equal(input.value,' 原文\n ');assert.deepEqual([input.selectionStart,input.selectionEnd],[2,3]);
  composing=true;messages.push({n:19,role:'Codex',text:'输入法期间到达'});
  await readLive(local);assert.ok(!log.innerHTML.includes('输入法期间到达'));
  composing=false;renderPane();assert.ok(log.innerHTML.includes('输入法期间到达'));
  await readLive(local,true);assert.ok(log.innerHTML.indexOf('更早的话')<log.innerHTML.indexOf('新进展'));
  const last=local.hist.after;
  document.hidden=true; const n=calls.length;await readLive(local);assert.equal(calls.length,n);
  document.hidden=false;tab='proj';await readLive(local);assert.equal(calls.length,n);tab='now';
  await readLive(local);assert.equal(calls.at(-1).body.after,last);
  await Promise.all([sendFree(),sendFree()]);
  let sends=calls.filter(c=>c.path==='/api/chat-send');
  assert.equal(sends.length,1);assert.equal(sends[0].body.text,' 原文\n ');
  assert.ok(!('threadId' in sends[0].body.target));assert.ok(log.innerHTML.includes('撤回'));
  await cancelReply(receipts[0].id);assert.ok(log.innerHTML.includes('已撤回'));
  // 换绑时先换出实况，旧草稿必须再确认一次。
  input.value='换绑前写的';paneTyped(input);version='B';
  await readLive(local);await readLive(local);await sendFree();
  assert.equal(calls.filter(c=>c.path==='/api/chat-send').length,1);
  await sendFree();assert.equal(calls.filter(c=>c.path==='/api/chat-send').length,2);
  // 同一份页面看另一台；只能使用对应的转发动作，眼前没有本机打开按钮。
  DATA={...DATA,host:'mac24',ai:'Claude',replyMode:'打开Claude对话',peerName:'mac16'};
  nowPicked=false;nowSel='';drawNow();await new Promise(r=>setImmediate(r));
  assert.equal(pane.ch,'peer');assert.equal(calls.at(-1).path,'/api/peer');assert.equal(calls.at(-1).body.action,'live');
  assert.ok(!field('[data-open]').innerHTML.includes('codex://'));
  assert.equal(channelOf({local:true,group:'waiting',kind:'流程',asks:[{}]}),'claude');
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        self.run_live_panel(checks)

    def test_waiting_send_requires_visible_current_conversation(self):
        self.run_live_panel(r"""
(async()=>{
  DATA={replyMax:12000};tab='now';paneHtml=()=>'实况和回复框';
  const target={path:'/样例',tid:'任务'};
  const ask={tid:'任务',iid:'事项'};
  let version='甲', reads='失败', sent=0, hint='';
  findForm=()=>({form:{canSend:true,target:{...target,binding:version}}});
  askByKey=()=>ask; loadPane=async()=>{}; refresh=async()=>{};toast=()=>{};
  paneErr=(k,msg)=>{hint=msg;};
  pane={key:'事项面板',ch:'codex',t:{chatTarget:target},src:{ok:true},sending:''};
  api=async(path,body)=>{
    if(path.endsWith('-reply')){sent++;assert.equal(body.targets[0].binding,'乙');assert.equal(body.text,' 保留我的草稿 ');return {ok:true};}
    if(reads==='失败')throw Error('离线');
    return {ok:true,binding:version,after:7,before:null,messages:[{n:1,text:version}],receipts:[],canSend:true};
  };
  input.dataset.k='问';await readLive(pane);
  const buttonHtml=()=>askHtml({key:'面板',cwd:'/样例'},{...ask,prompt:'要发吗'}).split('onclick="paneSend(this.dataset.k)"')[1].split('>')[0];
  assert.ok(buttonHtml().includes('disabled'));
  input.value=' 保留我的草稿 ';paneTyped(input);await paneSend('问');
  assert.equal(sent,0);assert.ok(hint.includes('看过之后'));assert.equal(drafts.get('问'),input.value);
  reads='成功';await readLive(pane);assert.equal(pane.shownFor,'甲');
  version='乙';reads='失败';await readLive(pane);
  assert.ok(log.innerHTML.includes('甲'));assert.equal(pane.shownFor,undefined);
  // 店主在乙名下第一次打字，画面还是上一次成功读取的甲。
  draftFor.delete('问');paneTyped(input);
  await paneSend('问');await paneSend('问');assert.equal(sent,0);assert.equal(input.value,' 保留我的草稿 ');
  reads='成功';await readLive(pane);assert.equal(pane.shownFor,'乙');
  assert.ok(!buttonHtml().includes('disabled'));
  await paneSend('问');assert.equal(sent,1);
})().catch(e=>{console.error(e);process.exitCode=1});
""")

    def test_free_send_reuses_request_after_reload_and_expires(self):
        # 两次分别启动页面脚本，第二次只能从模拟的浏览器本地存储找回第一次的编号。
        storage = self.tmp/'页面保存的内容.json'
        setup = "const storagePath="+json.dumps(str(storage))+";\n"+r"""
const fs=require('node:fs');
const disk=fs.existsSync(storagePath)?JSON.parse(fs.readFileSync(storagePath)): {};
const save=()=>fs.writeFileSync(storagePath,JSON.stringify(disk));
global.localStorage={get length(){return Object.keys(disk).length},key:i=>Object.keys(disk)[i],
 getItem:k=>disk[k]??null, setItem(k,v){disk[k]=v;save()}, removeItem(k){delete disk[k];save()}};
"""
        common=r"""
DATA={replyMax:12000};const panel='本机的事项', pendingText=' 同意\n ';
pane={key:panel,t:{chatTarget:{row:'这行'}},ch:'codex',hist:{binding:'甲',canSend:true},shownFor:'甲'};
const k=freeDraftKey(pane);
input.dataset.k=k;input.value=pendingText;drafts.set(k,pendingText);renderPane=()=>{};const actualRead=readLive;readLive=async()=>{};toast=()=>{};
"""
        self.run_live_panel(common+r"""
(async()=>{
  api=async(path,body)=>{
    assert.equal(Object.keys(disk).length,1);
    const r=JSON.parse(Object.values(disk)[0]);
    assert.deepEqual([r.panel,r.version,r.text,r.requestId],[k,'甲',pendingText,body.requestId]);
    throw Error('收下后断线');
  };
  // sendFree 会接住网络错误，所以也在发送之后从存储核对。
  await sendFree();const r=JSON.parse(Object.values(disk)[0]);
  assert.deepEqual([r.panel,r.version,r.text],[k,'甲',pendingText]);
})().catch(e=>{console.error(e);process.exitCode=1});
""",setup)
        old=json.loads(next(iter(json.loads(storage.read_text()).values())))
        self.assertTrue(uuid.UUID(old['requestId']).version==4)
        self.run_live_panel(common+'const firstId='+json.dumps(old['requestId'])+';\n'+r"""
(async()=>{
  let state='unknown';const ids=[];
  api=async(path,body)=>{ids.push(body.requestId);return {state,ok:state==='queued'}};
  await sendFree();assert.equal(ids.at(-1),firstId);assert.equal(Object.keys(disk).length,1);
  state='queued';await sendFree();assert.equal(ids.at(-1),firstId);assert.equal(Object.keys(disk).length,0);
  input.value=pendingText;state='failed';await sendFree();assert.notEqual(ids.at(-1),firstId);
  assert.equal(Object.keys(disk).length,0);state='unknown';await sendFree();const recent=ids.at(-1);
  pane.hist.binding=pane.shownFor='乙';await sendFree();assert.notEqual(ids.at(-1),recent);
  input.value='不同原文';await sendFree();assert.equal(new Set(ids.slice(-3)).size,3);
  Date.now=(()=>{const later=Date.now()+86400001;return ()=>later})();
  input.value=pendingText;pane.hist.binding=pane.shownFor='甲';await sendFree();
  assert.equal(Object.keys(disk).length,1);assert.notEqual(ids.at(-1),recent);
  // 发送回包不确定，实况随后查到同一回执时也清掉；只看同一句文字不能清。
  api=async()=>({ok:false,state:'unknown',receipt:'核对中的回执'});await sendFree();
  let rid='另一回执';tab='now';
  api=async()=>({ok:true,binding:'甲',after:8,messages:[],receipts:[{id:rid,text:pendingText,state:'sent'}]});
  await actualRead(pane);assert.equal(Object.keys(disk).length,1);
  rid='核对中的回执';await actualRead(pane);assert.equal(Object.keys(disk).length,0);
  pane.hist.canSend=true;api=async(path,body)=>{ids.push(body.requestId);return {ok:false,state:'unknown'}};
  Object.defineProperty(global,'localStorage',{get(){throw Error('不允许保存')}});
  input.value='只能记在本页';await sendFree();const memory=ids.at(-1);await sendFree();assert.equal(ids.at(-1),memory);
})().catch(e=>{console.error(e);process.exitCode=1});
""",setup)

    def test_binding_changes_while_connecting(self):
        def rebind():
            flow.save(self.project_file,{'当前任务':dict(self.task,Codex对话=str(uuid.uuid4()))})
        for is_item in (False,True):
            flow.save(self.project_file,{'当前任务':self.task})
            with patch.object(wb.replies,'Session') as client:
                client.return_value.connect.side_effect=rebind
                if is_item:
                    form=wb.replies.forms(str(self.project),self.task)[0]
                    result=self.post('reply',targets=[form['target']],text=self.text)
                else:
                    result=self.send()
                self.assertFalse(result['ok'])
                self.assertIn('换',result['msg'])
                client.return_value.add.assert_not_called()
                self.assertFalse(self.opened())

    def test_free_draft_follows_target_and_only_clears_confirmed_text(self):
        self.run_live_panel(r"""
(async()=>{
  DATA={replyMax:12000,host:'mac16'};tab='now';toast=()=>{};renderPane=()=>{};
  const target={path:'/项目',key:'任务甲'}, raw=' 原句\n ';
  function panel(group,t) {
    return {key:group+'面板',ch:'codex',t:{host:'mac16',group,chatTarget:t},hist:{binding:'版',canSend:true},shownFor:'版'};
  }
  for (const state of ['queued','sent','answered','cancelled','stopped','failed']) {
    for (const edited of [false,true]) {
      pane=panel('doing',target);const k=freeDraftKey(pane);
      input.dataset.k=k;input.value=raw;drafts.set(k,raw);draftFor.set(k,'版');
      const req=freeRequest(pane,'版',raw);req.receipt='已知回执';saveFreeRequest(req);
      pane=panel('waiting',{path:'/项目',tid:'任务甲'});
      assert.equal(freeDraftKey(pane),k);assert.equal(freeRequest(pane,'版',raw).requestId,req.requestId);
      assert.notEqual(freeDraftKey(panel('waiting',{path:'/别的项目',key:'任务甲'})),k);
      assert.notEqual(freeDraftKey(panel('waiting',{row:'任务甲'})),k);
      if (edited) {input.value='原句改过';drafts.set(k,input.value);}
      api=async()=>({ok:true,binding:'版',after:8,messages:[],receipts:[{id:req.receipt,text:raw,state}]});
      await readLive(pane);
      const clear=!edited && ['queued','sent','answered'].includes(state);
      assert.equal(input.value,clear?'':edited?'原句改过':raw);
      assert.equal(drafts.has(k),!clear);assert.equal(requestsFor(pane,'版').length,0);
    }
  }
})().catch(e=>{console.error(e);process.exitCode=1});
""")

    def test_lost_reply_expires_after_three_minutes(self):
        self.run_live_panel(r"""
(async()=>{
  DATA={replyMax:12000,host:'mac16'};
  pane={key:'做',ch:'codex',t:{chatTarget:{row:'第一行'}},hist:{binding:'版',canSend:true},shownFor:'版'};
  const k=freeDraftKey(pane), ids=[];input.dataset.k=k;input.value='同意';drafts.set(k,'同意');
  let now=1000000,receipt=null;Date.now=()=>now;renderPane=()=>{};readLive=async()=>{};toast=()=>{};
  api=async(path,body)=>{ids.push(body.requestId);if(!receipt) throw Error('整份回包丢了');return {ok:false,state:'unknown',receipt};};
  await sendFree();now+=179999;await sendFree();assert.equal(ids[0],ids[1]);
  now+=2;receipt='后来拿到的回执';await sendFree();assert.notEqual(ids[1],ids[2]);
  now+=86400000-1;await sendFree();assert.equal(ids[2],ids[3]);
  now+=2;await sendFree();assert.notEqual(ids[3],ids[4]);
})().catch(e=>{console.error(e);process.exitCode=1});
""")

    def test_again_keeps_second_identical_draft_until_next_click(self):
        self.run_live_panel(r"""
(async()=>{
  DATA={replyMax:12000,host:'mac16'};let hint='';toast=m=>{hint=m};renderPane=()=>{};readLive=async()=>{};
  for (const state of ['queued','pending','unknown','sent','answered','cancelled','stopped','failed']) {
    pane={key:'新的面板',ch:'peer',t:{host:'另一台',chatTarget:{path:'/项目',key:state}},hist:{binding:'版',canSend:true},shownFor:'版'};
    const ids=[], k=freeDraftKey(pane);let adds=0;input.dataset.k=k;input.value='同意';drafts.set(k,'同意');
    api=async(path,body)=>{
      ids.push(body.requestId);
      if(ids.length===1) {adds++;throw Error('收下后回包丢失');}
      if(body.requestId===ids[0]) return {again:true,receipt:'回执',state,ok:['sent','queued','answered'].includes(state),msg:freeStateLabel(state)};
      adds++;return {ok:true,state:'queued'};
    };
    await sendFree();await sendFree();assert.equal(adds,1);assert.equal(ids[0],ids[1]);
    if (state==='queued') {assert.equal(hint,'这句已经在排队，没有重复发');assert.equal(input.value,'');}
    else if (['pending','unknown'].includes(state)) {
      assert.equal(hint,'这句刚才已经记下，但还没确认排上，请先别重发，工作台会自动确认。');
      assert.equal(input.value,'同意');assert.equal(requestsFor(pane,'版')[0].requestId,ids[0]);
    } else {
      assert.equal(hint,'这句话刚才已经发出过（'+freeStateLabel(state)+'），这次没有再发。要再发一句同样的话，请再点一次发送。');
      assert.equal(input.value,'同意');assert.equal(drafts.get(k),'同意');assert.equal(requestsFor(pane,'版').length,0);
      await sendFree();assert.notEqual(ids[2],ids[0]);assert.equal(adds,2);assert.equal(input.value,'');
    }
  }
})().catch(e=>{console.error(e);process.exitCode=1});
""")

    def test_again_returns_current_state_through_peer(self):
        self.assertTrue(self.send()['ok'])
        self.assertFalse(self.send(requestId=self.request_id,text='另一句话')['ok'])
        with patch.object(wb,'open_peer',return_value=PeerProxyTests.opened), \
             patch.object(wb,'peer_call',side_effect=lambda port,m,path,body,expected:fake_http(m,path,body)[1]):
            body=dict(action='send',target=self.bound,text=self.text,requestId=self.request_id)
            for expected in ('queued','sent','answered'):
                if expected=='sent':
                    self.message('UserMessage',self.text,turn='同意的轮次',client_id=self.receipt)
                if expected=='answered':
                    self.emit('task_complete',turn_id='同意的轮次')
                again=fake_http('POST','/api/peer',body)[1]
                self.assertEqual((again['again'],again['state'],again['receipt']),(True,expected,self.receipt))
        self.assertEqual(self.calls().count('thread/queue/add'),1)

    def test_codex_row_name_and_recipient_share_unique_binding(self):
        self.task.update(名称='先开的广告任务', 开始=10)
        newer = dict(flow.new_task('后开的订单任务'), 开始=20)
        flow.save(self.project_file, {'当前任务':newer, '待续任务':[self.task]})
        rows = [dict(kind='Codex', cwd=str(self.project), start=30, sid=sid) for sid in (self.tid,'未绑定')]
        with patch.object(current,'codex_sessions',return_value=(rows,[],{})):
            snapshot = current.collect([self.project],'mac16',self.tmp,self.tmp,[],assistant='Codex')
        bound, fallback = [r for r in snapshot['doing'] if r['kind']=='Codex']
        self.assertEqual(bound['summary'],'Codex 帮忙：先开的广告任务')
        self.assertEqual(bound['chatTarget']['key'],self.task['任务编号'])
        self.assertEqual(self.post('live',target=bound['chatTarget'])['thread'],self.tid)
        self.assertEqual(fallback['summary'],'Codex 帮忙：后开的订单任务')
        self.assertNotIn('chatTarget',fallback)

    def test_rebind_between_final_check_and_add_is_locked(self):
        other_tid = str(uuid.uuid4())
        for item in (False,True):
            with self.subTest(item=item), patch.object(wb.replies,'Session') as client:
                flow.save(self.project_file, {'当前任务':self.task})
                def connect():
                    with flow.locked(self.project_file):
                        pass  # 建连接这一段，项目仍可改进度。
                def add(text, receipt):
                    # 入队的第一刻尝试用流程写入的同一把锁换绑；漏锁时会写到文件。
                    with self.assertRaises(flow.ReadError), flow.locked(self.project_file):
                        flow.save(self.project_file, {'当前任务':dict(self.task,Codex对话=other_tid)})
                    self.assertEqual(flow.load(self.project_file)['当前任务']['Codex对话'],self.tid)
                    return '排队-'+receipt
                client.return_value.connect.side_effect = connect
                client.return_value.add.side_effect = add
                target = wb.replies.forms(str(self.project),self.task)[0]['target']
                result = self.post('reply',targets=[target],text=self.text) if item else self.send()
                self.assertTrue(result['ok'],result)
                client.return_value.add.assert_called_once()
                with flow.locked(self.project_file):
                    flow.save(self.project_file, {'当前任务':dict(self.task,Codex对话=other_tid)})
                self.assertFalse(self.send()['ok'])

    def test_final_lock_contention_is_retryable_without_add(self):
        for item in (False,True):
            with self.subTest(item=item), contextlib.ExitStack() as held, patch.object(wb.replies,'Session') as client:
                client.return_value.connect.side_effect = lambda:held.enter_context(flow.locked(self.project_file))
                target = wb.replies.forms(str(self.project),self.task)[0]['target']
                result = self.post('reply',targets=[target],text=self.text) if item else self.send()
                self.assertFalse(result['ok'])
                self.assertIn('没发出去，可以再发一次',result['msg'])
                client.return_value.add.assert_not_called()
            self.maintain()
            if item:
                form = wb.replies.forms(str(self.project),flow.load(self.project_file)['当前任务'])[0]
                self.assertTrue(form['canSend'])
                self.assertEqual(form['state'],'failed')
            else:
                self.assertEqual(wb.replies.load_notes()[self.receipt]['state'],'failed')
        self.assertFalse(self.opened())

    def test_group_final_locks_all_projects_in_fixed_order(self):
        other = self.tmp/'B'
        other.mkdir()
        path = other/flow.FILE_NAME
        twin = dict(flow.new_task('同问'), Codex对话=self.tid, 状态='等你', 提醒='可以开始吗')
        flow.save(path, {'当前任务':twin})
        paths = [self.project_file,path]
        targets = [wb.replies.forms(str(f.parent),t)[0]['target'] for f,t in zip(paths,[self.task,twin])]
        locks = []
        original = flow.locked
        @contextlib.contextmanager
        def tracked(f,*args,**kwargs):
            with original(f,*args,**kwargs):
                if f in paths:
                    locks.append(f)
                yield
        with patch.object(wb.replies,'Session') as client, patch.object(flow,'locked',tracked), \
                patch.object(wb.replies,'group_key',return_value=['同一组']):
            client.return_value.connect.side_effect = locks.clear
            def add(text, receipt):
                self.assertEqual(locks, sorted(paths))
                for f in paths:
                    with self.assertRaises(flow.ReadError), original(f):
                        pass
                return '排队-'+receipt
            client.return_value.add.side_effect=add
            out=wb.replies.send_group(dict(targets=targets,text=self.text),{str(f.parent) for f in paths})
            self.assertTrue(out['ok'],out)
            client.return_value.add.assert_called_once()

    def test_cancel_requires_queue_id_receipt_and_full_original(self):
        form=wb.replies.forms(str(self.project),self.task)[0]
        item_receipt=self.post('reply',targets=[form['target']],text=self.text)['receipts'][0]
        task_entry=flow.load(self.project_file)['当前任务']['工作台回复']['回执/'+item_receipt]
        self.assertEqual(task_entry['queueId'],'排队-'+item_receipt)
        self.assertTrue(self.send()['ok'])
        self.assertEqual(wb.replies.load_notes()[self.receipt]['queueId'],'排队-'+self.receipt)
        queue=self.tmp/'队列'
        originals=json.loads(queue.read_bytes())
        for altered in (dict(id='另一项'),dict(clientUserMessageId='另一条回执'),
                        dict(input=[dict(type='text',text=self.text.rstrip())]),
                        dict(input=[dict(type='text',text=self.text),dict(type='image',url='其他内容')])):
            changed=[originals[0],dict(originals[1],**altered)]
            files.write_json(queue,changed)
            out=self.post('cancel',target=self.bound,receipt=self.receipt)
            self.assertFalse(out['ok'])
            self.assertEqual(out['msg'],'这条回复在 Codex 里被改过，请到 Codex 里处理')
            self.assertEqual(json.loads(queue.read_bytes()),changed)
        self.assertNotIn('thread/queue/delete',self.calls())
        notes=wb.replies.load_notes()
        del notes[self.receipt]['queueId']
        wb.replies.save_notes(notes)
        self.assertFalse(self.post('cancel',target=self.bound,receipt=self.receipt)['ok'])
        files.write_json(queue,originals)
        self.assertTrue(self.post('cancel',target=self.bound,receipt=self.receipt)['ok'])
        self.assertEqual(json.loads(queue.read_bytes()),[originals[0]])

    def set_queue_rows(self, pairs):
        with contextlib.closing(sqlite3.connect(flow.chat.HOME/'queue_1.sqlite')) as db:
            db.execute('CREATE TABLE IF NOT EXISTS queued_items(thread_id TEXT, payload_json TEXT)')
            db.execute('DELETE FROM queued_items')
            db.executemany('INSERT INTO queued_items VALUES(?,?)',
                           [(tid,json.dumps(payload)) for tid,payload in pairs])
            db.commit()

    def test_held_queue_disappearance_checks_every_minute_then_fails_when_idle(self):
        self.replace(flow.chat,'held_by_writer',lambda tid:True)
        self.emit('task_complete',turn_id='前一轮')
        self.assertTrue(self.send()['ok'])
        notes=wb.replies.load_notes()
        notes[self.receipt]['attempts']=wb.replies.WAKE_LIMIT
        wb.replies.save_notes(notes)
        payload=dict(client_user_message_id=self.receipt)
        self.set_queue_rows([(self.tid,payload)])
        start=time.time()
        def tick(seconds):
            with patch.object(time,'time',return_value=start+seconds):
                self.maintain()
            return wb.replies.load_notes()[self.receipt]
        with patch.object(wb.replies,'queue_contains',wraps=wb.replies.queue_contains) as lookup:
            self.assertEqual(tick(0)['state'],'queued')
            # 同号还在另一条对话的队里，不能当作本条仍在排队。
            self.set_queue_rows([('其他对话',payload),(self.tid,dict(clientUserMessageId='别条'))])
            self.assertEqual(tick(59)['state'],'queued')
            self.assertEqual(lookup.call_count,1)
            first=tick(60)
            self.assertEqual(first['state'],'unknown')
            self.assertIn('正在确认',first['notice'])
            for seconds in (80,119,120,179):
                self.assertEqual(tick(seconds)['state'],'unknown')
            failed=tick(180)
            self.assertEqual(lookup.call_count,4)
        self.assertEqual((failed['state'],failed['notice']),('failed','这条回复已不在排队里，对话里也没看到它，可能在 Codex 里被删掉了。请先看一眼上面的对话，确实没有再重发。'))
        self.assertFalse(self.opened())
        self.assertNotIn('thread/queue/list',self.calls())

    def test_missing_queue_waits_for_idle_and_delivery_record(self):
        self.emit('task_started',turn_id='原轮',started_at=10)
        self.set_queue_rows([])
        self.assertTrue(self.send()['ok'])
        start=time.time()
        def tick(seconds):
            with patch.object(time,'time',return_value=start+seconds):
                self.maintain()
            return wb.replies.load_notes()[self.receipt]['state']
        for seconds in (0,60,120,180):
            self.assertEqual(tick(seconds),'unknown')
        self.emit('task_complete',turn_id='原轮')
        self.assertEqual(tick(240),'unknown')
        # 再次出现恢复到排队；上一次离队等过的时间不能算到下一次。
        self.set_queue_rows([(self.tid,dict(clientUserMessageId=self.receipt))])
        self.assertEqual(tick(300),'queued')
        self.set_queue_rows([])
        self.assertEqual(tick(360),'unknown')
        self.assertEqual(tick(420),'unknown')
        # 记录读不了，即便队里已经连续两分钟没有，也不能宣告失败。
        offline=self.path.with_suffix('.暂存')
        self.path.rename(offline)
        self.assertEqual(tick(480),'unknown')
        offline.rename(self.path)
        self.assertEqual(tick(540),'unknown')
        self.message('UserMessage',self.text,turn='新轮',client_id=self.receipt)
        self.assertEqual(tick(600),'sent')
        self.emit('task_complete',turn_id='新轮')
        self.assertEqual(tick(660),'answered')
        self.assertEqual(self.calls().count('thread/queue/add'),1)

    def test_registered_only_crash_recovers_and_waiting_item_can_retry(self):
        self.emit('task_complete',turn_id='前一轮')
        self.set_queue_rows([])
        target=wb.replies.forms(str(self.project),self.task)[0]['target']
        # 子进程真实退出，项目文件和锁由下一实例重新打开。退出点在写完回执后、任何入队调用前。
        child="""
import json,os,sys
from pathlib import Path
import 工作台回复 as replies
base=Path(sys.argv[1])
replies.flow.BASE=base
replies.flow.ASSISTANT='Codex'
replies.chats.HOME=base/'codex'
replies.chats.CLI=base/'未提供真实程序'
replies.chats.rollout=lambda _:Path(sys.argv[2])
replies.chats.status=lambda _:'idle'
replies.Session.connect=lambda _:os._exit(42)
body=json.load(sys.stdin)
replies.send_group(body,{body['targets'][0]['path']})
"""
        run=subprocess.run([sys.executable,'-B','-c',child,str(self.tmp),str(self.path)],cwd=SOURCE,
                           env=dict(os.environ,WORKBENCH_DATA_DIR=str(self.tmp)),timeout=10,capture_output=True,
                           input=json.dumps(dict(targets=[target],text=self.text)),text=True)
        self.assertEqual(run.returncode,42,run.stderr)
        def form():
            task=flow.load(self.project_file)['当前任务']
            return wb.replies.forms(str(self.project),task)[0]
        receipt=next(r['id'] for r in flow.load(self.project_file)['当前任务']['工作台回复'].values() if r.get('id'))
        def entry():
            return flow.load(self.project_file)['当前任务']['工作台回复']['回执/'+receipt]
        self.assertEqual(entry()['state'],'pending')
        self.assertFalse(entry().get('queueId') or entry().get('wasQueued'))
        start=time.time()
        for seconds in (0,60,119,120):
            with patch.object(time,'time',return_value=start+seconds):
                self.maintain()
            if seconds<120:
                self.assertEqual((entry()['state'],entry()['notice']),('unknown','还没在排队里看到这条回复，正在确认，请先别重发。'))
                self.assertFalse(form()['canSend'])
                self.assertFalse(entry().get('wasQueued'))
        self.assertEqual(entry()['state'],'failed')
        self.assertIn('确实没有再重发',entry()['notice'])
        self.assertTrue(form()['canSend'])
        self.assertFalse(self.calls())
        retried=self.post('reply',targets=[form()['target']],text=self.text)
        self.assertTrue(retried['ok'],retried)
        self.assertNotEqual(retried['receipts'][0],receipt)
        self.assertEqual(self.calls().count('thread/queue/add'),1)

    def test_registered_only_unavailable_queue_cannot_confirm_failure(self):
        self.emit('task_complete',turn_id='空闲')
        entry=wb.replies.new_entry(self.tid,self.text,self.receipt)
        wb.replies.save_notes({self.receipt:entry})
        start=time.time()
        def tick(offset, present):
            with patch.object(time,'time',return_value=start+offset), patch.object(wb.replies,'queue_contains',return_value=present):
                self.maintain()
            return wb.replies.load_notes()[self.receipt]
        for offset in (0,180):
            record=tick(offset,None)
            self.assertEqual(record['state'],'unknown')
            self.assertNotIn('idleMissingSince',record)
        self.assertEqual(tick(240,False)['idleMissingSince'],start+240)
        self.assertNotIn('idleMissingSince',tick(360,None))
        self.assertEqual(tick(420,False)['idleMissingSince'],start+420)
        self.assertEqual(tick(480,False)['state'],'unknown')
        recovered=tick(540,True)
        self.assertEqual((recovered['state'],recovered['wasQueued']),('queued',True))
        self.assertNotIn('missingFromQueue',recovered)

    def test_missing_queue_needs_readable_queue_and_complete_record(self):
        self.emit('task_complete',turn_id='前一轮')
        self.assertTrue(self.send()['ok'])
        self.set_queue_rows([])
        start=time.time()
        def tick(seconds):
            with patch.object(time,'time',return_value=start+seconds):
                self.maintain()
            return wb.replies.load_notes()[self.receipt]['state']
        self.assertEqual(tick(0),'unknown')
        self.assertEqual(tick(60),'unknown')
        # 库的写法读不懂，备用查询也失败，不能把队列当作空的。
        self.set_queue_rows([(self.tid,{'旧格式':{}})])
        with patch.object(transport.Session,'connect',side_effect=OSError('模拟断线')):
            self.assertEqual(tick(120),'unknown')
        self.set_queue_rows([])
        self.assertEqual(tick(180),'unknown')
        self.assertEqual(tick(240),'unknown')
        raw=json.dumps(dict(type='event_msg',payload=dict(type='item_completed',turn_id='新轮',
                       item=dict(type='UserMessage',client_id=self.receipt,content=[dict(type='text',text=self.text)])))).encode()
        with self.path.open('ab') as f:
            f.write(raw[:-1])
        self.assertEqual(tick(300),'unknown')
        with self.path.open('ab') as f:
            f.write(raw[-1:]+b'\n')
        self.assertEqual(tick(320),'sent')

    def test_new_question_round_keeps_outstanding_receipt(self):
        self.replace(flow.chat,"identify",lambda *args:self.tid)
        prompt="是否可以开始"
        self.command("等你",prompt,"推荐：开始｜已检查｜继续做")
        form=next(f for f in wb.replies.forms(str(self.project),flow.load(self.project_file)["当前任务"])
                  if f["target"]["issue"]==prompt)
        result=self.post('reply',targets=[form['target']],text=self.text)
        self.assertTrue(result['ok'])
        receipt=result['receipts'][0]
        self.command("等你",prompt,"推荐：继续｜已检查｜接着做")
        self.assertFalse(self.post('reply',targets=[form['target']],text=self.text)['ok'])
        self.assertEqual(self.live()['receipts'][0]['id'],receipt)
        self.message("UserMessage",self.text,client_id=receipt)
        self.emit("task_complete",turn_id="轮")
        self.maintain()
        self.assertEqual(self.live()['receipts'][0]['state'],'answered')

    def test_unreadable_complete_event_keeps_missing_receipt_under_review(self):
        self.assertTrue(self.send()['ok'])
        self.set_queue_rows([])
        with self.path.open('ab') as f:
            f.write(b'{"type":"response_item","unrelated":broken}\n')
        self.emit('token_count', extra='与送达无关')
        entry=wb.replies.load_notes()[self.receipt]
        self.assertTrue(wb.replies.check_record(entry))
        self.assertFalse(entry.get('unreadableEvent'))
        # 即使开头能认出工具事件，完整行后半段坏掉也不能用来证明没收到。
        with self.path.open('ab') as f:
            f.write(b'{"type":"event_msg","payload":{"type":"item_completed","item":{"type":"CommandExecution","output":"'
                    +b'x'*100000+b'"},broken}\n')
        self.emit('task_complete',turn_id='已经空闲')
        start=time.time()
        for seconds in (0,60,120,240):
            with patch.object(time,'time',return_value=start+seconds):
                self.maintain()
            saved=wb.replies.load_notes()[self.receipt]
            self.assertEqual((saved['offset'],saved['state']),(self.path.stat().st_size,'unknown'))
            self.assertTrue(saved['unreadableEvent'])
            self.assertIn('正在确认',saved['notice'])
        self.message('UserMessage',self.text,client_id=self.receipt)
        self.emit('task_complete',turn_id='轮')
        self.maintain()
        self.assertEqual(wb.replies.load_notes()[self.receipt]['state'],'answered')

    def test_broken_header_or_receipt_anywhere_blocks_missing(self):
        for marker, padding in [('receipt',19),('receipt',4*1024*1024-6),('event_msg',65536-4)]:
            with self.subTest(marker=marker,padding=padding):
                self.path.write_bytes(b'')
                rid=str(uuid.uuid4())
                entry=wb.replies.new_entry(self.tid,self.text,rid)
                entry.update(state='unknown')
                token=rid.encode() if marker=='receipt' else b'event_msg'
                self.path.write_bytes(b'?'*padding+token+b' damaged')
                self.assertFalse(wb.replies.check_record(entry))
                self.assertEqual(entry['offset'],0)
                self.assertNotIn('unreadableEvent',entry)
                with self.path.open('ab') as f:
                    f.write(b'\n')
                self.emit('task_complete',turn_id='前一轮')
                # 老版本曾把这条坏行当成无关行，沿用旧游标也必须能补查。
                entry.update(checkedEvents=True,offset=self.path.stat().st_size)
                wb.replies.save_notes({rid:entry})
                self.set_queue_rows([])
                start=time.time()
                for seconds in (0,60,120,180):
                    with patch.object(time,'time',return_value=start+seconds):
                        self.maintain()
                    saved=wb.replies.load_notes()[rid]
                    self.assertEqual((saved['state'],saved['unreadableEvent']),('unknown',True))
                    self.assertEqual(saved['offset'],self.path.stat().st_size)

    def test_long_receipt_scan_bounds_memory_and_accepts_valid_lines(self):
        import tracemalloc
        entry=wb.replies.new_entry(self.tid,self.text,self.receipt)
        chunk=b'x'*65536
        with self.path.open('ab') as f:
            for prefix,tail in [
                    (b'{"type":"response_item","output":"', self.receipt.encode()+b' event_msg"}\n'),
                    (b'{"type":"event_msg","payload":{"type":"item_completed","item":{"type":"CommandExecution","output":"',b'"}}}\n'),
                    (b'bad unrelated ',str(uuid.uuid4()).encode()+b'\n')]:
                f.write(prefix)
                for _ in range(64):
                    f.write(chunk)
                f.write(tail)
        def check_to_end():
            previous=entry['offset']
            while not wb.replies.check_record(entry):
                self.assertGreater(entry['offset'],previous)
                previous=entry['offset']
        tracemalloc.start()
        try:
            check_to_end()
            self.assertNotIn('unreadableEvent',entry)
            # 事件和回执都出现在大字段之后；合法的长行仍能认出真正收件人及原文。
            with self.path.open('ab') as f:
                f.write(b'{"padding":"')
                for _ in range(64):
                    f.write(chunk)
                f.write(b'",'+json.dumps(dict(type='event_msg',payload=dict(type='item_completed',turn_id='本轮',
                        item=dict(type='UserMessage',content=[dict(type='text',text=self.text)],client_id=self.receipt)))).encode()[1:]+b'\n')
            check_to_end()
            self.assertEqual((entry['state'],entry['turn'],entry['edited']),('sent','本轮',False))
            with self.path.open('ab') as f:
                f.write(b'{"other":"')
                for _ in range(64):
                    f.write(chunk)
                f.write(b'","receipt":"'+self.receipt.encode()+b'",broken}\n')
            check_to_end()
            self.assertTrue(entry['unreadableEvent'])
            _,peak=tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak,1024*1024,'4 MiB 的行不能整行留在内存里核对')

    def test_edited_delivery_tracks_its_turn_and_marks_task_log(self):
        # 随手回复被中断，等你事项正常做完。两者都应保留改动说明。
        self.assertTrue(self.send()['ok'])
        target=wb.replies.forms(str(self.project),self.task)[0]['target']
        ask=self.post('reply',targets=[target],text=self.text)['receipts'][0]
        for rid,turn in ((ask,'事项'),(self.receipt,'随手')):
            self.message('UserMessage','在 Codex 改过的'+turn,turn=turn,client_id=rid)
        # 升级前已经跳过这行的回执，也要能从留在盘上的证据补回来。
        notes=wb.replies.load_notes()
        notes[self.receipt].pop('checkedEvents')
        notes[self.receipt].update(seenClient=True,state='unknown',offset=self.path.stat().st_size)
        wb.replies.save_notes(notes)
        self.emit('task_complete',turn_id='其他轮')
        self.maintain()
        expected='这条回复在 Codex 里改过才送达，以上面对话里显示的为准。'
        self.assertEqual({(r['state'],r['notice']) for r in self.live()['receipts']},{('sent',expected)})
        self.emit('turn_aborted',turn_id='随手')
        self.emit('task_complete',turn_id='事项')
        self.maintain()
        receipts={r['id']:r for r in self.live()['receipts']}
        for rid,state in ((ask,'answered'),(self.receipt,'stopped')):
            self.assertEqual((receipts[rid]['state'],receipts[rid]['notice'],receipts[rid]['text']),(state,expected,self.text))
        task=flow.load(self.project_file)['当前任务']
        logged=[line[1] for step in task['步骤'].values() for line in step['记录'] if line[1].startswith('你在工作台回复：')]
        self.assertEqual(logged,['你在工作台回复：'+self.text+'（在 Codex 里改过）'])

    def test_unread_pipe_times_out_and_releases_project_lock(self):
        self.assertEqual(transport.CALL_TIMEOUT,20)
        original_add=transport.Session.add
        def short_add(session,text,receipt):
            with patch.object(transport,'CALL_TIMEOUT',0.6):
                return original_add(session,text,receipt)
        self.replace(transport.Session,'add',short_add)
        self.server.write_text("""#!/usr/bin/python3
from pathlib import Path
import json, os, sys, time
req=json.loads(sys.stdin.buffer.readline())
print(json.dumps({'id':req['id'],'result':{}}),flush=True)
assert json.loads(sys.stdin.buffer.readline())['method']=='initialized'
Path(__file__).with_name('假程序编号').write_text(str(os.getpid()))
time.sleep(5)
""")
        text='离线大消息'*200000
        self.replace(wb.replies,'REPLY_MAX',len(text))
        partial=threading.Event()
        real_write=os.write
        def watch(fd,data):
            n=real_write(fd,data)
            if 0<n<len(data):
                partial.set()
            return n
        results=[]
        def send():
            results.append(wb.replies.free_send(dict(target=self.bound,text=text,requestId=self.request_id),
                           {str(self.project)},{},wb.replies.DIRECT))
        with patch.object(os,'write',side_effect=watch):
            worker=threading.Thread(target=send)
            worker.start()
            try:
                self.assertTrue(partial.wait(3),'必须实际写满管道')
                with self.assertRaises(flow.ReadError), flow.locked(self.project_file):
                    pass
                start=time.monotonic()
                worker.join(2)
                self.assertFalse(worker.is_alive(),'子进程不读也应按时放开项目锁')
                with flow.locked(self.project_file):
                    self.assertLess(time.monotonic()-start,1.6)
            finally:
                worker.join(7)
        self.assertEqual((results[0]['ok'],results[0]['state']),(False,'unknown'))
        self.assertEqual(wb.replies.load_notes()[self.receipt]['state'],'unknown')
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.tmp/'假程序编号').read_text()),0)

    def test_read_timeout_ends_other_short_calls(self):
        self.server.write_text("""#!/usr/bin/python3
import json,sys,time
for line in sys.stdin:
    r=json.loads(line)
    if r['method']=='initialize':print(json.dumps({'id':r['id'],'result':{}}),flush=True)
    elif r['method']!='initialized':time.sleep(5)
""")
        with contextlib.closing(transport.Session(self.tid)) as sess:
            sess.connect()
            start=time.monotonic()
            with patch.object(transport,'CALL_TIMEOUT',0.4), self.assertRaises(TimeoutError):
                sess.delete('模拟排队项')
            self.assertLess(time.monotonic()-start,1.4)
            self.assertLess(sess.proc.wait(timeout=1),0)

    def test_write_and_reply_share_one_short_call_deadline(self):
        session=transport.Session(self.tid)
        session.proc=Mock()
        session.lines=Mock()
        now=[100]
        waits=[]
        def write(data, deadline):
            self.assertEqual(deadline,120)
            now[0]+=15 if 'method' in data else 3
        def read(timeout):
            waits.append(timeout)
            if len(waits)==1:
                return {'id':99,'method':'需要桌面处理'}
            raise transport.queue.Empty()
        session.lines.get.side_effect=read
        with patch.object(time,'monotonic',side_effect=lambda:now[0]), patch.object(session,'send',side_effect=write):
            with self.assertRaises(TimeoutError):
                session.rpc('thread/queue/list',{'threadId':self.tid})
        self.assertEqual(waits,[5,2])
        session.proc.kill.assert_called_once_with()

    def test_snapshot_real_selector_and_binding_ambiguity(self):
        self.path.write_text(json.dumps(dict(type='session_meta',payload=dict(id=self.tid,cwd=str(self.tmp),
                                  originator='codex_exec')))+'\n')
        self.emit('task_started',turn_id='一',started_at=time.time()-1)
        self.message('UserMessage','摸清实况')
        directory=self.path.parent
        dated=directory/'2026'/'12'/'05'
        dated.mkdir(parents=True)
        self.path.rename(dated/self.path.name)
        snapshot=current.collect([], 'mac16', self.tmp, directory, [], assistant='Codex')
        row=snapshot['doing'][0]
        self.assertEqual(row['summary'],'Codex：摸清实况')
        self.assertNotEqual(row['chatTarget']['row'],self.tid)
        current.SNAPSHOT.update(snapshot)
        self.assertTrue(self.post('live',target=row['chatTarget'])['ok'])
        self.task.update(对话归属待核=True)
        flow.save(self.project_file,{'当前任务':self.task})
        snapshot=current.collect([self.project], 'mac16', self.tmp, directory, [], assistant='Codex')
        self.assertNotIn('chatTarget',snapshot['doing'][0])
        self.assertIn('认不准',snapshot['doing'][0]['chatReason'])
        self.assertIn('认不准',snapshot['waiting'][0]['chatReason'])

    def test_maintenance_isolates_a_bad_project_and_logs_on_change(self):
        bad=self.tmp/'另一个项目'
        bad.mkdir()
        (bad/flow.FILE_NAME).write_text('半份文件')
        form=wb.replies.forms(str(self.project),self.task)[0]
        receipt=self.post('reply',targets=[form['target']],text=self.text)['receipts'][0]
        self.message('UserMessage',self.text,client_id=receipt)
        self.emit('task_complete',turn_id='轮')
        with self.assertLogs(level='WARNING') as found:
            for _ in range(2):
                wb.replies.maintain({str(bad),str(self.project)})
        self.assertEqual(len(found.output),1)
        self.assertEqual(self.live()['receipts'][0]['state'],'answered')


class WindowAppTests(unittest.TestCase):
    """桌面上「MacXX 工作台」独立窗口应用：打开走应用、装应用、启动器认得新动作。"""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(dir=SOURCE, prefix=".工作台测试-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.wb = self.tmp/"本机工作台"
        self.wb.mkdir()
        home = self.tmp/"家"
        (home/"Desktop").mkdir(parents=True)
        p = patch.object(Path, "home", return_value=home)
        p.start()
        self.addCleanup(p.stop)

    def fake_app(self, where, folder, ident=control.WINDOW_APP_ID):
        import plistlib
        app = where/"Mac24 工作台.app"
        (app/"Contents/MacOS").mkdir(parents=True)
        (app/"Contents/MacOS/工作台").write_text("")
        with (app/"Contents/Info.plist").open("wb") as f:
            plistlib.dump({"CFBundleIdentifier": ident, "CFBundleExecutable": "工作台", "WorkbenchDir": str(folder)}, f)
        return app

    def opened(self, action):
        with patch.object(control, "check", return_value=4321), patch.object(subprocess, "run") as run, \
                contextlib.redirect_stdout(io.StringIO()):
            control.manage(action, self.wb/"工作台.py", 12345)
        return [c.args[0] for c in run.call_args_list]

    def opened_direct(self, action):
        with patch.object(subprocess, "run") as run, contextlib.redirect_stdout(io.StringIO()):
            control.manage(action, self.wb/"工作台.py", 12345)
        return [c.args[0] for c in run.call_args_list]

    def test_open_uses_window_app_and_falls_back_to_browser(self):
        self.assertEqual(self.opened("--打开"), [["open", "http://127.0.0.1:12345/"]])     # 还没装应用
        self.fake_app(Path.home()/"Desktop", self.tmp/"别的文件夹")                         # 别的工作台的应用不认
        self.fake_app(self.wb, self.wb.resolve(), ident="local.mac24.workbench")             # 旧的脚本图标不认
        self.assertEqual(self.opened("--打开"), [["open", "http://127.0.0.1:12345/"]])
        shutil.rmtree(Path.home()/"Desktop/Mac24 工作台.app")
        app = self.fake_app(Path.home()/"Desktop", self.wb.resolve())
        with patch.object(control, "check", side_effect=AssertionError("有应用时不该先核对后台")):
            self.assertEqual(self.opened_direct("--打开"), [["open", str(app)]])           # 应用自己开后台、显示“正在打开”
        self.assertEqual(self.opened("--启动"), [])                                          # 应用自己调用：只开后台，不再开窗口

    def test_make_app_builds_signed_bundle_and_keeps_old(self):
        import plistlib
        binary = SOURCE/"工作台应用"
        if not binary.is_file():
            self.skipTest("这份副本没有编译好的应用程序")
        shutil.copy2(binary, self.wb/"工作台应用")
        icon = self.tmp/"图标.icns"
        icon.write_bytes(b"icns-test")
        out = Path.home()/"Desktop/Mac16 工作台.app"
        with contextlib.redirect_stdout(io.StringIO()):
            control.make_app("Mac16", icon, out, None, folder=self.wb)
            with self.assertRaisesRegex(RuntimeError, "要指定旧应用挪去哪里"):
                control.make_app("Mac16", icon, out, None, folder=self.wb)
            with open(out/"Contents/Info.plist", "rb") as f:
                info = plistlib.load(f)
            self.assertEqual((info["CFBundleName"], info["CFBundleIdentifier"], info["WorkbenchDir"], info["WorkbenchPort"]),
                             ("Mac16 工作台", control.WINDOW_APP_ID, str(self.wb.resolve()), 8765))
            self.assertNotIn("LSUIElement", info)                                           # 程序坞里要有图标
            self.assertEqual((out/"Contents/Resources/AppIcon.icns").read_bytes(), b"icns-test")
            self.assertTrue(os.access(out/"Contents/MacOS/工作台", os.X_OK))                 # 签名会改写程序末尾，不比字节
            verify = subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(out)], capture_output=True, text=True)
            self.assertEqual(verify.returncode, 0, verify.stderr)
            self.assertEqual(control.window_app(self.wb), out)
            control.make_app("Mac16", icon, out, self.tmp/"旧图标", folder=self.wb)          # 再装一次：旧的挪走，不删
        self.assertTrue((self.tmp/"旧图标/Mac16 工作台.app/Contents/Info.plist").is_file())
        self.assertEqual([p.name for p in out.parent.iterdir()], ["Mac16 工作台.app"])       # 不留临时文件夹

    def test_launcher_and_source(self):
        launcher = (SOURCE/"启动器.sh").read_text("utf-8")
        self.assertIn("--打开|--启动|--关闭|--重启|--检查)", launcher)
        self.assertIn("--做应用) shift;", launcher)
        source, binary = SOURCE/"工作台应用.swift", SOURCE/"工作台应用"
        if source.is_file():                                                                  # 改了源程序要重新编译
            self.assertTrue(binary.is_file())
            self.assertGreaterEqual(binary.stat().st_mtime + 2, source.stat().st_mtime, "工作台应用.swift 改过还没重新编译")   # 留 2 秒：git 下载时两个文件先后写出
            text = source.read_text("utf-8")
            self.assertIn('"--启动"', text)
            self.assertIn("applicationShouldTerminateAfterLastWindowClosed", text)


class UsageRefreshTest(unittest.TestCase):
    """额度区「立即更新」：三项读全才写，读不全一个字都不改"""
    EVENT = {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
        "five_hour": {"utilization": 0.12, "resetsAt": 1796478000},
        "seven_day": {"utilization": 0.66, "resetsAt": 1796504400},
        "seven_day_overage_included": {"utilization": 0.96, "resetsAt": 1796504400}}}}

    def test_parse_three_windows(self):
        import 刷新额度 as ur
        out = '{"type":"system"}\n' + json.dumps(self.EVENT) + "\nnoise"
        self.assertEqual(ur.parse(out), {"5小时": 12, "5小时重置": 1796478000, "每周": 66, "每周重置": 1796504400,
                                         "Fable每周": 96, "Fable每周重置": 1796504400})

    def test_parse_missing_model_window_refuses(self):
        import 刷新额度 as ur
        ev = json.loads(json.dumps(self.EVENT)); del ev["rate_limit_info"]["unifiedWindows"]["seven_day_overage_included"]
        with self.assertRaises(ValueError):
            ur.parse(json.dumps(ev))
        with self.assertRaises(ValueError):
            ur.parse("Not logged in")

    def test_refresh_failure_leaves_file_untouched(self):
        import 刷新额度 as ur
        with tempfile.TemporaryDirectory() as tmp:
            fake = Mock(returncode=0, stdout="Not logged in · Please run /login", stderr="")
            with patch.object(ur, "find_claude", return_value="/bin/true"), patch.object(ur.subprocess, "run", return_value=fake) as run, \
                 patch.object(ur, "record") as rec:
                r = ur.refresh()
            self.assertFalse(r["ok"]); self.assertIn("没登录", r["msg"]); rec.assert_not_called()
            self.assertEqual(run.call_count, 1)

    def test_refresh_records_through_flow(self):
        import 刷新额度 as ur
        fake = Mock(returncode=0, stdout=json.dumps(self.EVENT), stderr="")
        with patch.object(ur, "find_claude", return_value="/bin/true"), patch.object(ur.subprocess, "run", return_value=fake), \
             patch.object(ur, "record") as rec:
            r = ur.refresh()
        self.assertTrue(r["ok"]); self.assertIn("最强型号 96%", r["msg"])
        rec.assert_called_once()

    def test_flow_usage_accepts_epoch_seconds(self):
        self.assertEqual(flow.reset_time("1796478000"), 1796478000)

    def test_page_has_refresh_button(self):
        page = (SOURCE / "页面.html").read_text("utf-8")
        self.assertIn("/api/usage-refresh", page); self.assertIn("NOW.usageRefresh", page)
        self.assertIn('"/api/usage-refresh"', (SOURCE / "工作台.py").read_text("utf-8"))


if __name__=="__main__":
    logging.basicConfig(handlers=[logging.NullHandler()])
    unittest.main(verbosity=2)
