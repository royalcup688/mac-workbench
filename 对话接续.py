"""短时连接只办理排队、撤回和归档。原对话由 Codex 自己运行。"""
import json
import os
import queue
import selectors
import socket
from pathlib import Path
import subprocess
import threading
import time

import 工作台对话 as chats


class NotSent(Exception):
    pass


class QueueChanged(ValueError):
    def __init__(self):
        super().__init__('这条回复在 Codex 里被改过，请到 Codex 里处理')


def same_text(item, text):
    parts = item.get('input')
    return (isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict)
            and parts[0].get('type') == 'text' and parts[0].get('text') == text
            and not parts[0].get('text_elements') and not parts[0].get('textElements'))


GUARD_POLICY = Path.home()/'Library/Application Support/CodexNetworkGuard/policy.json'
CALL_TIMEOUT = 20


class Session:
    def __init__(self,tid):
        self.tid=tid
        self.proc=None
        self.lines=queue.SimpleQueue()
        self.seq=0

    def connect(self):
        row=chats.thread(self.tid)
        if not row or row['archived']:
            raise NotSent('对话已归档或找不到，请重新选择。')
        env = {k:v for k,v in os.environ.items() if not k.startswith('CODEX_')}
        guard_policy=GUARD_POLICY
        if guard_policy.is_file():
            port=json.loads(guard_policy.read_text())['listen_port']
            if type(port)!=int or not 1<=port<=65535:
                raise NotSent('本机 Codex 网络保护入口无法核实。')
            try:
                with socket.create_connection(('127.0.0.1',port),timeout=2):
                    pass
            except OSError as e:
                raise NotSent('本机 Codex 网络保护暂时无法连接。') from e
            for k in ('http_proxy','https_proxy','all_proxy'):
                env[k]=env[k.upper()]=f'http://127.0.0.1:{port}'
            env['no_proxy']=env['NO_PROXY']='127.0.0.1,localhost,::1'
        cli_args=[str(chats.CLI),'app-server','--listen','stdio://','-c','sandbox_mode="read-only"']
        self.proc=subprocess.Popen(cli_args,cwd=Path.home(),env=env,stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        os.set_blocking(self.proc.stdin.fileno(), False)
        threading.Thread(target=self._read,daemon=True).start()
        self.rpc('initialize',{'clientInfo':{'name':'local_workbench','version':'1'},
                               'capabilities':{'experimentalApi':True}})
        self.send({'method':'initialized'})

    def _read(self):
        try:
            with self.proc.stdout as stream:
                for line in stream:
                    self.lines.put(json.loads(line))
        finally:
            self.lines.put(None)

    def timed_out(self):
        self.proc.kill()
        raise TimeoutError('等 Codex 回应超时。')

    def remaining(self, deadline):
        left = deadline-time.monotonic()
        if left <= 0:
            self.timed_out()
        return left

    def send(self, data, deadline=None):
        if deadline is None:
            deadline = time.monotonic()+CALL_TIMEOUT
        pending = memoryview((json.dumps(data,ensure_ascii=False)+'\n').encode())
        fd = self.proc.stdin.fileno()
        with selectors.DefaultSelector() as writable:
            writable.register(fd, selectors.EVENT_WRITE)
            while pending:
                if not writable.select(self.remaining(deadline)):
                    self.timed_out()
                try:
                    written = os.write(fd, pending)
                except BlockingIOError:
                    continue
                pending = pending[written:]
        self.remaining(deadline)

    def rpc(self,method,params,deadline=None):
        if deadline is None:
            deadline=time.monotonic()+CALL_TIMEOUT
        self.seq+=1
        self.send({'id':self.seq,'method':method,'params':params},deadline)
        while True:
            try:
                obj=self.lines.get(timeout=self.remaining(deadline))
            except queue.Empty:
                self.timed_out()
            self.remaining(deadline)
            if obj is None:
                raise EOFError('Codex 连接已结束')
            if 'id' in obj and 'method' in obj:
                self.send({'id':obj['id'],'error':{'code':-32601,'message':'此操作需要 Codex 桌面。'}},deadline)
            if obj.get('id')==self.seq and 'method' not in obj:
                if 'error' in obj:
                    raise NotSent('Codex 拒绝了这次操作。请检查对话是否已归档。')
                return obj['result']

    def add(self, text, receipt):
        item = self.rpc('thread/queue/add', {'threadId':self.tid, 'clientUserMessageId':receipt,
                         'input':[{'type':'text', 'text':text}]})['queuedSubmission']
        if (not isinstance(item.get('id'), str) or not item['id']
                or item.get('clientUserMessageId') != receipt or not same_text(item, text)):
            raise ValueError('排队回执还没核对上。')
        return item['id']

    def find(self, receipt, identifier=None, text=None):
        deadline = time.monotonic()+CALL_TIMEOUT
        params = {'threadId':self.tid}
        seen = set()
        found = None
        while True:
            page = self.rpc('thread/queue/list', params,deadline)
            if not isinstance(page, dict) or not isinstance(page.get('data'), list):
                raise ValueError('待处理回复暂时读不全。')
            for item in page['data']:
                if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not item['id']:
                    raise ValueError('待处理回复暂时读不全。')
                same_receipt = item.get('clientUserMessageId') == receipt
                if not same_receipt and not (identifier and identifier == item['id']):
                    continue
                if (found or not same_receipt or (identifier and identifier != item['id'])
                        or (text is not None and not same_text(item, text))):
                    raise QueueChanged()
                found = item['id']
            cursor = page.get('nextCursor')
            if not cursor:
                return found
            if cursor in seen:
                raise ValueError('待处理回复暂时读不全。')
            seen.add(cursor)
            params['cursor'] = cursor

    def delete(self, identifier):
        return self.rpc('thread/queue/delete', {'threadId':self.tid,
                        'queuedSubmissionId':identifier})['deleted'] is True

    def close(self):
        if self.proc:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=4)
            except (OSError,subprocess.TimeoutExpired):
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
