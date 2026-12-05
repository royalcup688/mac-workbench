"""从工作台项目和事项解析目标，不接受浏览器指定的对话编号。"""
import contextlib
import json
import hashlib
import sqlite3
import subprocess
import logging
import os
from pathlib import Path
import re
import threading
import time
import uuid

import 流程 as flow
import 工作台对话 as chats
from 对话接续 import Session, NotSent, QueueChanged
from 工作台文件 import write_json, reply_items, reply_round, waiting_fields

guard = threading.RLock()
OPEN = '/usr/bin/open'
ACTIVE = ('pending', 'unknown', 'queued', 'sent')
WAKE_INTERVAL = 30
WAKE_LIMIT = 3
QUEUE_CHECK_INTERVAL = 60
MISSING_GRACE = 120
RECEIPT_SCAN_VERSION = 2  # 第一版的 checkedEvents=True 还没核对坏行里的回执号。
last_wake = {}
recent_queue_checks = {}
maintenance_errors = {}
last_lookup = {}
REPLY_MAX = 12000
DIRECT = '直接发给Codex'
EDITED_NOTICE = '这条回复在 Codex 里改过才送达，以上面对话里显示的为准。'


@contextlib.contextmanager
def delivery_lock():
    # 同一个后台的请求依次办理；重启交叠时，两个进程也不能同时登记和发件。
    with guard, flow.locked(flow.BASE/'随手回复.json', lock_name='.工作台回复.lock'):
        yield


def reply_error(text, optional=False):
    if isinstance(text, str) and len(text) > REPLY_MAX:
        return f'这条回复有 {len(text)} 字，最多 {REPLY_MAX} 字，请缩短后再试。'
    if not isinstance(text, str) or (not optional and not text.strip()):
        return '请先写要回复的内容。'
    return ''


def pending(task):
    # 和「现在」清单用同一份判断：清单上有的事，这里就有回复入口
    return [item if item is not None else {'事项':prompt,'类型':'决定','建议':task.get('建议', [])}
            for item, prompt in reply_items(task, time.time(), flow.ASSISTANT)]


def group_key(item, target):
    # 相同项目、同名 Chrome 窗口、同店铺、同一类后台及登录动作均须一致。
    q=item['事项']
    window=re.match(r'^\s*(?:请)?在\s*(?:已打开的\s*)?Chrome\s*窗口\s*[「“"]?([A-Za-z0-9][\w.-]*)',q,re.I)
    store=re.search(r'登录\s*[「“"]?([\w.-]+(?:旗舰店|专营店|专卖店))',q)
    platform=next((p for p in ('千牛','测试后台') if p in q),None)
    if window and store and platform and item['类型']=='决定' and not re.search(r'退款|支付|下单|验证码|审批|并且|并登录|切换账号',q):
        # 仅把纯登录说明归并。含其他动作或多个目标时保持独立。
        rest=q[window.end():]
        if re.fullmatch(r'[」”"]?\s*登录\s*[「“"]?'+re.escape(store[1])+r'[」”"]?\s*[，,。]?\s*(?:看到|进入)(?:千牛(?:商家)?后台|测试后台)(?:后回复已登录)?[。！!\s]*',rest):
            return ['login',target['path'],window[1],store[1],platform]
    return ['item',target['path'],target['key'],q, target.get('iid', '')]


def send_block(mode, status, session, state):
    if mode != DIRECT:
        return '当前设置只允许复制或打开对话。'
    if state not in (None, 'failed', 'stopped', 'cancelled'):
        return '这件事已经发过一条回复，请先看它送到哪一步了。'
    if status == 'archived':
        return '这条对话已经归档，不能在这里回复。'
    if status == 'missing':
        return '找不到这条 Codex 对话，可能已被删除，不能在这里回复。'
    if not session or status == 'unbound':
        return '工作台认不准这件事是哪条 Codex 对话，不能在这里回复。请到 Codex 里回复。'
    if status == 'unavailable':
        return '暂时确认不了这条对话还能不能回复，请稍后再试。'
    return ''


def task_status(task):
    return 'unbound' if task.get('对话归属待核') else chats.status(task.get('Codex对话'))


def needs_task_id(target, task, tasks):
    return not target.get('tid') and any(
        other is not task and other['名称'] == task['名称'] and
        any(i['事项'] == target.get('issue') for i in pending(other)) for other in tasks)


def binding(tid):
    # 页面回传的是版本，用来拦住换绑。不能用这个值查找对话。
    return hashlib.sha256(('workbench-binding:' + (tid or '')).encode()).hexdigest()


def item_target(project, task, item, fields):
    return {'path':project, 'key':chats.task_key(task), 'issue':item['事项'],
            'epoch':reply_round(task,item), 'tid':fields['tid'], 'iid':fields['iid'],
            'binding':binding(task.get('Codex对话'))}


