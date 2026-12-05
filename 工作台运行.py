"""核对本地监听者后管理工作台，给独立程序按行记日志。"""
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import plistlib
import shutil
import signal
from http.client import HTTPException
import subprocess
import sys
import tempfile
import time
from http.client import HTTPConnection

APP_ID = "local.workbench.console.v1"
BASE = Path(__file__).resolve().parent
WINDOW_APP_ID = "local.workbench.window"     # 桌面上「MacXX 工作台」那个独立窗口应用
BUSY = "端口被别的程序占用，或无法核实占用者。请核对监听程序后再试。"


def identity(path):
    return {"applicationId": APP_ID, "pid": os.getpid(), "path": str(Path(path).resolve())}


def listener(port):
    r = subprocess.run(["/usr/sbin/lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
                       capture_output=True, text=True, timeout=5)
    if r.stderr.strip() or r.returncode not in (0, 1):
        raise RuntimeError(BUSY)
    return {int(s) for s in r.stdout.split()}


def process_matches(pid, path):
    """连不上 /ping 时的退路：核对占着端口的进程是不是这份工作台。"""
    env = {**os.environ, "LC_ALL": "en_US.UTF-8"}
    try:
        cmd = subprocess.run(["/bin/ps", "-ww", "-p", str(pid), "-o", "command="],
                             capture_output=True, timeout=5, env=env).stdout
        raw = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                             capture_output=True, timeout=5, env=env).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    cwd = next((line[1:] for line in raw.split(b"\n") if line.startswith(b"n")), b"")
    try:   # lsof 会把中文写成 \xNN
        cwd = cwd.decode("unicode_escape").encode("latin-1").decode("utf-8")
    except (UnicodeError, ValueError):
        return False
    full = path.resolve()
    words = cmd.split()
    return cwd == str(full.parent) and (path.name.encode() in words or str(full).encode() in cmd)


def check(port, path):
    pids = listener(port)
    conn = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/ping")
        r = conn.getresponse()
        info = json.loads(r.read(8192)) if r.status == 200 else {}
        pid = info.get("pid")
        if (type(pid) is int and pid > 1 and info.get("applicationId") == APP_ID
                and info.get("path") == str(path.resolve()) and pids == {pid} and listener(port) == pids):
            return pid
    except ConnectionRefusedError:
        if not pids:
            return None
    except OSError:
        # 有的环境里连不上本机网址（比如 Claude 的预览工具）。这时改看进程本身：
        # 端口上只有一个进程，它跑的是这份 工作台.py，工作目录也是这个文件夹，才认。
        if not pids:
            return None
        only = next(iter(pids))
        if len(pids) == 1 and process_matches(only, path) and listener(port) == pids:
            return only
    except (ValueError, AttributeError, HTTPException):
        pass
    finally:
        conn.close()
    raise RuntimeError(BUSY)


class ProgramLogHandler(RotatingFileHandler):
    def emit(self, record):
        # 用户清日志会移走当前文件。长时间运行的写日志进程要跟随新文件。
        if self.stream is not None:
            try:
                same = os.path.samestat(os.fstat(self.stream.fileno()), os.stat(self.baseFilename))
            except FileNotFoundError:
                same = False
            if not same:
                self.stream.close()
                self.stream = None
        super().emit(record)


