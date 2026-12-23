# -*- coding: utf-8 -*-
"""v275 事件合约自动下单执行器（GitHub Actions 干净出口）

云端只负责「触发 + 给任务 + 收回执」，真正的下单请求由本脚本从 Actions runner 出口发出。
实测该出口到币安下单端点 POST 返回 401 业务报文（可达），Cloudflare 出口则一律 403。

安全边界：不打印/不落盘登录态凭证与请求头；只打印账号 ID、信号时间戳、HTTP 状态与业务码；
任务来自云端 ok=-1 的幂等占位单，单笔只执行一次，回写只允许更新仍是 -1 的行。
"""
import json
import os
import sys
import urllib.request
import urllib.error

BASE = os.environ.get('CLOUD_BASE', 'https://signal.sjhy.club').rstrip('/')
RUN_ID = os.environ.get('GH_RUN_ID', '')
TOKEN = os.environ.get('GH_TOKEN', '')


def cloud(path, body=None):
    h = {'user-agent': 'event-contract-gh-executor',
         'x-gh-run-id': RUN_ID, 'x-gh-token': TOKEN,
         'accept': 'application/json'}
    d = None
    if body is not None:
        d = json.dumps(body).encode()
        h['content-type'] = 'application/json'
    r = urllib.request.Request(BASE + path, data=d,
                               method='POST' if d is not None else 'GET', headers=h)
    with urllib.request.urlopen(r, timeout=20) as f:
        return json.loads(f.read().decode() or '{}')


def place(task):
    h = dict(task.get('headers') or {})
    data = json.dumps(task.get('body') or {}, separators=(',', ':')).encode()
    r = urllib.request.Request(task['url'], data=data, method='POST', headers=h)
    try:
        with urllib.request.urlopen(r, timeout=8) as f:
            status, txt = f.status, f.read().decode('utf-8', 'replace')[:1000]
    except urllib.error.HTTPError as e:
        status, txt = e.code, e.read().decode('utf-8', 'replace')[:1000]
    except Exception as e:
        return 0, 'NET', '出口请求失败: ' + type(e).__name__, False
    try:
        j = json.loads(txt)
    except Exception:
        j = {}
    ok = bool(j.get('success') is True or j.get('code') in (0, '0', '000000') or
              (isinstance(j.get('data'), dict) and (j['data'].get('orderId') or j['data'].get('id'))))
    code = str(j.get('code') or j.get('messageCode') or '')
    msg = str(j.get('message') or j.get('msg') or txt[:100])[:120]
    return status, code, msg, ok


def main():
    if not RUN_ID or not TOKEN:
        print('缺少运行身份，拒绝执行')
        return 1
    try:
        d = cloud('/auto/gh/tasks')
    except Exception as e:
        print('拉取任务失败:', type(e).__name__)
        return 1
    tasks = d.get('tasks') or []
    print('待执行任务:', len(tasks))
    results = []
    for t in tasks:
        st, code, msg, ok = place(t)
        print('  acct=%s ts=%s status=%s ok=%s code=%s' %
              (t.get('acct_id'), t.get('sig_ts'), st, ok, code))
        results.append({'acct_id': t.get('acct_id'), 'sig_ts': t.get('sig_ts'),
                        'ok': ok, 'status': st, 'code': code, 'msg': msg})
    if results:
        try:
            r = cloud('/auto/gh/result', {'items': results})
            print('回写完成:', r.get('done'))
        except Exception as e:
            print('回写失败:', type(e).__name__)
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
