# -*- coding: utf-8 -*-
"""发票付款对比查询系统 - 独立后端（零第三方依赖，Python 3.10+）。

数据默认保存在 ./data/invoice.db；可选配置 ./data/config.json 启用钉钉机器人通知。
"""
import datetime as _dt
import http.server
import json
import os
import re
import sqlite3
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "invoice.db"
CONFIG_PATH = DATA_DIR / "config.json"


def nowstr():
    return _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def cfg_get(key, default=""):
    val = os.environ.get(key)
    if val:
        return val
    try:
        if CONFIG_PATH.exists():
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(cfg, dict) and cfg.get(key):
                return str(cfg[key])
    except Exception:
        pass
    return default


DING_CLIENT_ID = cfg_get("DING_CLIENT_ID")
DING_CLIENT_SECRET = cfg_get("DING_CLIENT_SECRET")


def db():
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT DEFAULT '')")
    return conn


def meta_get(k, default=""):
    conn = db()
    row = conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    conn.close()
    return row[0] if row and row[0] else default


def query_org():
    """独立版从 data/org.json 读取组织成员（可选，用于钉钉机器人通知匹配）。"""
    p = DATA_DIR / "org.json"
    if not p.exists():
        return {"depts": [], "users": []}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return {"depts": d.get("depts", []), "users": d.get("users", [])} if isinstance(d, dict) else {"depts": [], "users": []}
    except Exception:
        return {"depts": [], "users": []}


def ding_api_json(url, body=None, headers=None, timeout=20):
    hd = {"Content-Type": "application/json"}
    if headers:
        hd.update(headers)
    req = urllib.request.Request(
        url,
        data=(json.dumps(body).encode("utf-8") if body is not None else None),
        headers=hd,
        method=("POST" if body is not None else "GET"),
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def wb_permission(sess):
    return {"name": sess.get("name") or "本机用户", "isAdmin": True, "modules": None, "userId": "local"}


def wb_notify_allowed(sess):
    return True, wb_permission(sess)


def wb_invoice_db():
    conn = db()
    conn.execute('''CREATE TABLE IF NOT EXISTS wb_invoice_contacts (
        supplier_key TEXT PRIMARY KEY,
        supplier_name TEXT DEFAULT '',
        contact_name TEXT DEFAULT '',
        notify_user_id TEXT DEFAULT '',
        manual_contact TEXT DEFAULT '',
        auto_matched INTEGER DEFAULT 0,
        notify_status TEXT DEFAULT '未通知',
        notify_at TEXT DEFAULT '',
        notify_by TEXT DEFAULT '',
        updated_at TEXT DEFAULT ''
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS wb_notify_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT DEFAULT '',
        supplier TEXT DEFAULT '',
        notify_user_id TEXT DEFAULT '',
        notify_name TEXT DEFAULT '',
        status TEXT DEFAULT '',
        message TEXT DEFAULT '',
        sent_at TEXT DEFAULT '',
        sent_by TEXT DEFAULT ''
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS wb_invoice_shared_data (
        k TEXT PRIMARY KEY,
        v TEXT DEFAULT '',
        updated_at TEXT DEFAULT '',
        updated_by TEXT DEFAULT ''
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS wb_invoice_audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        action TEXT DEFAULT '',
        action_name TEXT DEFAULT '',
        detail TEXT DEFAULT '',
        files TEXT DEFAULT '',
        counts TEXT DEFAULT '',
        operator TEXT DEFAULT '',
        operator_uid TEXT DEFAULT '',
        created_at TEXT DEFAULT ''
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS wb_invoice_delete_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        company TEXT DEFAULT '',
        supplier TEXT DEFAULT '',
        supplier_key TEXT DEFAULT '',
        paid REAL DEFAULT 0,
        invoiced REAL DEFAULT 0,
        rows TEXT DEFAULT '[]',
        deleted_by TEXT DEFAULT '',
        deleted_uid TEXT DEFAULT '',
        deleted_at TEXT DEFAULT '',
        restored_by TEXT DEFAULT '',
        restored_at TEXT DEFAULT ''
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS wb_invoice_entities (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        company TEXT DEFAULT '',
        taxNo TEXT DEFAULT '',
        address TEXT DEFAULT '',
        bank TEXT DEFAULT '',
        account TEXT DEFAULT '',
        created_at TEXT DEFAULT '',
        created_by TEXT DEFAULT '',
        updated_at TEXT DEFAULT '',
        updated_by TEXT DEFAULT ''
    )''')
    conn.commit()
    return conn


def wb_invoice_contacts_get():
    conn = wb_invoice_db()
    conn.row_factory = sqlite3.Row
    out = {r['supplier_key']: dict(r) for r in conn.execute('SELECT * FROM wb_invoice_contacts')}
    conn.close()
    return out


def wb_invoice_contact_save(payload):
    key = str(payload.get('key') or '').strip()
    if not key:
        return {'code': 1, 'message': '缺少供应商标识'}
    supplier = str(payload.get('supplier') or '').strip()
    uid = str(payload.get('notifyUserId') or '').strip()
    manual = str(payload.get('manualContact') or '').strip()
    contact = str(payload.get('contactName') or '').strip()
    auto_matched = 1 if payload.get('autoMatched') in (True, 1, '1') else 0
    if uid:
        org = query_org()
        u = next((x for x in org.get('users', []) if str(x.get('userId')) == uid), None)
        if not u:
            return {'code': 1, 'message': '组织架构中找不到该钉钉人员'}
        contact = str(u.get('name') or contact)
    conn = wb_invoice_db()
    old = conn.execute('SELECT * FROM wb_invoice_contacts WHERE supplier_key=?', (key,)).fetchone()
    notify_status = str(old['notify_status'] or '未通知') if old else '未通知'
    notify_at = str(old['notify_at'] or '') if old else ''
    notify_by = str(old['notify_by'] or '') if old else ''
    if old and str(old['notify_user_id'] or '') != uid:
        notify_status, notify_at, notify_by = '未通知', '', ''
    conn.execute('''INSERT OR REPLACE INTO wb_invoice_contacts
        (supplier_key,supplier_name,contact_name,notify_user_id,manual_contact,auto_matched,notify_status,notify_at,notify_by,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?)''',
        (key, supplier or (str(old['supplier_name']) if old else ''), contact, uid, manual, auto_matched,
         notify_status, notify_at, notify_by, nowstr()))
    conn.commit()
    conn.close()
    return {'code': 0, 'ok': True, 'contact': wb_invoice_contacts_get().get(key, {})}


def wb_robot_code():
    return str(cfg_get('DING_ROBOT_CODE') or cfg_get('DING_CLIENT_ID') or '').strip()


def wb_robot_access_token():
    if not (DING_CLIENT_ID and DING_CLIENT_SECRET):
        raise RuntimeError('未配置钉钉应用凭证（DING_CLIENT_ID / DING_CLIENT_SECRET）')
    r = ding_api_json('https://api.dingtalk.com/v1.0/oauth2/accessToken',
                      {'appKey': DING_CLIENT_ID, 'appSecret': DING_CLIENT_SECRET})
    tok = str(r.get('accessToken') or '')
    if not tok:
        raise RuntimeError('获取钉钉应用 accessToken 失败：' + str(r.get('message') or r))
    return tok


def wb_robot_send(access_token, robot_code, user_ids, title, text):
    body = {'robotCode': robot_code, 'userIds': user_ids,
            'msgKey': 'sampleMarkdown',
            'msgParam': json.dumps({'title': title, 'text': text}, ensure_ascii=False)}
    req = urllib.request.Request(
        'https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend',
        data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'x-acs-dingtalk-access-token': access_token},
        method='POST')
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
            return json.loads(r.read().decode('utf-8', 'replace'))
    except urllib.error.HTTPError as e:
        detail = e.read().decode('utf-8', 'replace')
        try:
            j = json.loads(detail)
            code = str(j.get('code') or '')
            msg = str(j.get('message') or detail)
            detail = (msg + '（' + code + '）') if code else msg
        except Exception:
            pass
        raise RuntimeError('钉钉机器人返回 HTTP %s：%s' % (e.code, detail))