def rotating_handler(path):
    path.parent.mkdir(exist_ok=True)
    handler = ProgramLogHandler(path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    return handler


def stream_log(path):
    logger = logging.Logger("程序输出")
    logger.addHandler(rotating_handler(path))
    for line in sys.stdin.buffer:
        logger.info(line.decode("utf-8", "replace").rstrip("\r\n"))


def log_pipe(path):
    return subprocess.Popen([sys.executable, "-B", __file__, "--日志", str(path)],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)


def manage(action, path, port):
    if action == "--打开" and (app := window_app(path.parent)):
        # 有窗口应用就直接开应用：它自己会先开后台，等的时候窗口里写着“正在打开”
        subprocess.run(["open", str(app)], check=True, timeout=10)
        print("已打开工作台窗口。")
        return
    pid = check(port, path)
    if action == "--检查":
        return
    if pid and action in ("--关闭", "--重启"):
        if check(port, path) != pid:
            raise RuntimeError(BUSY)
        os.kill(pid, signal.SIGTERM)
        for _ in range(60):
            if pid not in listener(port):
                break
            time.sleep(.2)
        pid = check(port, path)
        if pid:
            raise RuntimeError("工作台还在关闭，请稍后再试。")
    if action == "--关闭":
        print("工作台已关闭。")
        return
    if not pid:
        directory = Path(os.environ.get("WORKBENCH_DATA_DIR", path.parent))
        writer = log_pipe(directory / "日志/工作台自身.log")
        with writer.stdin as out:
            proc = subprocess.Popen([sys.executable, "-B", "-u", str(path)], cwd=path.parent,
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True,
                                    env={**os.environ, "WORKBENCH_TIMESTAMP_OUTPUT": "1"})
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                pid = check(port, path)
            except RuntimeError:
                # 只等待刚启动的子进程完成初始化；成功仍须通过完整的三项核对。
                if listener(port) != {proc.pid}:
                    raise
                pid = None
            if pid:
                break
            time.sleep(.3)
        if pid != proc.pid:
            raise RuntimeError("工作台没有启动成功，请查看日志文件夹里的工作台自身.log。")
    if action == "--打开":      # 还没装窗口应用时，在浏览器里打开
        subprocess.run(["open", f"http://127.0.0.1:{port}/"], check=True, timeout=10)
    print("工作台已就绪。")


def window_app(folder):
    """找这份工作台的窗口应用：先看工作台文件夹，再看桌面和应用程序文件夹。"""
    folder = str(Path(folder).resolve())
    for place in (Path(folder), Path.home() / "Desktop", Path.home() / "Applications", Path("/Applications")):
        try:
            apps = sorted(place.glob("*.app"))
        except OSError:
            continue
        for app in apps:
            try:
                with (app / "Contents/Info.plist").open("rb") as f:
                    info = plistlib.load(f)
            except (OSError, ValueError, plistlib.InvalidFileException):
                continue
            if info.get("CFBundleIdentifier") == WINDOW_APP_ID and info.get("WorkbenchDir") == folder \
                    and (app / "Contents/MacOS" / str(info.get("CFBundleExecutable", ""))).is_file():
                return app
    return None


def make_app(label, icon, out, old_to=None, folder=BASE, port=8765):
    """把编译好的「工作台应用」装成「<名字> 工作台.app」。已有的旧应用挪到 old_to，没给就不动它、直接停下。"""
    binary, icon, out = folder / "工作台应用", Path(icon), Path(out).expanduser()
    if not binary.is_file():
        raise RuntimeError(f"缺少编译好的应用程序：{binary}")
    if not icon.is_file():
        raise RuntimeError(f"缺少图标：{icon}")
    if out.suffix != ".app":
        raise RuntimeError(f"应用要以 .app 结尾：{out}")
    if out.exists() and not old_to:
        raise RuntimeError(f"已经有 {out}，要指定旧应用挪去哪里。")
    name = f"{label} 工作台"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".工作台应用_", dir=out.parent))
    try:
        app = tmp / out.name
        (app / "Contents/MacOS").mkdir(parents=True)
        (app / "Contents/Resources").mkdir()
        shutil.copy2(binary, app / "Contents/MacOS/工作台")
        os.chmod(app / "Contents/MacOS/工作台", 0o755)
        shutil.copy2(icon, app / "Contents/Resources/AppIcon.icns")
        with (app / "Contents/Info.plist").open("wb") as f:
            plistlib.dump({
                "CFBundleName": name, "CFBundleDisplayName": name, "CFBundleIdentifier": WINDOW_APP_ID,
                "CFBundleVersion": "2.0", "CFBundleShortVersionString": "2.0", "CFBundlePackageType": "APPL",
                "CFBundleExecutable": "工作台", "CFBundleIconFile": "AppIcon", "LSMinimumSystemVersion": "13.0",
                "NSHighResolutionCapable": True, "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
                "WorkbenchDir": str(Path(folder).resolve()), "WorkbenchPort": port,
            }, f)
        sign = subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(app)],
                              capture_output=True, text=True, timeout=60)
        if sign.returncode != 0:
            raise RuntimeError("应用签名没成功：" + (sign.stderr.strip() or "没有说明"))
        if out.exists():
            old_to = Path(old_to).expanduser()
            old_to.mkdir(parents=True, exist_ok=True)
            dest = old_to / out.name
            if dest.exists():
                dest = old_to / f"{out.stem}_{time.strftime('%Y%m%d_%H%M%S')}.app"
            shutil.move(str(out), str(dest))
            print(f"旧应用已挪到：{dest}")
        shutil.move(str(app), str(out))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"应用已做好：{out}")


if __name__ == "__main__":
    if sys.argv[1] == "--日志":
        stream_log(Path(sys.argv[2]))
    elif sys.argv[1] == "--做应用":
        if len(sys.argv) not in (5, 6):
            sys.exit('用法：bash 启动器.sh --做应用 "名字" "图标.icns" "输出.app" ["旧应用挪去的文件夹"]')
        try:
            make_app(*sys.argv[2:], port=int(os.getenv("WORKBENCH_PORT", "8765")))
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            sys.exit(f"应用没做成：{exc}")
    else:
        try:
            manage(sys.argv[1], Path(sys.argv[2]) if len(sys.argv) > 2 else BASE / "工作台.py",
                   int(os.getenv("WORKBENCH_PORT", "8765")))
        except RuntimeError as exc:
            sys.exit(str(exc))
        except (ValueError, OSError, subprocess.SubprocessError):
            sys.exit("未能核对或打开工作台。请检查端口和文件权限后再试。")