def forms(project, task, mode=DIRECT, status=None, tasks=()):
    key=chats.task_key(task)
    status = status if status is not None else task_status(task)
    out=[]
    for item in pending(task):
        issue=item['事项']
        fields = waiting_fields(task, item)
        target=item_target(project,task,item,fields)
        records = task.get('工作台回复', {})
        slot = flow.reply_slot(issue, fields['iid'])
        legacy = records.get(issue, {})
        delivery = records.get(slot, {}) or (legacy if 'iid' not in legacy else {})
        delivery=records.get(delivery.get('ref'),delivery)
        state=delivery.get('state')
        if state in ('sent','answered') and task.get('进度版本',0)!=delivery.get('version'):
            continue
        g=group_key(item,target)
        shortcut='接着做' if item['类型']=='观察' else ('已登录' if g[0]=='login' else '')
        if not shortcut and re.search(r'请.{0,80}登录|登录后回复',issue) and not re.search(r'密码|验证码|支付|下单|退款',issue):
            shortcut='已登录'
        if not shortcut and re.search(r'回复[“「]开始[」”]|是否开始',issue):
            shortcut='开始'
        choices=[shortcut] if shortcut else []
        if not choices and re.search(r'是否同意|同意.{0,10}吗[？?]',issue):
            choices=['同意','暂缓']
        reason = send_block(mode, status, task.get('Codex对话'), state)
        out.append({**fields, 'canSend': not reason, 'blockReason': reason,
                    'target':target,'group':g,'shortcut':shortcut,'choices':choices,'state':state,'notice':delivery.get('notice','')})
    ambiguous_task = sum(chats.task_key(t) == key for t in tasks) > 1
    targets = [f['target'] for f in out]
    for form in out:
        target = form['target']
        if ambiguous_task or targets.count(target) > 1 or needs_task_id(target, task, tasks):
            form.update(canSend=False, blockReason='找不到唯一对应的任务或事项，请刷新。')
    return out


def decorate(project,data,mode=DIRECT):
    tasks = chats.all_tasks(data)
    for task in tasks:
        status = task_status(task)
        options = forms(project, task, mode, status, tasks)
        task['_chat'] = {'status': status, 'forms': options}


def target_task(target, data):
    if not target.get('key') and not target.get('tid'):
        raise NotSent('缺少任务编号，请刷新。')
    matches = [t for t in chats.all_tasks(data)
               if ('key' not in target or chats.task_key(t) == target['key'])
               and ('tid' not in target or (t.get('任务编号') or '') == target['tid'])]
    if len(matches) != 1:
        raise NotSent('任务编号对不上或不唯一，请刷新再选。')
    return matches[0]


def resolve(target, projects):
    if not isinstance(target,dict) or not isinstance(target.get('path'),str) or target['path'] not in projects:
        raise NotSent('项目已变动，请刷新。')
    if set(target) - {'path','key','tid','iid','issue','epoch','binding'}:
        raise NotSent('只能按项目和任务选择对话。')
    path=Path(target['path'])/flow.FILE_NAME
    data=flow.load(path)
    return path,data,target_task(target, data)


def chat_page(body, projects):
    with guard:
        _,_,t=resolve(body.get('target'),projects)
        tid=t.get('Codex对话')
        if 'binding' in body['target'] and body['target']['binding'] != binding(tid):
            raise NotSent('这件事已换成另一个 Codex 对话在办，稍等几秒这里会换成新的那条。')
        if not tid or t.get('对话归属待核'):
            raise NotSent('没绑上唯一的对话。')
        before=body.get('before')
        if before is not None and (type(before)!=int or before<0):
            raise NotSent('对话页码无效。')
        try:
            return {'ok':True,**chats.history(tid,before)}
        except (OSError,sqlite3.Error,ValueError):
            return {'ok':False,'msg':'暂时读不到这条对话的记录，请稍后再试。'}


def record(t, issue, receipt, state, notice=''):
    records=t['工作台回复']
    entry=records.get('回执/'+receipt) or records[issue]
    if entry['id']!=receipt:
        raise ValueError('任务回复记录已变化。')
    entry.update(state=state,notice=notice)
    # 事项再次提问时流程会清掉旧轮次的入口。独立编号的原回执继续核对。
    for slot in records.values():
        if slot.get('ref')=='回执/'+receipt:
            slot.update(state=state,notice=notice)
    if state in ('sent','answered','stopped') and not entry.get('logged') and 'step' in entry:
        suffix = '（在 Codex 里改过）' if entry.get('edited') else ''
        t['步骤'][str(entry['step'])]['记录'].append([round(time.time()),'你在工作台回复：'+entry['text']+suffix])
        entry['logged']=True


def mark(targets, projects, receipt, state, notice='', queue_id=None):
    opened = {}
    if state=='queued':
        _, _, task = resolve(targets[0], projects)
        entry = task['工作台回复']['回执/'+receipt]
        opened = {'session':entry['session']}
        wake(opened)
    for target in targets:
        path=Path(target['path'])/flow.FILE_NAME
        with flow.locked(path):
            _,data,t=resolve(target,projects)
            record(t, flow.reply_slot(target['issue'], target['iid']), receipt, state, opened.get('notice') or notice)
            t['工作台回复']['回执/'+receipt].update(opened)
            if queue_id:
                t['工作台回复']['回执/'+receipt]['queueId'] = queue_id
            flow.save(path,data)