def wb_notify_allowed(sess):
    perm = wb_permission(sess)
    return bool(perm.get('isAdmin') or perm.get('modules') is None or 'finance' in (perm.get('modules') or [])), perm


def wb_invoice_notify(sess, payload):
    allowed, perm = wb_notify_allowed(sess)
    if not allowed:
        return {'code': 403, 'message': '需要财务公司权限才能发送钉钉通知'}
    items = payload.get('items') or []
    if isinstance(items, dict):
        items = [items]
    if not items:
        return {'code': 1, 'message': '没有需要通知的供应商'}
    org = query_org()
    by_id = {str(x.get('userId')): x for x in org.get('users', [])}
    groups = {}
    for it in items:
        uid = str(it.get('notifyUserId') or '').strip()
        if uid and uid in by_id:
            groups.setdefault(uid, []).append(it)
    if not groups:
        return {'code': 1, 'message': '没有可通知的钉钉人员，请先为供应商指定通知人'}
    robot_code = wb_robot_code()
    if not robot_code:
        return {'code': 1, 'message': '未配置钉钉机器人 robotCode'}
    token = wb_robot_access_token()
    sender = perm.get('name') or sess.get('name') or '财务人员'
    sent_at = nowstr()
    ok_keys, failed = [], []
    conn = wb_invoice_db()
    try:
        for uid, rows in groups.items():
            kind = str(rows[0].get('kind') or 'pni')
            title = '发票跟踪提醒：供应商欠票' if kind == 'pni' else '发票跟踪提醒：公司欠付'
            head = ('### ' + title + '\n\n' +
                    ('以下供应商已付款但尚未开票，请尽快催收发票：\n\n' if kind == 'pni'
                     else '以下供应商已开票但公司尚未付款，请安排付款：\n\n'))
            lines = []
            for it in rows:
                try:
                    amt_s = format(float(it.get('amount') or 0), ',.2f')
                except Exception:
                    amt_s = str(it.get('amount') or '-')
                lines.append('- **%s**：¥%s' % (str(it.get('supplier') or ''), amt_s))
            text = head + '\n'.join(lines) + '\n\n> 由工作台「财务发票跟踪」发起，操作人：%s' % sender
            supplier_names = '、'.join(str(x.get('supplier') or '') for x in rows)
            uname = str(by_id[uid].get('name') or '')
            try:
                res = wb_robot_send(token, robot_code, [uid], title, text)
                invalid = [str(x) for x in (res.get('invalidStaffIdList') or [])]
                flow = [str(x) for x in (res.get('flowControlledStaffIdList') or [])]
                if uid in invalid or uid in flow:
                    failed.append({'userId': uid, 'name': uname,
                                   'message': '无效接收人' if uid in invalid else '发送限流'})
                else:
                    for it in rows:
                        key = str(it.get('key') or '').strip()
                        if key:
                            ok_keys.append(key)
                            conn.execute('''INSERT OR IGNORE INTO wb_invoice_contacts
                                (supplier_key,supplier_name,contact_name,notify_user_id,manual_contact,auto_matched,updated_at)
                                VALUES(?,?,?,?,?,?,?)''',
                                (key, str(it.get('supplier') or ''), uname, uid, '',
                                 1 if it.get('autoMatched') else 0, sent_at))
                            conn.execute('''UPDATE wb_invoice_contacts SET notify_status='已通知',notify_at=?,notify_by=?
                                            WHERE supplier_key=?''', (sent_at, sender, key))
                    conn.execute('''INSERT INTO wb_notify_log(kind,supplier,notify_user_id,notify_name,status,message,sent_at,sent_by)
                                    VALUES(?,?,?,?,?,?,?,?)''',
                                 (kind, supplier_names, uid, uname, '成功',
                                  str(res.get('processQueryKey') or ''), sent_at, sender))
            except Exception as e:
                failed.append({'userId': uid, 'name': uname, 'message': str(e)})
                conn.execute('''INSERT INTO wb_notify_log(kind,supplier,notify_user_id,notify_name,status,message,sent_at,sent_by)
                                VALUES(?,?,?,?,?,?,?,?)''',
                             (kind, supplier_names, uid, uname, '失败', str(e), sent_at, sender))
        conn.commit()
    finally:
        conn.close()
    bad_uids = {f['userId'] for f in failed}
    return {'code': 0 if ok_keys else 1, 'ok': bool(ok_keys), 'sentKeys': ok_keys,
            'sentUsers': [str(by_id[u].get('name') or '') for u in groups if u not in bad_uids],
            'failed': failed, 'robotCode': robot_code,
            'message': ('已发送 %s 条通知' % len(ok_keys)) if ok_keys else '发送失败'}


