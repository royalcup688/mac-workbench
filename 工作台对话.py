"""本机 Codex 对话索引。Codex 的资料库始终只读。"""
import contextlib
import codecs
from collections import deque
from datetime import datetime
import threading
import time
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import uuid
from urllib.parse import urlsplit, unquote

HOME = Path.home() / '.codex'
CLI = Path('/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex')
STATE = 'state_5.sqlite'
HISTORY = 'thread_history_1.sqlite'
PAGE_SIZE = 10


@contextlib.contextmanager
def database(name):
    con = sqlite3.connect((HOME / name).as_uri() + '?mode=ro', uri=True, timeout=1)
    con.row_factory = sqlite3.Row
    try:
        yield con
    finally:
        con.close()


def thread(tid):
    try:
        if str(uuid.UUID(tid)) != tid:
            return None
    except (TypeError, ValueError, AttributeError):
        return None
    with database(STATE) as db:
        return db.execute('SELECT * FROM threads WHERE id=?', (tid,)).fetchone()


def env_thread():
    ids = {os.environ[k] for k in ('CODEX_THREAD_ID', 'CODEX_SESSION_ID') if os.environ.get(k)}
    if len(ids) != 1:
        return None
    row = thread(ids.pop())
    return row['id'] if row and not row['archived'] else None


def all_tasks(data):
    return [t for t in [data.get('当前任务'), *data.get('待续任务', []), *data.get('以往任务', [])] if t]


def task_key(task):
    return task.get('任务编号') or str(task['开始']) + ':' + task['名称']


def paths_match(left, right):
    return left and right and Path(left).resolve() == Path(right).resolve()


def invocations(command):
    """只接受独立执行的流程命令。引号里的示例、文档及 heredoc 不作为证据。"""
    try:
        outer = shlex.split(command)
    except ValueError:
        return
    if len(outer) == 3 and outer[1] in ('-lc','-c'):
        command = outer[2]
    marker = None
    for line in command.splitlines():
        if marker:
            if line.strip() == marker:
                marker = None
            continue
        here = re.search(r"<<-?\s*['\"]?(\w+)['\"]?", line)
        if here:
            marker = here[1]
            continue
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=';&|<>')
            lexer.whitespace_split = True
            args = list(lexer)
        except ValueError:
            continue
        # 记录中的 cwd 是启动命令的位置，命令自行切过目录就不能凭它认项目。
        if any(arg in ('cd','pushd','popd') for arg in args):
            return
        segment = []
        for arg in args + [';']:
            if arg in (';', '&&', '||', '|'):
                if len(segment) >= 3 and Path(segment[0]).name in ('python3','python') and os.path.expanduser(segment[1]) == str(Path(__file__).with_name('流程.py')):
                    end = next((i for i,x in enumerate(segment) if x in ('>', '>>','<')),len(segment))
                    yield segment[2:end]
                segment = []
            else:
                segment.append(arg)


def trace_match(project, args, stamp):
    # 新任务时钟为四舍五入的秒；只匹配在该时刻实际执行的完整参数和工作目录。
    low, high = int((stamp-2)*1000), int((stamp+2)*1000)
    ids = set()
    try:
        with database(HISTORY) as db:
            rows = db.execute("""SELECT thread_id,item_json FROM thread_items
                WHERE item_type='commandExecution' AND started_at_ms BETWEEN ? AND ?
                AND (completed_at_ms IS NULL OR completed_at_ms>=?) AND item_json LIKE '%流程.py%'""",
                              (low-30000,high,low))
            for row in rows:
                d = json.loads(row['item_json'])
                here = Path(d.get('cwd') or '/').resolve()
                if not (here == project or project in here.parents) or d.get('exitCode') not in (None,0):
                    continue
                if args in invocations(d.get('command','')):
                    ids.add(row['thread_id'])
    except (sqlite3.Error, OSError):
        ids.clear()
    if not ids:
        try:
            ids = rollout_matches(project,args,low,high)
        except (sqlite3.Error, OSError, ValueError):
            return None
    return ids.pop() if len(ids) == 1 else None