def verify_items(targets, projects, tid, receipt):
    for target in targets:
        _, data, task = resolve(target,projects)
        if task.get('Codex对话')!=tid or task.get('对话归属待核'):
            raise NotSent('这件事已换对话或归属待核，回复没有排队。')
        slot = flow.reply_slot(target['issue'],target['iid'])
        if task.get('工作台回复',{}).get(slot,{}).get('ref')!='回执/'+receipt:
            raise NotSent('这件事已换了一轮，回复没有排队。')
        current = [item_target(target['path'],task,i,waiting_fields(task,i)) for i in pending(task)]
        if current.count(target)!=1 or needs_task_id(target,task,chats.all_tasks(data)):
            raise NotSent('这件事已办结或换了一轮，回复没有排队。')


@contextlib.contextmanager
def progress_locks(paths):
    with contextlib.ExitStack() as locks:
        try:
            for path in sorted({Path(p).parent.resolve()/flow.FILE_NAME for p in paths}):
                locks.enter_context(flow.locked(path))
        except flow.ReadError as exc:
            raise NotSent('没发出去，可以再发一次。项目进度正在更新，请稍后再试。') from exc
        yield


def deferred_path(path, task_key, receipt):
    key = json.dumps([str(path.parent.resolve()), task_key, receipt]).encode()
    return flow.BASE/'待补回复'/hashlib.sha256(key).hexdigest()


def send_group(body, projects, mode=DIRECT):
    text=body.get('text')
    targets=body.get('targets')
    error = reply_error(text)
    if error:
        raise NotSent(error)
    if not isinstance(targets,list) or not 1<=len(targets)<=30:
        raise NotSent('请重新选择等待事项。')
    checked = []
    for target in targets:
        if not isinstance(target, dict):
            raise NotSent('请重新选择等待事项。')
        target = dict(target)
        for key in ('tid', 'iid'):
            if key in body:
                if key in target and body[key] != target[key]:
                    raise NotSent('所选任务或事项的编号对不上，请刷新再选。')
                target[key] = body[key]
        checked.append(target)
    targets = checked
    members={}
    receipts={}
    accepted=[]
    unsure = refused = late = 0

    def note(targets_for_thread, receipt, state, notice, queue_id):
        try:
            mark(targets_for_thread, projects, receipt, state, notice, queue_id)
            return True
        except Exception:
            logging.exception('回复结果暂时没记上，回执 %s 状态 %s', receipt, state)
            # 项目锁可能仍在别人手里。保留已知结果，维护时按原回执补进任务。
            for target in targets_for_thread:
                path = Path(target['path']) / flow.FILE_NAME
                saved = deferred_path(path, target['key'], receipt)
                outcome = dict(state=state, notice=notice)
                if queue_id:
                    outcome['queueId'] = queue_id
                try:
                    saved.parent.mkdir(exist_ok=True)
                    write_json(saved, outcome)
                except OSError:
                    logging.exception('暂时无法另存回复结果，回执 %s', receipt)
            return False

    with delivery_lock():
        group=None
        documents={}
        paths=sorted({str(resolve(t,projects)[0]) for t in targets})
        with progress_locks(paths):
            for path in paths:
                documents[path]=flow.load(path)
            for target in targets:
                path=str(Path(target['path'])/flow.FILE_NAME)
                document = documents[path]
                t = target_task(target, document)
                if target.get('binding') != binding(t.get('Codex对话')):
                    raise NotSent('没发出去：这件事已换成另一个 Codex 对话在办。请先看一眼「对话实况」里最新的几轮，再重新发。')
                tasks = chats.all_tasks(document)
                if needs_task_id(target, t, tasks):
                    raise NotSent('有同名任务在问同一句话，请按任务编号重新选择。')
                if not target.get('iid') and not (target.get('issue') and target.get('epoch')):
                    raise NotSent('缺少事项编号或原问话，请刷新再选。')
                matches = [f for f in forms(target['path'], t, mode, tasks=tasks)
                           if all(k in f['target'] and f['target'][k] == v for k, v in target.items())]
                if len(matches) != 1:
                    raise NotSent('事项编号或问话对不上，请刷新再选。')
                f = matches[0]
                if not f['canSend']:
                    raise NotSent(f['blockReason'])
                target = f['target']
                if group is not None and group!=f['group']:
                    raise NotSent('这些任务等待的事项不同。')
                group=f['group']
                tid=t.get('Codex对话')
                if target in members.get(tid,[]):
                    raise NotSent('相同事项不能重复发送。')
                members.setdefault(tid,[]).append(target)
                receipts.setdefault(tid,str(uuid.uuid4()))
                slot = flow.reply_slot(target['issue'], target['iid'])
                records = t.setdefault('工作台回复',{})
                receipt = receipts[tid]
                key = '回执/'+receipt
                records[key] = {**new_entry(tid,text,receipt), 'iid':target['iid'],
                                'step':t['当前步骤'], 'version':t.get('进度版本',0)}
                records[slot] = dict(ref=key,iid=target['iid'],state='pending',version=t.get('进度版本',0))
            for path,data in documents.items():
                flow.save(path,data)
        # 先在各任务持久登记，再请求 Codex；未确认的请求不自动重发。
        for tid,targets_for_thread in members.items():
            receipt = receipts[tid]
            state, notice, queue_id = submit(tid,text,receipt,lambda:verify_items(targets_for_thread,projects,tid,receipt),paths)
            if not note(targets_for_thread, receipt, state, notice, queue_id):
                late += 1
            if state == 'failed':
                refused += 1
                continue
            if state == 'unknown':
                unsure += 1
                continue
            accepted.append(tid)
    if len(accepted) == len(members):
        msg = '回复已发出，排队等 Codex 处理。' if len(members) == 1 else f'回复已发给 {len(members)} 条对话，排队等 Codex 处理。'
    else:
        parts = [f'{len(accepted)} 条已发出' if accepted else '',
                 f'{unsure} 条还没确认收到没有，先看那条对话，不要急着重发' if unsure else '',
                 f'{refused} 条 Codex 没收下，可以再发一次' if refused else '']
        msg = '；'.join(p for p in parts if p) + '。'
    if refused and len(members)==1 and notice:
        msg=notice
    if late and refused==len(members):
        msg += '（工作台会补记这次结果。）'
    elif late:
        msg += '（排队结果暂时没记全，工作台会自己补，请不要重发。）'
    return {'ok':len(accepted)==len(members),'msg':msg,'accepted':len(accepted),'unsure':unsure,'refused':refused,'receipts':list(receipts.values())}