# ---------- 发票跟踪：服务端共享数据（全员可见）+ 操作留痕 ----------
WB_INVOICE_KEYS = ('rawBank', 'rawInv', 'dailyBank', 'dailyInv',
                   'baseLedger', 'baseApplied', 'baseMeta', 'baseDeleted', 'rawInit')


def _wb_norm(s):
    s = str(s or '').strip()
    s = s.replace('（', '(').replace('）', ')')
    return ''.join(s.split())


def _wb_bank_key(f):
    return '%s|%s|%s|%s' % (str(f.get('serial') or ''), str(f.get('date') or ''),
                            _wb_norm(f.get('party')), str(f.get('debit') or 0))


def _wb_inv_key(v):
    num = str(v.get('invNum') or '')
    if num:
        return num
    return '%s|%s|%s|%s' % (str(v.get('company') or ''), str(v.get('date') or ''),
                            _wb_norm(v.get('seller')), str(v.get('total') or 0))


def _wb_round2(x):
    try:
        return round(float(x or 0) + 1e-9, 2)
    except Exception:
        return 0.0


def wb_invoice_data_get():
    conn = wb_invoice_db()
    rows = {r['k']: r['v'] for r in conn.execute('SELECT k,v FROM wb_invoice_shared_data')}
    conn.close()
    out = {}
    for k in WB_INVOICE_KEYS:
        raw = rows.get(k, '')
        if k in ('baseMeta', 'baseApplied'):
            try:
                d = json.loads(raw) if raw else {}
                out[k] = d if isinstance(d, dict) else {}
            except Exception:
                out[k] = {}
        elif k == 'rawInit':
            out[k] = str(raw) in ('1', 'true', 'True')
        else:
            try:
                d = json.loads(raw) if raw else []
                out[k] = d if isinstance(d, list) else []
            except Exception:
                out[k] = []
    return out


def wb_invoice_data_save(conn, data, operator, uid):
    now_s = nowstr()
    for k in WB_INVOICE_KEYS:
        v = data.get(k)
        if k == 'rawInit':
            val = '1' if v else '0'
        elif isinstance(v, (dict, list)):
            val = json.dumps(v, ensure_ascii=False)
        else:
            val = '' if v is None else str(v)
        conn.execute('INSERT OR REPLACE INTO wb_invoice_shared_data(k,v,updated_at,updated_by) VALUES(?,?,?,?)',
                     (k, val, now_s, operator or uid or ''))


def wb_invoice_audit_get(limit=60, scope=None):
    conn = wb_invoice_db()
    conn.row_factory = sqlite3.Row
    where = ''
    if scope == 'entity':
        where = " WHERE action LIKE 'entity_%'"
    elif scope == 'data':
        where = " WHERE action NOT LIKE 'entity_%'"
    rows = [dict(r) for r in conn.execute(
        'SELECT * FROM wb_invoice_audit_log' + where + ' ORDER BY id DESC LIMIT ?', (limit,))]
    conn.close()
    for r in rows:
        try:
            r['files'] = json.loads(r['files'] or '[]')
        except Exception:
            r['files'] = []
        try:
            r['counts'] = json.loads(r['counts'] or '{}')
        except Exception:
            r['counts'] = {}
    return rows


def wb_invoice_delete_log_get(limit=150):
    """每个人删除供应商的永久留痕（含基表行快照，支持逐条恢复）。"""
    conn = wb_invoice_db()
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        'SELECT * FROM wb_invoice_delete_log ORDER BY id DESC LIMIT ?', (limit,))]
    conn.close()
    for r in rows:
        try:
            r['rows'] = json.loads(r.get('rows') or '[]')
        except Exception:
            r['rows'] = []
        r['restored'] = bool(r.get('restored_at'))
    return rows