def rollout_matches(project,args,low,high):
    with database(STATE) as db:
        rows=db.execute('SELECT id,cwd,rollout_path FROM threads WHERE created_at<=? AND updated_at>=?',
                        (high//1000+1,low//1000-2)).fetchall()
    found=set()
    for row in rows:
        if not paths_match(row['cwd'],project):
            continue
        path=Path(row['rollout_path']).resolve()
        if not (HOME/'sessions').resolve() in path.parents or not path.is_file():
            continue
        with path.open('rb') as f:
            for line in f:
                if b'"item_completed"' not in line[:250] or b'CommandExecution' not in line[:650]:
                    continue
                try:
                    rec=json.loads(line)
                except (ValueError,UnicodeError):
                    continue
                p=rec.get('payload',{})
                if rec.get('type')!='event_msg' or p.get('type')!='item_completed':
                    continue
                item=p.get('item',{})
                if item.get('type')!='CommandExecution' or p.get('thread_id')!=row['id'] or item.get('exit_code')!=0:
                    continue
                start,end=p.get('started_at_ms'),p.get('completed_at_ms')
                if not start or not end or start>high or end<low:
                    continue
                cwd=urlsplit(str(item.get('cwd','')))
                here=Path(unquote(cwd.path)).resolve()
                if cwd.scheme not in ('file','') or (here!=project and project not in here.parents):
                    continue
                cmd=item.get('command')
                if isinstance(cmd,list) and args in invocations(shlex.join(cmd)):
                    found.add(row['id'])
    return found


def identify(project, args, stamp):
    try:
        return env_thread() or trace_match(project.resolve(),args,stamp)
    except (OSError,sqlite3.Error,ValueError,KeyError):
        return None


def bind(task, tid):
    if not task.get('Codex对话') and tid:
        task['Codex对话'] = tid
        task.pop('待核对话命令',None)
        return True
    return False


def historical_binding(project, task):
    records = task['步骤']['1']['记录']
    if not records:
        return None
    args = ['新任务',task['名称']]
    exact = trace_match(project.resolve(),args+[records[0][1]],task['开始'])
    return exact or (trace_match(project.resolve(),args,task['开始']) if records[0][1]==task['名称'] else None)


def held_by_writer(tid):
    lock = HOME / 'thread-writer-locks' / (tid+'.lock')
    try:
        with lock.open('rb') as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


# 初次打开最多向前查 8 MiB。增量按完整行推进，避免半条消息被提前确认。
WINDOW = 8 * 1024 * 1024


def rollout(tid):
    row = thread(tid)
    if not row:
        raise ValueError('找不到这条 Codex 对话。')
    path = Path(row['rollout_path']).resolve()
    if not any((HOME / part).resolve() in path.parents for part in ('sessions', 'archived_sessions')):
        raise ValueError('无法核实原对话文件。')
    return path


def timestamp(value):
    if isinstance(value, (int, float)):
        return value
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, AttributeError):
        return None


def event(line, offset, tid, receipt=b''):
    try:
        obj = json.loads(line)
    except (UnicodeError, ValueError, RecursionError):
        if b'event_msg' in line or (receipt and receipt in line):
            return {'kind':'unreadable'}
        return None
    return parsed_event(obj, offset, tid)


def parsed_event(obj, offset, tid):
    if not isinstance(obj, dict) or obj.get('type') != 'event_msg':
        return None
    p = obj.get('payload')
    if not isinstance(p, dict):
        return {'kind':'unreadable'}
    if p.get('thread_id') is not None and not isinstance(p['thread_id'],str):
        return {'kind':'unreadable'}
    if p.get('thread_id') not in (None, tid):
        return None
    kind = p.get('type')
    if not isinstance(kind, str):
        return {'kind':'unreadable'}
    stamp = timestamp(obj.get('timestamp'))
    turn = p.get('turn_id')
    base = dict(turn=turn, n=offset, time=stamp)
    if kind in ('task_started', 'task_complete', 'turn_aborted'):
        return dict(base, kind=kind, started=timestamp(p.get('started_at')))
    if kind in ('user_message', 'agent_message'):
        text = p.get('message')
        if isinstance(text, str) and text:
            return dict(base, kind='message', text=text, role='你' if kind=='user_message' else 'Codex',
                        phase=p.get('phase'), client=p.get('client_id'))
        if not isinstance(text, str):
            return {'kind':'unreadable'}
    if kind != 'item_completed':
        return None
    item = p.get('item')
    if not isinstance(item, dict) or not isinstance(item.get('type'), str):
        return {'kind':'unreadable'}
    name = item.get('type')
    if isinstance(p.get('completed_at_ms'), (int, float)):
        base['time'] = p['completed_at_ms'] / 1000
    if name in ('UserMessage', 'AgentMessage'):
        parts = item.get('content')
        if not isinstance(parts, list) or any(not isinstance(c, dict) or
                (c.get('type') in ('text','Text') and not isinstance(c.get('text'), str)) for c in parts):
            return {'kind':'unreadable'}
        text = '\n'.join(c['text'] for c in parts if c.get('type') in ('text','Text'))
        if text or item.get('client_id'):
            return dict(base, kind='message', role='你' if name=='UserMessage' else 'Codex',
                        text=text, phase=item.get('phase'), client=item.get('client_id'))
    if name in ('CommandExecution', 'McpToolCall', 'ImageView', 'FileChange'):
        # 命令参数和工具输出可能含账号资料。只给动作名称。
        label = {'CommandExecution':'运行命令','McpToolCall':'用工具','ImageView':'看图片','FileChange':'改文件'}[name]
        return dict(base, kind='tool', label=label)
    return None


_RECEIPT_FIELDS = {'type':True, 'payload':{
    'type':True, 'thread_id':True, 'turn_id':True, 'client_id':True, 'message':True,
    'item':{'type':True, 'client_id':True, 'content':[{'type':True, 'text':True}]}}}
_STRING_SPECIAL = re.compile(r'["\\\x00-\x1f]')
_DIGITS = re.compile(r'[0-9]+')
_WHITESPACE = re.compile(r'[ \r\n\t]+')


class _ReceiptJSON:
    """只用于超过一块的候选行。检查整行 JSON，只留下核对编号、原文和轮次所需的字段。"""
    def __init__(self, stream, end, reply_length):
        self.stream, self.end = stream, end
        self.decoder = codecs.getincrementaldecoder('utf-8')()
        self.chunk, self.pos = '', 0
        self.limit = max(reply_length, 128)  # 也留得下字段名、轮次和回执号
        self.long_text = '\0' * (self.limit+1)  # 一定和工作台的原文不同

    def peek(self):
        while self.pos == len(self.chunk) and self.stream.tell() < self.end:
            raw = self.stream.read(min(65536, self.end-self.stream.tell()))
            if not raw:
                raise ValueError('记录尚未读全')
            self.chunk = self.decoder.decode(raw, final=self.stream.tell()==self.end)
            self.pos = 0
        return self.chunk[self.pos:self.pos+1]

    def take(self):
        ch = self.peek()
        if not ch:
            raise ValueError('记录提前结束')
        self.pos += 1
        return ch

    def space(self):
        while self.peek() in (' ', '\r', '\t', '\n'):
            self.pos = _WHITESPACE.match(self.chunk,self.pos).end()

    def string(self, keep):
        self.pos += 1  # 开引号
        parts = [] if keep else None
        size = 0
        while self.peek():
            special = _STRING_SPECIAL.search(self.chunk, self.pos)
            stop = special.start() if special else len(self.chunk)
            segment = self.chunk[self.pos:stop]
            self.pos = stop
            if parts is not None:
                size += len(segment)
                if size > 12*self.limit:  # 一个字符最多写成两个 Unicode 转义
                    parts = None
                else:
                    parts.append(segment)
            if not special:
                continue
            ch = self.take()
            if ch == '"':
                return json.loads('"'+''.join(parts)+'"') if parts is not None else self.long_text
            if ch != '\\':
                raise ValueError('字符串含无效字符')
            escape = self.take()
            if escape == 'u':
                digits = ''.join(self.take() for _ in range(4))
                if not re.fullmatch('[0-9a-fA-F]{4}', digits):
                    raise ValueError('无效的字符转义')
                escape += digits
            elif escape not in '"\\/bfnrt':
                raise ValueError('无效的字符转义')
            if parts is not None:
                parts.append('\\'+escape)
                size += 1+len(escape)
        raise ValueError('字符串没有结束')

    def digits(self):
        if not ('0' <= self.peek() <= '9'):
            raise ValueError('无效的数字')
        while '0' <= self.peek() <= '9':
            self.pos = _DIGITS.match(self.chunk,self.pos).end()

    def members(self, close):
        self.pos += 1
        self.space()
        if self.peek()!=close:
            while True:
                yield
                self.space()
                if self.peek()==close:
                    break
                if self.take()!=',':
                    raise ValueError('缺少分隔符')
                self.space()
        self.pos += 1

    def value(self, fields):
        self.space()
        ch = self.peek()
        if ch == '"':
            return self.string(bool(fields))
        if ch == '{':
            result = {}
            for _ in self.members('}'):
                if self.peek()!='"':
                    raise ValueError('缺少字段名')
                key = self.string(isinstance(fields,dict))
                selected = fields.get(key) if isinstance(fields,dict) else None
                self.space()
                if self.take()!=':':
                    raise ValueError('字段缺少冒号')
                child = self.value(selected)
                if selected:
                    result[key] = child
            return result
        if ch == '[':
            content = []
            length = 0
            selected = fields[0] if isinstance(fields,list) else None
            for _ in self.members(']'):
                child = self.value(selected)
                if not selected or content is None or (isinstance(child,dict) and child.get('type') not in ('text','Text')):
                    continue
                if not isinstance(child,dict) or not isinstance(child.get('text'),str):
                    content = None  # 让事件读取器报告无效的消息内容。
                elif length <= self.limit:
                    # content 可能有很多段。总长度超过原文即能确认内容不同。
                    length += len(child['text']) + bool(content)
                    if length > self.limit:
                        content = [{'type':'text','text':self.long_text}]
                    else:
                        content.append(child)
            return content
        if ch in ('t','f','n'):
            literal = {'t':'true','f':'false','n':'null'}[ch]
            if any(self.take()!=c for c in literal):
                raise ValueError('无效的记录值')
            return {'t':True,'f':False,'n':None}[ch]
        if ch=='-':
            self.pos += 1
        if self.peek()=='0':
            self.pos += 1
        else:
            self.digits()
        if self.peek()=='.':
            self.pos += 1
            self.digits()
        if self.peek() in ('e','E'):
            self.pos += 1
            if self.peek() in ('+','-'):
                self.pos += 1
            self.digits()
        return 0  # 核对回执只使用字符串编号，数字只需核实写法。


def receipt_line(stream, first, start, end, tid, receipt, reply_length):
    if first.endswith(b'\n'):
        return stream.tell(), event(first,start,tid,receipt) if b'event_msg' in first or receipt in first else None
    overlap = max(len(b'event_msg'),len(receipt))-1
    tail, part, marked = b'', first, False
    while part:
        if not marked:
            window = tail+part
            marked = b'event_msg' in window or receipt in window
            tail = window[-overlap:]
        if part.endswith(b'\n'):
            finish = stream.tell()
            if not marked:
                return finish, None
            stream.seek(start)
            reader = _ReceiptJSON(stream, finish, reply_length)
            try:
                obj = reader.value(_RECEIPT_FIELDS)
                reader.space()
                if reader.peek():
                    raise ValueError('记录末尾还有内容')
                evt = parsed_event(obj,start,tid)
            except (ValueError, RecursionError):
                evt = {'kind':'unreadable'}
            finally:
                stream.seek(finish)
            return finish, evt
        part = stream.readline(min(65536,end-stream.tell()))
    return None


def lines(stream, start, end, tid, budget=None, receipt=None, reply_length=0):
    """返回完整行的结束位置。无关的大行只按小块跳过。"""
    stream.seek(start)
    while stream.tell() < end and (budget is None or stream.tell() - start < budget):
        pos = stream.tell()
        part = stream.readline(min(65536, end-pos))
        if receipt is not None:
            checked = receipt_line(stream, part, pos, end, tid, receipt, reply_length)
            if checked is None:  # 末行还没写完，游标留在原处。
                break
            yield checked
            continue
        keep = b'"event_msg"' in part[:1024]
        # 完整事件的工具结果可以很大。其类型已在开头，截到类型后
        # 重建可解析的事件头，只保留轮次和动作，不累积后面的输出。
        header = None
        if keep and not part.endswith(b'\n'):
            tool = re.search(rb'"item"\s*:\s*\{\s*"type"\s*:\s*"(?:CommandExecution|McpToolCall|Reasoning|FileChange|FunctionCallOutput|ImageView)"', part)
            if tool:
                prefix = part[:tool.end()]+b'}}}'
                try:
                    shape = json.loads(prefix)
                    if shape['payload']['type']=='item_completed':
                        header = prefix
                        keep = False
                except (ValueError,KeyError,TypeError):
                    pass
        chunks = [part] if keep else []
        while part and not part.endswith(b'\n') and stream.tell() < end:
            part = stream.readline(min(65536, end-stream.tell()))
            if keep:
                chunks.append(part)
        if not part.endswith(b'\n'):
            break
        raw = header or b''.join(chunks)
        # 核对送达时必须看完整事件；展示工具进展时仍只读动作名称。
        yield stream.tell(), event(raw, pos, tid) if b'event_msg' in raw else None


def tail_start(stream, end):
    start = max(0, end-WINDOW)
    if start:
        stream.seek(start-1)
        if stream.read(1) != b'\n':
            while stream.tell() < end:
                part = stream.readline(min(65536, end-stream.tell()))
                if part.endswith(b'\n') or not part:
                    break
            return stream.tell()
    return start


def line_start(stream, offset):
    """只在给出的边界落在长行内部时，分块找回行首。"""
    if offset:
        stream.seek(offset-1)
        if stream.read(1)==b"\n":
            return offset
    while offset:
        begin = max(0, offset-65536)
        stream.seek(begin)
        newline = stream.read(offset-begin).rfind(b'\n')
        if newline>=0:
            return begin+newline+1
        offset=begin
    return 0


def read_page(path, tid, before=None, after=None):
    for cursor in (before, after):
        if cursor is not None and (type(cursor) is not int or cursor < 0):
            raise ValueError('对话页码无效。')
    if before is not None and after is not None:
        raise ValueError('请选择向前或向后读取。')
    with path.open('rb') as f:
        size = os.fstat(f.fileno()).st_size
        if any(n is not None and n > size for n in (before, after)):
            raise ValueError('记录文件已变化，请重新打开这件事。')
        end = size if before is None else before
        if after is not None:
            start = line_start(f, after)
        elif before is not None:
            start = line_start(f, max(0,end-WINDOW))
        else:
            start = tail_start(f,end)
        messages = deque(maxlen=PAGE_SIZE+1) if after is None else []
        # 若窗口完全落在一条未写完的超长行中，下次从窗口内重新找行尾。
        cursor = start
        if start == end and end:
            f.seek(end-1)
            if f.read(1) != b'\n':
                cursor = max(0, end-WINDOW)
        for cursor, evt in lines(f, start, end, tid, WINDOW if after is not None else None):
            if evt and evt['kind']=='message':
                messages.append(evt)
                if after is not None and len(messages) >= PAGE_SIZE:
                    break
        page = list(messages)[-PAGE_SIZE:]
        prev = page[0]['n'] if len(messages)>PAGE_SIZE else start
        return {'messages':page, 'before':prev or None, 'after':cursor, 'file':str(os.fstat(f.fileno()).st_ino)}


def history(tid, before=None):
    return read_page(rollout(tid), tid, before=before)


_TURNS = {}
_TURN_LOCK = threading.Lock()


def latest(tid):
    path = rollout(tid)
    with _TURN_LOCK, path.open('rb') as f:
        st = os.fstat(f.fileno())
        cached = _TURNS.get(path)
        if cached and cached[0]==st.st_ino and cached[1]<=st.st_size:
            _, pos, state, previous_size, earlier, checked = cached
            state = dict(state)
            if previous_size!=st.st_size:
                pos = line_start(f,pos)
            elif not earlier or state['started'] or time.monotonic()-checked<2:
                return state
        else:
            pos = tail_start(f, st.st_size)
            earlier, checked = pos, time.monotonic()
            state = dict(status='unknown', turn_id=None, started=None, tools=0, activity='')
        for pos, evt in lines(f, pos, st.st_size, tid):
            if not evt:
                continue
            kind = evt['kind']
            if kind=='task_started':
                state.update(status='inProgress', turn_id=evt['turn'], started=evt['started'] or evt['time'],
                             tools=0, activity='')
            elif kind in ('task_complete','turn_aborted'):
                state.update(status='completed' if kind=='task_complete' else 'interrupted',
                             turn_id=evt['turn'], activity='', started=evt['started'] or state['started'])
            elif evt.get('turn') and state['turn_id'] is None:
                state.update(status='inProgress', turn_id=evt['turn'])
            if kind=='tool':
                state['tools'] += 1
                state['activity'] = 'Codex 刚在' + evt['label'] + ' · 这一轮已动手 %d 次' % state['tools']
        if len(_TURNS)>=128 and path not in _TURNS:
            del _TURNS[next(iter(_TURNS))]
        if earlier and state['status']=='inProgress' and not state['started'] and time.monotonic()-checked>=2:
            boundary = earlier
            earlier = line_start(f,max(0,boundary-WINDOW))
            for _, evt in lines(f,earlier,boundary,tid):
                if evt and evt['kind']=='task_started' and evt['turn']==state['turn_id']:
                    state['started'] = evt['started'] or evt['time']
            checked = time.monotonic()
        _TURNS[path] = (st.st_ino, pos, state, st.st_size, earlier, checked)
        return dict(state)


def queued(tid):
    try:
        with database('queue_1.sqlite') as db:
            return bool(db.execute('SELECT 1 FROM queued_items WHERE thread_id=? LIMIT 1',(tid,)).fetchone())
    except (OSError, sqlite3.Error):
        return None


def status(tid):
    if not tid:
        return 'unbound'
    try:
        row = thread(tid)
        if not row:
            return 'missing'
        if row['archived']:
            return 'archived'
    except (OSError, sqlite3.Error):
        return 'unavailable'
    try:
        state = latest(tid)['status']
        if state=='inProgress' or queued(tid):
            return 'busy'
        return 'idle' if state in ('completed','interrupted') else 'unknown'
    except (OSError, sqlite3.Error, ValueError):
        return 'unknown'


def standard_profile(mode,profile,cwd):
    def special(kind,access):
        return {'path':{'type':'special','value':{'kind':kind}},'access':access}
    entries=[special('root','read')]
    if mode=='workspace-write':
        entries += [{'path':{'type':'path','path':cwd},'access':'write'},
                    special('slash_tmp','write'),special('tmpdir','write')]
        for name in ('.git','.agents','.codex','.aws'):
            entries.append({'path':{'type':'path','path':str(Path(cwd)/name)},'access':'read','missing_path_behavior':'skip'})
    return profile=={'type':'managed','file_system':{'type':'restricted','entries':entries},'network':'restricted'}


def archive_profile_matches(tid, latest_turn):
    """发送限制放宽不扩大自动归档范围。核实不了旧条件就保留原对话。"""
    try:
        row = thread(tid)
        profile = json.loads(row['sandbox_policy'])
        if row['approval_mode']!='never' or not Path(row['cwd']).is_dir():
            return False
        with database(STATE) as db:
            if db.execute('SELECT 1 FROM thread_dynamic_tools WHERE thread_id=? LIMIT 1',(tid,)).fetchone():
                return False
        with rollout(tid).open('rb') as f:
            size=os.fstat(f.fileno()).st_size
            start=tail_start(f,size)
            f.seek(start)
            ctx=None
            for line in f:
                if b'"turn_context"' in line[:160] and line.endswith(b'\n'):
                    obj=json.loads(line)
                    if obj.get('type')=='turn_context':
                        ctx=obj['payload']
        if not ctx or ctx.get('turn_id')!=latest_turn['turn_id']:
            return False
        sandbox=ctx.get('sandbox_policy') or {}
        mode=sandbox.get('type')
        defaults={'network_access':False}
        if mode=='workspace-write':
            defaults.update(writable_roots=[],exclude_tmpdir_env_var=False,exclude_slash_tmp=False)
        return bool(mode in ('read-only','workspace-write') and ctx.get('approval_policy')=='never'
                    and not ctx.get('active_permission_profile') and ctx.get('permission_profile')==profile
                    and row['model'] and ctx.get('model')==row['model'] and paths_match(ctx.get('cwd'),row['cwd'])
                    and {**defaults,**sandbox}==dict(defaults,type=mode) and standard_profile(mode,profile,row['cwd']))
    except (IndexError, KeyError, ValueError, TypeError, OSError, sqlite3.Error):
        return False