def archive_safe(tid, projects):
    latest=chats.latest(tid)
    if chats.held_by_writer(tid) or chats.queued(tid) is not False or chats.status(tid)!='idle' or not latest or latest['status']!='completed':
        return False
    if any(e.get('session')==tid and e.get('state') in ACTIVE for e in load_notes().values()):
        return False
    if not chats.archive_profile_matches(tid,latest):
        return False
    for folder in projects:
        path=Path(folder)/flow.FILE_NAME
        if path.is_file():
            for task in chats.all_tasks(flow.load(path)):
                if task.get('Codex对话')==tid and task['状态']!='完成':
                    return False
                if any(e.get('session')==tid and e.get('state') in ACTIVE for e in task.get('工作台回复',{}).values()):
                    return False
    with chats.database(chats.STATE) as db:
        if db.execute('SELECT 1 FROM thread_spawn_edges WHERE parent_thread_id=? LIMIT 1',(tid,)).fetchone():
            return False
    # 保留会继续在同一对话触发的定时任务。
    for p in (chats.HOME/'automations').glob('*/automation.toml'):
        if tid in p.read_text('utf-8'):
            return False
    sess=Session(tid)
    try:
        sess.connect()
        if chats.held_by_writer(tid) or chats.queued(tid) is not False or chats.latest(tid)!=latest:
            return False
        sess.rpc('thread/archive',{'threadId':tid})
        return bool(chats.thread(tid)['archived'])
    finally:
        sess.close()


@contextlib.contextmanager
def maintenance_item(key):
    try:
        yield
    except (flow.ReadError, NotSent, OSError, ValueError, KeyError, TypeError, sqlite3.Error, EOFError) as exc:
        problem = (type(exc).__name__,str(exc))
        if maintenance_errors.get(key)!=problem:
            logging.warning('工作台对话维护暂缓 %s：%s',key,problem[1])
            maintenance_errors[key]=problem
    else:
        if maintenance_errors.pop(key,None):
            logging.info('工作台对话维护已恢复 %s',key)


def maintain(projects):
    with maintenance_item('随手回复'), delivery_lock():
        now = time.time()
        for key, (at, _) in list(recent_queue_checks.items()):
            if not 0 <= now-at < QUEUE_CHECK_INTERVAL:
                del recent_queue_checks[key]
        maintain_notes()
    for path in { Path(folder).resolve()/flow.FILE_NAME for folder in projects }:
        if not path.is_file():
            continue
        with maintenance_item(str(path)):
            for task in chats.all_tasks(flow.load(path)):
                with maintenance_item((str(path),chats.task_key(task))), delivery_lock():
                    maintain_task(path, task, projects)