def wb_invoice_delete_log_mark_restored(conn, company, key, operator, now_s, log_id=None):
    """把匹配的删除留痕标记为已恢复。"""
    if log_id:
        conn.execute('UPDATE wb_invoice_delete_log SET restored_by=?, restored_at=? WHERE id=? AND restored_at=""',
                     (operator, now_s, log_id))
    conn.execute('''UPDATE wb_invoice_delete_log SET restored_by=?, restored_at=?
        WHERE company=? AND supplier_key=? AND restored_at=""''',
        (operator, now_s, company, key))


WB_INVOICE_ENTITY_SEED = []


def wb_invoice_entities_get():
    """发票主体助手全员共享主体列表；首次访问写入默认主体，之后按共享库为准。"""
    conn = wb_invoice_db()
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute('SELECT * FROM wb_invoice_entities ORDER BY id ASC')]
    seeded = False
    if not rows and not meta_get('wb_invoice_entities_init'):
        for it in WB_INVOICE_ENTITY_SEED:
            conn.execute('''INSERT INTO wb_invoice_entities
                (company,taxNo,address,bank,account,created_at,created_by,updated_at,updated_by)
                VALUES(?,?,?,?,?,?,?,?,?)''',
                (it['company'], it['taxNo'], it['address'], it['bank'], it['account'],
                 nowstr(), '系统默认', nowstr(), '系统默认'))
        conn.commit()
        seeded = True
        rows = [dict(r) for r in conn.execute('SELECT * FROM wb_invoice_entities ORDER BY id ASC')]
    conn.close()
    if seeded:
        meta_set('wb_invoice_entities_init', '1')
    return rows


def wb_invoice_entity_action(sess, payload):
    """发票主体共享增删改与本机迁移，全部写审计留痕（操作人 / 时间 / 动作 / 详情）。"""
    allowed, perm = wb_notify_allowed(sess)
    if not allowed:
        return {'code': 403, 'message': '需要财务公司权限才能添加或删除发票主体'}
    action = str(payload.get('action') or '').strip()
    operator = perm.get('name') or sess.get('name') or sess.get('uid') or ''
    uid = perm.get('userId') or sess.get('uid') or ''
    now_s = nowstr()
    conn = wb_invoice_db()
    try:
        if action == 'add':
            row = {k: str(payload.get(k) or '').strip() for k in ('company', 'taxNo', 'address', 'bank', 'account')}
            if not row['company'] or not row['taxNo']:
                return {'code': 1, 'message': '请填写公司名称和税号'}
            old = conn.execute('SELECT * FROM wb_invoice_entities WHERE taxNo=? OR company=?',
                               (row['taxNo'], row['company'])).fetchone()
            if old and not payload.get('overwrite'):
                return {'code': 2, 'message': '已存在「%s」，是否用新信息覆盖？' % old['company'], 'existing': dict(old)}
            if old:
                conn.execute('''UPDATE wb_invoice_entities
                    SET company=?,taxNo=?,address=?,bank=?,account=?,updated_at=?,updated_by=? WHERE id=?''',
                    (row['company'], row['taxNo'], row['address'], row['bank'], row['account'],
                     now_s, operator, old['id']))
                action_name = '发票主体覆盖'
                detail = '覆盖发票主体「%s」（税号 %s）' % (row['company'], row['taxNo'])
                counts = {'id': old['id']}
            else:
                cur = conn.execute('''INSERT INTO wb_invoice_entities
                    (company,taxNo,address,bank,account,created_at,created_by,updated_at,updated_by)
                    VALUES(?,?,?,?,?,?,?,?,?)''',
                    (row['company'], row['taxNo'], row['address'], row['bank'], row['account'],
                     now_s, operator, now_s, operator))
                action_name = '发票主体添加'
                detail = '添加发票主体「%s」（税号 %s）' % (row['company'], row['taxNo'])
                counts = {'id': cur.lastrowid}
        elif action == 'delete':
            eid = payload.get('id')
            old = conn.execute('SELECT * FROM wb_invoice_entities WHERE id=?', (eid,)).fetchone()
            if not old:
                return {'code': 1, 'message': '发票主体不存在或已被他人删除，请刷新页面'}
            conn.execute('DELETE FROM wb_invoice_entities WHERE id=?', (eid,))
            action_name = '发票主体删除'
            detail = '删除发票主体「%s」（税号 %s）' % (old['company'], old['taxNo'])
            counts = {'id': old['id']}
        elif action == 'restore_default':
            conn.execute('DELETE FROM wb_invoice_entities')
            for it in WB_INVOICE_ENTITY_SEED:
                conn.execute('''INSERT INTO wb_invoice_entities
                    (company,taxNo,address,bank,account,created_at,created_by,updated_at,updated_by)
                    VALUES(?,?,?,?,?,?,?,?,?)''',
                    (it['company'], it['taxNo'], it['address'], it['bank'], it['account'],
                     now_s, operator, now_s, operator))
            action_name = '发票主体恢复默认'
            detail = '恢复为初始发票主体（共 %s 个），原有自定义主体已清除' % len(WB_INVOICE_ENTITY_SEED)
            counts = {'restored': len(WB_INVOICE_ENTITY_SEED)}
        elif action == 'migrate_local':
            local = payload.get('items') or []
            if not isinstance(local, list) or not local:
                return {'code': 0, 'ok': True, 'skipped': True, 'message': '没有可迁移的本机数据'}
            existing = {r['taxNo'] for r in conn.execute('SELECT taxNo FROM wb_invoice_entities')}
            added = 0
            for it in local:
                if not isinstance(it, dict):
                    continue
                company = str(it.get('company') or '').strip()
                taxNo = str(it.get('taxNo') or '').strip()
                if not company or not taxNo or taxNo in existing:
                    continue
                conn.execute('''INSERT INTO wb_invoice_entities
                    (company,taxNo,address,bank,account,created_at,created_by,updated_at,updated_by)
                    VALUES(?,?,?,?,?,?,?,?,?)''',
                    (company, taxNo, str(it.get('address') or '').strip(),
                     str(it.get('bank') or '').strip(), str(it.get('account') or '').strip(),
                     now_s, operator, now_s, operator))
                existing.add(taxNo)
                added += 1
            action_name = '发票主体本机迁移'
            detail = '将本机旧版发票主体迁移到服务端共享库，新增 %s 个' % added
            counts = {'added': added}
        else:
            return {'code': 1, 'message': '未知操作：' + action}
        conn.execute('''INSERT INTO wb_invoice_audit_log
            (action,action_name,detail,files,counts,operator,operator_uid,created_at)
            VALUES(?,?,?,?,?,?,?,?)''',
            ('entity_' + action, action_name, detail, '[]',
             json.dumps(counts, ensure_ascii=False), operator, uid, now_s))
        conn.commit()
    finally:
        conn.close()
    if action == 'migrate_local':
        meta_set('wb_invoice_entities_init', '1')
    return {'code': 0, 'ok': True, 'message': detail,
            'entities': wb_invoice_entities_get(), 'logs': wb_invoice_audit_get(scope='entity')}