def maintain_task(path, task, projects):
    tid=task.get('Codex对话')
    if not tid:
        hint=task.get('待核对话命令')
        label=(str(path),chats.task_key(task))
        if hint and last_lookup.get(label)!=hint['time'] and time.time()-hint['time']>=6:
            # 等命令结束并写入正式记录再匹配；相同线索不会每隔几秒重扫。
            matched=chats.trace_match(path.parent,hint['args'],hint['time'])
            if matched or time.time()-hint['time']>90:
                last_lookup[label]=hint['time']
            if matched:
                with flow.locked(path):
                    fresh=flow.load(path)
                    t=next((v for v in chats.all_tasks(fresh) if chats.task_key(v)==label[1]),None)
                    if t and t.get('待核对话命令')==hint and chats.bind(t,matched):
                        flow.save(path,fresh)
        return
    pending_archive=task.get('对话归档')=='待归档' and task['状态']=='完成'
    uncertain=any(r.get('id') and r.get('state') in ACTIVE for r in task.get('工作台回复',{}).values())
    if not pending_archive and not uncertain:
        return
    archived=False
    archive_reason=''
    if pending_archive and not uncertain:
        try:
            row=chats.thread(tid)
        except (OSError, sqlite3.Error):
            row=None
        archived=bool(row and row['archived'])
        if row and not archived and not task.get('对话归属待核'):
            try:
                same_volume=Path(row['rollout_path']).stat().st_dev==(chats.HOME/'archived_sessions').stat().st_dev
            except OSError:
                same_volume=False
            if same_volume:
                archived=archive_safe(tid,projects)
            else:
                archive_reason='原记录与归档目录不在同一已挂载磁盘，Codex 无法安全归档。'
    updates = receipt_updates(task, path) if uncertain else []
    if not updates and not archive_reason and not archived:
        return
    with flow.locked(path):
        fresh=flow.load(path)
        current=next((t for t in chats.all_tasks(fresh) if chats.task_key(t)==chats.task_key(task)),None)
        if current and current.get('Codex对话')==tid:
            changed=False
            applied = []
            for key, old, update, deferred in updates:
                entry=current.get('工作台回复',{}).get(key)
                if entry==old:
                    entry.update(update)
                    record(current,key,entry['id'],entry['state'],entry.get('notice',''))
                    if deferred:
                        applied.append(deferred)
                    changed=True
            if archive_reason:
                current['对话归档']='保留原对话';current['归档说明']=archive_reason;changed=True
            if archived:
                current['对话归档']='已归档';changed=True
            if changed:
                flow.save(path,fresh)
                for deferred in applied:
                    deferred.unlink(missing_ok=True)


def new_entry(tid, text, receipt):
    try:
        st = chats.rollout(tid).stat()
        offset, inode = st.st_size, st.st_ino
    except (OSError, ValueError, sqlite3.Error):
        offset, inode = 0, None
    return dict(file=inode, id=receipt, text=text, state='pending', session=tid, created=time.time(),
                offset=offset, checkedEvents=RECEIPT_SCAN_VERSION)


def submit(tid, text, receipt, verify_target, paths):
    with contextlib.closing(Session(tid)) as session:
        try:
            session.connect()
        except NotSent as exc:
            return 'failed', str(exc), None
        except Exception:
            return 'failed', '没能连到 Codex，回复还没排队，可以重发。', None
        # 外层已持有回复锁。连接建好后按项目路径顺序拿锁，入队完成后释放，再记结果。
        try:
            with progress_locks(paths):
                verify_target()
                try:
                    identifier = session.add(text, receipt)
                except NotSent:
                    raise
                except Exception:
                    return 'unknown', '还不确定发出没有，工作台会自动确认，请先别重发。', None
                return 'queued', '', identifier
        except NotSent as exc:
            return 'failed', str(exc), None
        except (OSError,ValueError,flow.ReadError,sqlite3.Error):
            return 'failed', '提交前没能核实这件事，回复没有排队。请刷新后再发。', None


def wake(entry):
    now = time.time()
    if entry.get('attempts',0)>=WAKE_LIMIT or now-entry.get('lastOpen',0)<WAKE_INTERVAL:
        return
    try:
        tid = entry['session']
        if chats.held_by_writer(tid):
            return
        if now-last_wake.get(tid,0)<WAKE_INTERVAL:
            return
        last_wake[tid]=now
        entry.update(attempts=entry.get('attempts',0)+1, lastOpen=now)
        subprocess.run([OPEN, '-g', 'codex://threads/'+tid], timeout=3, check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        entry['notice'] = '没能让 Codex 自动打开这条对话。请在 Codex 里点开它，它就会接着处理你的回复。'


def check_record(entry):
    """用回执认送达，用轮次认结束；保留改过文字、读不全记录的证据。"""
    tid = entry['session']
    path = chats.rollout(tid)
    with path.open('rb') as f:
        stat = os.fstat(f.fileno())
        size = stat.st_size
        start = entry.get('offset',0)
        if (start>size or entry.get('file') not in (None,stat.st_ino)
                or (entry.get('checkedEvents')!=RECEIPT_SCAN_VERSION and entry['state']!='sent')):
            # 旧游标可能跳过了坏行或改过文字的送达记录。分批重新核对一次。
            start=0
            entry.pop('scanTurn', None)
        entry['checkedEvents'] = RECEIPT_SCAN_VERSION
        entry['offset'] = start
        entry['file'] = stat.st_ino
        for end, evt in chats.lines(f,start,size,tid,chats.WINDOW,receipt=entry['id'].encode(),
                                    reply_length=len(entry['text'])):
            entry['offset'] = end
            if not evt:
                continue
            kind = evt['kind']
            if kind=='unreadable':
                entry['unreadableEvent'] = True
                entry.pop('scanTurn', None)
            elif kind=='task_started':
                entry['scanTurn'] = evt.get('turn')
            elif kind=='message' and evt['role']=='你' and evt.get('client')==entry['id']:
                edited = evt['text']!=entry['text']
                entry.update(turn=evt.get('turn') or entry.get('scanTurn'), state='sent',
                             edited=edited, notice=EDITED_NOTICE if edited else '')
            elif kind in ('task_complete','turn_aborted'):
                if evt.get('turn')==entry.get('scanTurn'):
                    entry.pop('scanTurn', None)
                if entry.get('turn') and evt.get('turn')==entry['turn']:
                    entry.update(state='answered' if kind=='task_complete' else 'stopped',
                                 notice=EDITED_NOTICE if entry.get('edited') else '')
                    break
        return entry['offset'] == size


def queue_contains(tid, receipt):
    try:
        with chats.database('queue_1.sqlite') as db:
            rows = db.execute('SELECT payload_json FROM queued_items WHERE thread_id=?', (tid,))
            for row in rows:
                payload = json.loads(row[0])
                if not isinstance(payload, dict):
                    break
                if 'clientUserMessageId' in payload:
                    client = payload['clientUserMessageId']
                elif 'client_user_message_id' in payload:
                    client = payload['client_user_message_id']
                else:
                    break   # 不认识的写法交给 Codex 自己查，不能算作不在队里。
                if client == receipt:
                    return True
            else:
                return False
    except (OSError, sqlite3.Error, ValueError, TypeError):
        pass
    try:
        with contextlib.closing(Session(tid)) as session:
            session.connect()
            return bool(session.find(receipt))
    except (NotSent, OSError, ValueError, EOFError, KeyError, sqlite3.Error, TimeoutError):
        return None


def check_queue(entry, now):
    last = entry.get('lastCheck')
    if last is not None and 0 <= now-last < QUEUE_CHECK_INTERVAL:
        return False, None
    # 同一回执可能记在多个事项上，项目被锁住时也可能暂时记不上本次查询。
    key = (entry['session'], entry['id'])
    cached = recent_queue_checks.get(key)
    if cached is None or not 0 <= now-cached[0] < QUEUE_CHECK_INTERVAL:
        cached = recent_queue_checks[key] = (now, queue_contains(*key))
    entry['lastCheck'] = cached[0]
    return True, cached[1]


def confirm_missing(entry, caught_up, checked, present, now):
    try:
        latest = chats.latest(entry['session']) if caught_up and not entry.get('unreadableEvent') and not entry.get('seenClient') else {}
    except (OSError, ValueError, sqlite3.Error):
        latest = {}
    idle = latest.get('status') in ('completed','interrupted')
    turn = [latest.get('turn_id'), latest.get('started'), latest.get('status')]
    if not idle or (checked and present is None) or entry.get('idleTurn') != turn:
        entry.pop('idleMissingSince', None)
    entry['idleTurn'] = turn
    if idle and present is False:
        since = entry.setdefault('idleMissingSince', now)
        if now-since >= MISSING_GRACE:
            entry.update(state='failed', notice='这条回复已不在排队里，对话里也没看到它，可能在 Codex 里被删掉了。请先看一眼上面的对话，确实没有再重发。')


def reconcile(entry, maintenance=False):
    if entry.get('state') not in ACTIVE:
        return
    now = time.time()
    checked = False
    present = None
    if maintenance and entry['state']!='sent':
        checked, present = check_queue(entry, now)
    # 先查队列，再读记录。Codex 可能刚取走这条回复并写进了对话。
    try:
        caught_up = check_record(entry)
    except (OSError, ValueError, sqlite3.Error):
        caught_up = False
    if not maintenance or entry['state'] not in ('pending','unknown','queued'):
        return
    was_queued = entry['state']=='queued' or entry.get('wasQueued') or entry.get('queueId')
    if present is True:
        recovered = entry['state']!='queued'
        entry.update(state='queued', wasQueued=True)
        entry.pop('missingFromQueue', None)
        entry.pop('idleMissingSince', None)
        if recovered:
            entry['notice'] = ''
            wake(entry)
    elif present is False:
        if was_queued:
            entry['wasQueued'] = True
        entry.update(state='unknown', missingFromQueue=True,
                     notice='回复已不在排队里，正在确认 Codex 收到没有。' if was_queued else
                            '还没在排队里看到这条回复，正在确认，请先别重发。')
    elif entry['state']=='pending':
        entry.update(state='unknown', notice='还不确定发出没有，工作台会自动确认，请先别重发。')

    if entry.get('missingFromQueue'):
        confirm_missing(entry, caught_up, checked, present, now)
    elif entry['state']=='queued' and now-entry.get('created',0)>=WAKE_INTERVAL:
        wake(entry)


def receipt_updates(task, path):
    updates=[]
    for key, entry in task.get('工作台回复',{}).items():
        if entry.get('state') in ACTIVE and entry.get('id'):
            update=dict(entry)
            update.setdefault('session',task.get('Codex对话'))
            saved = deferred_path(path, chats.task_key(task), entry['id'])
            try:
                outcome = json.loads(saved.read_bytes())
            except FileNotFoundError:
                saved = None
            else:
                if update['state'] in ('pending','unknown'):
                    update.update(outcome)
                elif outcome.get('queueId'):
                    update['queueId'] = outcome['queueId']
            reconcile(update,maintenance=True)
            if update!=entry or saved:
                updates.append((key,entry,update,saved))
    return updates


def load_notes():
    path = flow.BASE/'随手回复.json'
    try:
        notes = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    except (OSError,ValueError) as exc:
        raise NotSent('随手回复记录暂时读不了，请检查原文件。') from exc
    if not isinstance(notes, dict):
        raise NotSent('随手回复记录读不全，请先检查原文件。')
    return notes


def save_notes(notes):
    write_json(flow.BASE/'随手回复.json', notes)


def maintain_notes():
    notes = load_notes()
    changed = False
    for entry in notes.values():
        if entry.get('state') in ACTIVE:
            old = dict(entry)
            reconcile(entry, maintenance=True)
            changed |= entry != old
    if changed:
        save_notes(notes)


def live_target(target, projects, snapshot, writing=False):
    if not isinstance(target,dict):
        raise NotSent('请在清单里选择这件事。')
    task = None
    if 'row' in target:
        if set(target)-{'row','binding'} or not isinstance(target['row'],str):
            raise NotSent('只能按现在清单中的条目选择。')
        snapshot = snapshot() if callable(snapshot) else snapshot
        matches = [r for r in snapshot.get('doing',[])+snapshot.get('done',[]) if r.get('kind')=='Codex'
                   and r.get('chatTarget',{}).get('row')==target['row']]
        if len(matches)!=1:
            raise NotSent('这件事已不在这台电脑的清单里，请刷新。')
        tid = matches[0]['sid']
    else:
        if set(target)-{'path','key','tid','binding'}:
            raise NotSent('只能按项目和任务选择对话。')
        _, _, task = resolve(target, projects)
        if task.get('对话归属待核'):
            raise NotSent('工作台认不准这件事是哪条 Codex 对话，不能在这里回复。请到 Codex 里回复。')
        tid = task.get('Codex对话')
    if not tid:
        raise NotSent('工作台还没认出这件事是哪条 Codex 对话，暂时不能在这里看和回。')
    if writing or 'binding' in target:
        if target.get('binding')!=binding(tid):
            raise NotSent('这件事换了对话。请先看一眼新的对话，再发送。')
    return tid, task


def free_send(body, projects, snapshot, mode):
    target, text, request_id = body.get('target'), body.get('text'), body.get('requestId')
    error = reply_error(text)
    if error:
        raise NotSent(error)
    try:
        request = uuid.UUID(request_id)
        if str(request)!=request_id or request.version!=4:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise NotSent('回复编号无效，请刷新。')
    # 同一请求永远得到同一回执。随手回复用第 5 版 UUID，和历来事项用的第 4 版分开。
    receipt = str(uuid.uuid5(uuid.NAMESPACE_URL,'local-workbench/reply/'+request_id))
    with delivery_lock():
        tid, _ = live_target(target,projects,snapshot,True)
        reason = send_block(mode,chats.status(tid),tid,None)
        notes = load_notes()
        again = receipt in notes
        if again:
            entry = notes[receipt]
            if entry['session']!=tid or entry['text']!=text:
                raise NotSent('这个回执编号已经用于另一条回复。')
            if entry['state'] in ACTIVE:
                previous = dict(entry)
                try:
                    caught_up = check_record(entry)
                except (OSError, ValueError, sqlite3.Error):
                    caught_up = False
                if entry!=previous:
                    save_notes(notes)
                if not caught_up and entry['state']=='queued':
                    return dict(ok=False, again=True, receipt=receipt, state='unknown',
                                msg=reason or '还不确定发出没有，请先别重发')
        else:
            if reason:
                raise NotSent(reason)
            entry = notes[receipt] = new_entry(tid,text,receipt)
            save_notes(notes)
            paths = [] if 'row' in target else [Path(target['path']) / flow.FILE_NAME]
            state, notice, queue_id = submit(tid,text,receipt,lambda:live_target(target,projects,snapshot,True),paths)
            entry.update(state=state, notice=notice)
            if state=='queued':
                entry['queueId'] = queue_id
                wake(entry)
            try:
                save_notes(notes)
            except OSError:
                return dict(ok=state=='queued', receipt=receipt, state=state, msg='结果暂时没记全，请不要重发。')
        state = entry['state']
        return dict(ok=not reason and state in ('queued','sent','answered'), again=again, receipt=receipt, state=state,
                    msg=reason or entry.get('notice') or LABELS[state])


LABELS = dict(pending='发送中', queued='已发出，排队等 Codex 处理。', sent='Codex 已收到，正在处理', answered='Codex 已回话',
              unknown='还不确定发出没有，请先别重发', failed='没发出去，可以再发一次', cancelled='已撤回',
              stopped='Codex 收到了，但这一轮没做完就停了')


def entries_for(tid, task, notes):
    records = list((task or {}).get('工作台回复',{}).values()) + list(notes.values())
    return {e['id']: e for e in records if isinstance(e,dict) and e.get('id') and e.get('session', (task or {}).get('Codex对话'))==tid}


def live_page(body, projects, snapshot, mode):
    tid, task = live_target(body.get('target'),projects,snapshot)
    reason = send_block(mode,chats.status(tid),tid,None)
    try:
        page = chats.read_page(chats.rollout(tid),tid,body.get('before'),body.get('after'))
        if body.get('file') not in (None,page['file']):
            raise NotSent('记录文件已变化，请重新打开这件事。')
        current = chats.latest(tid)
    except (sqlite3.Error, OSError, ValueError) as exc:
        if isinstance(exc,ValueError) and ('页码' in str(exc) or '重新打开' in str(exc) or '请选择' in str(exc)):
            raise NotSent(str(exc))
        page = {'messages':[], 'before':None, 'after':None}
        current = dict(status='unknown', activity='', started=None)
    try:
        notes = load_notes()
    except NotSent as exc:
        notes = {}
        reason = str(exc)
    entries = entries_for(tid,task,notes)
    active = [e for e in entries.values() if e['state'] in ACTIVE]
    recent = sorted((e for e in entries.values() if e['state'] not in ACTIVE),
                    key=lambda e:e.get('created',0))[-20:]
    receipts = []
    for entry in active+recent:
        # 更新显示时只读；持久游标和后台唤醒由维护循环负责。
        e = dict(entry,session=tid)
        reconcile(e)
        receipts.append({k:e.get(k) for k in ('id','text','created','state','notice')})
    return dict(ok=True, **page, **current, binding=binding(tid), canSend=not reason,
                reason=reason, receipts=receipts, thread=tid)


def cancel_entry(entry):
    reconcile(entry)
    if entry['state']=='cancelled':
        return True, '已撤回，Codex 不会看到这句。'
    if entry['state'] in ('sent','answered','stopped'):
        return False, 'Codex 已经开始处理这句，撤不回了。'
    if entry['state'] not in ACTIVE:
        return False, '这条回复没有在排队。'
    try:
        with contextlib.closing(Session(entry['session'])) as sess:
            sess.connect()
            identifier = sess.find(entry['id'], entry.get('queueId'), entry['text'])
            if identifier and sess.delete(identifier):
                entry.update(state='cancelled', notice='')
                return True, '已撤回，Codex 不会看到这句。'
    except QueueChanged as exc:
        entry['notice'] = str(exc)
        return False, entry['notice']
    except Exception:
        pass
    reconcile(entry)
    if entry['state'] in ('sent','answered','stopped'):
        return False, 'Codex 已经开始处理这句，撤不回了。'
    if entry['state']=='queued':
        entry['wasQueued'] = True
    entry.update(state='unknown', notice='还不确定撤回没有，工作台会自动确认。')
    return False, entry['notice']


def cancel(body, projects, snapshot):
    with delivery_lock():
        target, receipt = body.get('target'), body.get('receipt')
        tid, task = live_target(target,projects,snapshot,True)
        notes = load_notes()
        if task and receipt in entries_for(tid,task,{}):
            path = Path(target['path'])/flow.FILE_NAME
            with flow.locked(path):
                _, data, current = resolve(target,projects)
                if current.get('Codex对话')!=tid or current.get('对话归属待核'):
                    raise NotSent('对话已变化，请重新选择。')
                entry = entries_for(tid,current,{}).get(receipt)
                if not entry:
                    raise NotSent('这条回执已变化，请刷新。')
                entry.setdefault('session',tid)
                ok, msg = cancel_entry(entry)
                for sibling in chats.all_tasks(data):
                    for key, other in sibling.get('工作台回复',{}).items():
                        if other.get('session')==tid and other.get('id')==receipt:
                            if entry.get('edited'):
                                other.update(edited=True,turn=entry['turn'])
                            record(sibling,key,receipt,entry['state'],entry.get('notice',''))
                flow.save(path,data)
        else:
            entry = entries_for(tid,None,notes).get(receipt)
            if not entry:
                raise NotSent('这件事里找不到这条回复。')
            ok, msg = cancel_entry(entry)
            save_notes(notes)
        return dict(ok=ok, msg=msg, receipt=receipt, state=entry['state'])