def wb_invoice_apply_daily(data):
    """每日增量池对比基表：已有供应商更新金额，没有的新增维护，重复导入不累加。"""
    base = list(data.get('baseLedger') or [])
    applied = dict(data.get('baseApplied') or {})
    deleted = {'%s|%s' % (str(d.get('company') or ''), str(d.get('key') or ''))
               for d in (data.get('baseDeleted') or []) if isinstance(d, dict)}
    idx = {'%s|%s' % (str(r.get('company') or ''), _wb_norm(r.get('supplier'))): r for r in base}
    stats = {'newRows': 0, 'updated': 0, 'newBank': 0, 'newInv': 0}

    def ensure(company, supplier):
        c = company or '未知公司'
        name = supplier or ''
        k = '%s|%s' % (str(c), _wb_norm(name))
        if k in deleted:
            return None
        if k not in idx:
            idx[k] = {'company': c, 'supplier': name, 'paid': 0, 'invoiced': 0,
                      'remark': '', 'date': '', 'updatedAt': ''}
            base.append(idx[k])
            stats['newRows'] += 1
        return idx[k]

    for f in (data.get('dailyBank') or []):
        k = _wb_bank_key(f)
        if applied.get(k):
            continue
        applied[k] = 1
        stats['newBank'] += 1
        try:
            debit = float(f.get('debit') or 0)
        except Exception:
            debit = 0
        if debit > 0:
            r = ensure(f.get('company'), f.get('party'))
            if r is None:
                continue
            r['paid'] = _wb_round2((r.get('paid') or 0) + debit)
            r['updatedAt'] = str(f.get('date') or '') or r.get('updatedAt', '')
            stats['updated'] += 1
    for v in (data.get('dailyInv') or []):
        k = _wb_inv_key(v)
        if applied.get(k):
            continue
        applied[k] = 1
        stats['newInv'] += 1
        try:
            amt = float(v.get('total') or 0)
        except Exception:
            amt = 0
        if amt != 0:
            r = ensure(v.get('company'), v.get('seller'))
            if r is None:
                continue
            r['invoiced'] = _wb_round2((r.get('invoiced') or 0) + amt)
            r['updatedAt'] = str(v.get('date') or '') or r.get('updatedAt', '')
            stats['updated'] += 1
    data['baseLedger'] = base
    data['baseApplied'] = applied
    bm = dict(data.get('baseMeta') or {})
    if bm.get('builtAt'):
        bm['suppliers'] = len(base)
        bm['updatedAt'] = nowstr()
        data['baseMeta'] = bm
    return stats


def wb_invoice_rebuild_base(data, source_label):
    bank = data.get('rawBank') or []
    invs = data.get('rawInv') or []
    if not bank and not invs:
        return None
    m, applied = {}, {}

    def ensure(company, supplier):
        c = company or '未知公司'
        name = supplier or ''
        k = '%s|%s' % (str(c), _wb_norm(name))
        if k not in m:
            m[k] = {'company': c, 'supplier': name, 'paid': 0, 'invoiced': 0,
                    'remark': '', 'date': '', 'updatedAt': ''}
        return m[k]

    for f in bank:
        applied[_wb_bank_key(f)] = 1
        try:
            debit = float(f.get('debit') or 0)
        except Exception:
            debit = 0
        if debit > 0:
            r = ensure(f.get('company'), f.get('party'))
            r['paid'] = _wb_round2((r.get('paid') or 0) + debit)
    for v in invs:
        applied[_wb_inv_key(v)] = 1
        try:
            amt = float(v.get('total') or 0)
        except Exception:
            amt = 0
        if amt != 0:
            r = ensure(v.get('company'), v.get('seller'))
            r['invoiced'] = _wb_round2((r.get('invoiced') or 0) + amt)
    rows = [{'company': r['company'], 'supplier': r['supplier'], 'remark': r['remark'],
             'date': r['date'], 'updatedAt': r['updatedAt'],
             'paid': _wb_round2(r['paid']), 'invoiced': _wb_round2(r['invoiced'])}
            for r in m.values()]
    data['baseLedger'] = rows
    data['baseApplied'] = applied
    data['baseDeleted'] = []
    wb_invoice_apply_daily(data)
    data['baseMeta'] = {'builtAt': nowstr(), 'source': source_label or '原始数据',
                        'suppliers': len(data.get('baseLedger') or []),
                        'rawBank': len(bank), 'rawInvs': len(invs)}
    return {'rows': len(data['baseLedger']), 'bank': len(bank), 'invs': len(invs)}


def wb_invoice_data_action(sess, payload):
    allowed, perm = wb_notify_allowed(sess)
    if not allowed:
        return {'code': 403, 'message': '需要财务公司权限才能导入或清空数据'}
    action = str(payload.get('action') or '').strip()
    data = wb_invoice_data_get()
    files, counts, result = [], {}, {}
    detail, action_name = '', ''
    now_s = nowstr()
    operator = perm.get('name') or sess.get('name') or sess.get('uid') or ''
    uid = perm.get('userId') or sess.get('uid') or ''

    if action == 'migrate_local':
        local = payload.get('data') or {}
        if any(data.get(k) for k in ('rawBank', 'rawInv', 'dailyBank', 'dailyInv', 'baseLedger')):
            return {'code': 0, 'ok': True, 'skipped': True, 'message': '服务端已有共享数据，跳过本机迁移'}
        for k in ('rawBank', 'rawInv', 'dailyBank', 'dailyInv', 'baseLedger'):
            v = local.get(k)
            if isinstance(v, list):
                data[k] = v
        applied = local.get('baseApplied')
        if isinstance(applied, dict):
            data['baseApplied'] = applied
        meta = local.get('baseMeta')
        if isinstance(meta, dict):
            data['baseMeta'] = meta
        data['rawInit'] = bool(local.get('rawInit')) or bool(data.get('baseLedger'))
        counts = {'rawBank': len(data['rawBank']), 'rawInv': len(data['rawInv']),
                  'dailyBank': len(data['dailyBank']), 'dailyInv': len(data['dailyInv']),
                  'baseLedger': len(data['baseLedger'])}
        action_name = '本机历史数据迁移'
        detail = '将本机浏览器历史数据迁移到服务端共享库（流水 %s 笔、发票 %s 张、基表 %s 家）' % (
            counts['rawBank'], counts['rawInv'], counts['baseLedger'])
    elif action == 'raw_import':
        file_list = payload.get('files') or []
        if not file_list:
            return {'code': 1, 'message': '没有上传文件'}
        added_bank = added_inv = 0
        seen_bank = {_wb_bank_key(f) for f in data['rawBank']}
        seen_inv = {_wb_inv_key(v) for v in data['rawInv']}
        for fobj in file_list:
            fname = str(fobj.get('name') or '未命名文件')
            kind = str(fobj.get('kind') or 'bank')
            rows = fobj.get('rows') or []
            if not isinstance(rows, list):
                continue
            files.append(fname)
            if kind == 'bank':
                for r in rows:
                    k = _wb_bank_key(r)
                    if k not in seen_bank:
                        seen_bank.add(k)
                        data['rawBank'].append(r)
                        added_bank += 1
            else:
                for r in rows:
                    k = _wb_inv_key(r)
                    if k not in seen_inv:
                        seen_inv.add(k)
                        data['rawInv'].append(r)
                        added_inv += 1
        data['rawInit'] = True
        rb = wb_invoice_rebuild_base(data, '原始数据导入')
        counts = {'files': len(files), 'addedBank': added_bank, 'addedInv': added_inv,
                  'rawBank': len(data['rawBank']), 'rawInv': len(data['rawInv']),
                  'baseLedger': len(data['baseLedger'])}
        action_name = '原始数据导入'
        detail = '导入 %s 个文件，新增流水 %s 笔 / 发票 %s 张；基表按全部原始数据重建，共 %s 家供应商' % (
            len(files), added_bank, added_inv, len(data['baseLedger']))
        result = {'rebuild': rb, 'addedBank': added_bank, 'addedInv': added_inv}
    elif action in ('daily_bank', 'daily_inv'):
        rows = payload.get('rows') or []
        fname = str(payload.get('file') or '')
        if fname:
            files.append(fname)
        target = data['dailyBank'] if action == 'daily_bank' else data['dailyInv']
        keyfn = _wb_bank_key if action == 'daily_bank' else _wb_inv_key
        seen = {keyfn(r) for r in target}
        added = 0
        for r in (rows if isinstance(rows, list) else []):
            k = keyfn(r)
            if action == 'daily_inv' and not str(r.get('invNum') or '').strip():
                target.append(r)
                added += 1
                continue
            if k not in seen:
                seen.add(k)
                target.append(r)
                added += 1
        data['rawInit'] = True
        stats = wb_invoice_apply_daily(data)
        counts = dict(stats, added=added, file=fname)
        action_name = '每日流水导入' if action == 'daily_bank' else '每日发票导入'
        detail = '%s%s：新增 %s 条；基表更新 %s 家（新增供应商 %s 家）' % (
            action_name, ('（%s）' % fname) if fname else '', added, stats['updated'], stats['newRows'])
        result = {'stats': stats, 'added': added}
    elif action == 'clear_daily':
        counts = {'dailyBank': len(data['dailyBank']), 'dailyInv': len(data['dailyInv'])}
        data['dailyBank'] = []
        data['dailyInv'] = []
        action_name = '清空每日明细'
        detail = '清空每日流水 %s 笔、每日发票 %s 张；原始数据池与台账基表保留' % (
            counts['dailyBank'], counts['dailyInv'])
    elif action == 'clear_all':
        counts = {'rawBank': len(data['rawBank']), 'rawInv': len(data['rawInv']),
                  'dailyBank': len(data['dailyBank']), 'dailyInv': len(data['dailyInv']),
                  'baseLedger': len(data['baseLedger'])}
        data = {k: ({} if k in ('baseApplied', 'baseMeta') else (True if k == 'rawInit' else []))
                for k in WB_INVOICE_KEYS}
        action_name = '清空全部数据'
        detail = '清空全部数据（含基表）：基表 %s 家、原始流水 %s 笔、原始发票 %s 张、每日流水 %s 笔、每日发票 %s 张' % (
            counts['baseLedger'], counts['rawBank'], counts['rawInv'], counts['dailyBank'], counts['dailyInv'])
    elif action == 'rebuild_base':
        rb = wb_invoice_rebuild_base(data, '手动重建基表')
        if not rb:
            return {'code': 1, 'message': '请先通过「原始数据导入」上传历史流水/发票'}
        counts = rb
        action_name = '重建台账基表'
        detail = '按全部原始数据重建基表：%s 笔流水 / %s 张发票，共 %s 家供应商（已删除供应商一并恢复）' % (
            rb['bank'], rb['invs'], rb['rows'])
        result = {'rebuild': rb}
    elif action == 'delete_ledger':
        key = _wb_norm(payload.get('key') or payload.get('supplier') or '')
        company = str(payload.get('company') or '').strip()
        if not key or not company:
            return {'code': 1, 'message': '缺少公司主体或供应商'}
        keep, removed = [], []
        for r in (data.get('baseLedger') or []):
            if str(r.get('company') or '') == company and _wb_norm(r.get('supplier')) == key:
                removed.append(r)
            else:
                keep.append(r)
        if not removed:
            _conn = wb_invoice_db()
            try:
                _conn.execute('''INSERT INTO wb_invoice_audit_log
                    (action,action_name,detail,files,counts,operator,operator_uid,created_at)
                    VALUES(?,?,?,?,?,?,?,?)''',
                    ('delete_ledger_failed', '删除供应商（未生效）',
                     '尝试删除「%s」下供应商「%s」未成功：该公司基表中未找到该供应商（可能已删除，或页面缓存导致公司主体/供应商名称不一致），未做任何变更' % (company, key),
                     '[]', '[]', operator, uid, now_s))
                _conn.commit()
            finally:
                _conn.close()
            return {'code': 1, 'message': '该公司台账基表中未找到该供应商，可能已被删除或页面缓存不一致；本次尝试已记入操作留痕'}
        paid = _wb_round2(sum(_wb_round2(r.get('paid')) for r in removed))
        invoiced = _wb_round2(sum(_wb_round2(r.get('invoiced')) for r in removed))
        deleted = [d for d in (data.get('baseDeleted') or []) if isinstance(d, dict)
                   and not (str(d.get('company') or '') == company and str(d.get('key') or '') == key)]
        deleted.append({'key': key, 'company': company,
                        'supplier': str(removed[0].get('supplier') or ''),
                        'paid': paid, 'invoiced': invoiced, 'rows': removed,
                        'deleted_by': operator, 'deleted_at': now_s})
        data['baseLedger'] = keep
        data['baseDeleted'] = deleted
        bm = dict(data.get('baseMeta') or {})
        if bm.get('builtAt'):
            bm['suppliers'] = len(keep)
            data['baseMeta'] = bm
        counts = {'rows': len(removed), 'paid': paid, 'invoiced': invoiced,
                  'baseLedger': len(keep), 'deleted': len(deleted)}
        action_name = '删除台账供应商'
        detail = '删除「%s」公司下供应商「%s」：移除该公司基表 %s 行，付款 ¥%s / 收票 ¥%s；仅该公司台账与欠票/欠付表移除，其他公司不受影响，全员生效（删除留痕可恢复）' % (
            company, removed[0].get('supplier') or '', len(removed), paid, invoiced)
        result = {'deleted': deleted[-1]}
        delete_log_id = None
    elif action in ('restore_ledger', 'restore_delete_log'):
        if action == 'restore_delete_log':
            log_id = int(payload.get('id') or 0)
            if not log_id:
                return {'code': 1, 'message': '缺少删除留痕记录编号'}
            _c = wb_invoice_db()
            _c.row_factory = sqlite3.Row
            rec = _c.execute('SELECT * FROM wb_invoice_delete_log WHERE id=?', (log_id,)).fetchone()
            _c.close()
            if not rec:
                return {'code': 1, 'message': '未找到该删除留痕记录'}
            if rec['restored_at']:
                return {'code': 1, 'message': '该删除记录已恢复，无需重复操作'}
            key = _wb_norm(rec['supplier_key'] or rec['supplier'])
            company = str(rec['company'] or '').strip()
            found = {'key': key, 'company': company, 'supplier': rec['supplier'],
                     'rows': json.loads(rec['rows'] or '[]')}
            delete_log_id = log_id
        else:
            key = _wb_norm(payload.get('key') or '')
            company = str(payload.get('company') or '').strip()
            delete_log_id = None
            if not key or not company:
                return {'code': 1, 'message': '缺少公司主体或供应商'}
            found, rest = None, []
            for d in (data.get('baseDeleted') or []):
                if not isinstance(d, dict):
                    continue
                if str(d.get('key') or '') == key and str(d.get('company') or '') == company:
                    found = d
                else:
                    rest.append(d)
            # 删除留痕中仍可恢复的记录作为兜底（避免清空/重建后快照丢失）
            if not found:
                _c = wb_invoice_db()
                _c.row_factory = sqlite3.Row
                rec = _c.execute('''SELECT * FROM wb_invoice_delete_log
                    WHERE company=? AND supplier_key=? AND restored_at="" ORDER BY id DESC LIMIT 1''',
                    (company, key)).fetchone()
                _c.close()
                if rec:
                    found = {'key': key, 'company': company, 'supplier': rec['supplier'],
                             'rows': json.loads(rec['rows'] or '[]')}
                    delete_log_id = rec['id']
        if not found:
            return {'code': 1, 'message': '未找到该公司已删除的供应商记录'}
        ledger = list(data.get('baseLedger') or [])
        existing = {'%s|%s' % (str(r.get('company') or ''), _wb_norm(r.get('supplier'))) for r in ledger}
        added = 0
        for r in (found.get('rows') or []):
            if company and str(r.get('company') or '') != company:
                continue
            k = '%s|%s' % (str(r.get('company') or ''), _wb_norm(r.get('supplier')))
            if k not in existing:
                ledger.append(r)
                existing.add(k)
                added += 1
        if added == 0 and ('%s|%s' % (company, key)) in existing:
            return {'code': 1, 'message': '该供应商已在台账中，无需重复恢复'}
        data['baseLedger'] = ledger
        data['baseDeleted'] = [d for d in (data.get('baseDeleted') or []) if isinstance(d, dict)
                               and not (str(d.get('company') or '') == company and str(d.get('key') or '') == key)]
        bm = dict(data.get('baseMeta') or {})
        if bm.get('builtAt'):
            bm['suppliers'] = len(ledger)
            data['baseMeta'] = bm
        counts = {'rows': added, 'baseLedger': len(ledger), 'deleted': len(data['baseDeleted'])}
        action_name = '恢复台账供应商'
        detail = '恢复「%s」公司下供应商「%s」：还原该公司基表 %s 行；该公司欠票/欠付表重新展示' % (
            company, found.get('supplier') or '', added)
        result = {'restored': {'id': delete_log_id, 'company': company, 'key': key,
                               'supplier': found.get('supplier') or '', 'rows': added}}
    else:
        return {'code': 1, 'message': '未知操作：' + action}

    conn = wb_invoice_db()
    try:
        if action == 'delete_ledger':
            conn.execute('''INSERT INTO wb_invoice_delete_log
                (company,supplier,supplier_key,paid,invoiced,rows,deleted_by,deleted_uid,deleted_at)
                VALUES(?,?,?,?,?,?,?,?,?)''',
                (company, result['deleted']['supplier'], key, paid, invoiced,
                 json.dumps(removed, ensure_ascii=False), operator, uid, now_s))
        elif action in ('restore_ledger', 'restore_delete_log'):
            wb_invoice_delete_log_mark_restored(conn, company, key, operator, now_s, delete_log_id)
        wb_invoice_data_save(conn, data, operator, uid)
        conn.execute('''INSERT INTO wb_invoice_audit_log
            (action,action_name,detail,files,counts,operator,operator_uid,created_at)
            VALUES(?,?,?,?,?,?,?,?)''',
            (action, action_name, detail, json.dumps(files, ensure_ascii=False),
             json.dumps(counts, ensure_ascii=False), operator, uid, now_s))
        conn.commit()
    finally:
        conn.close()
    return {'code': 0, 'ok': True, 'action': action, 'message': detail,
            'data': data, 'logs': wb_invoice_audit_get(),
            'deleteLogs': wb_invoice_delete_log_get(), 'result': result}



class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def _sess(self):
        who = urllib.parse.unquote(self.headers.get("X-Operator") or "")
        return {"name": who.strip() or "本机用户"}

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        sess = self._sess()
        operator = sess["name"]
        if path in ("/api/wb/invoice-data",):
            return self._json(200, {"code": 0, "allowed": True, "operator": operator,
                                    "data": wb_invoice_data_get(),
                                    "logs": wb_invoice_audit_get(scope="data"),
                                    "deleteLogs": wb_invoice_delete_log_get()})
        if path in ("/api/wb/invoice-contacts",):
            return self._json(200, {"code": 0, "allowed": True, "operator": operator,
                                    "robotCode": wb_robot_code(),
                                    "contacts": wb_invoice_contacts_get()})
        if path == "/api/org":
            return self._json(200, query_org())
        if path == "/api/health":
            return self._json(200, {"ok": True})
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        target = (WEB_DIR / rel).resolve()
        if not str(target).startswith(str(WEB_DIR.resolve())) or not target.is_file():
            self.send_error(404)
            return
        ctype = "text/html; charset=utf-8" if target.suffix == ".html" else "application/octet-stream"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        payload = self._body()
        sess = self._sess()
        if path == "/api/wb/invoice-data":
            return self._json(200, wb_invoice_data_action(sess, payload))
        if path == "/api/wb/invoice-contacts":
            return self._json(200, wb_invoice_contact_save(payload))
        if path == "/api/wb/invoice-notify":
            return self._json(200, wb_invoice_notify(sess, payload))
        return self._json(404, {"code": 404, "message": "not found"})


def main():
    port = int(os.environ.get("PORT") or 8080)
    host = os.environ.get("HOST") or "127.0.0.1"
    server = http.server.ThreadingHTTPServer((host, port), Handler)
    print("Invoice tracker running at http://%s:%s/" % (host, port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
