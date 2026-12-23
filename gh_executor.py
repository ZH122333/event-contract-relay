# -*- coding: utf-8 -*-
"""v276 事件合约自动下单执行器（GitHub Actions 干净出口 · 7x24 常驻）

云端只负责「给任务 + 收回执」，真正的下单请求由本脚本从 Actions runner 出口发出。
实测该出口到币安下单端点 POST 返回 401 业务报文（可达），Cloudflare 出口则一律 403。
公开仓库标准 GitHub-hosted runner 免费无限分钟，单 job 上限 6 小时。

两种运行模式：
  python3 gh_executor.py --resident   常驻轮询（auto_resident.yml，cron 每 10 分钟选主续命）
  python3 gh_executor.py              一次性执行（auto_order.yml，按需 dispatch 兜底）

安全边界：不打印/不落盘登录态凭证与请求头；只打印账号 ID、信号时间戳、HTTP 状态与业务码；
任务来自云端 ok=-1 的幂等占位单，单笔由云端原子「领取」租约保证只下发一次，回写只允许
更新仍是 -1 的行。选主只比较 run id，不接触任何密钥之外的东西。
"""
import json
import os
import random
import sys
import time
import urllib.request
import urllib.error

BASE = os.environ.get('CLOUD_BASE', 'https://signal.sjhy.club').rstrip('/')
RUN_ID = os.environ.get('GH_RUN_ID', '')
TOKEN = os.environ.get('GH_TOKEN', '')
REPO = os.environ.get('GH_REPO', 'ZH122333/event-contract-relay')
RESIDENT_WF = 'auto_resident.yml'
GH_API = 'https://api.github.com'

RESIDENT_MAX_SEC = 5 * 3600 + 40 * 60  # 5h40m，留 20 分钟给 GitHub 6 小时硬限制
POLL_SEC = 12                          # 空闲轮询间隔；云端任务领取租约 60s
MASTER_CHECK_SEC = 300                 # 每 5 分钟复查是否该让出主控

RESIDENT = False


def cloud(path, body=None):
    h = {'user-agent': 'event-contract-gh-executor',
         'x-gh-run-id': RUN_ID, 'x-gh-token': TOKEN,
         'accept': 'application/json'}
    if RESIDENT:
        h['x-gh-resident'] = '1'
    d = None
    if body is not None:
        d = json.dumps(body).encode()
        h['content-type'] = 'application/json'
    r = urllib.request.Request(BASE + path, data=d,
                               method='POST' if d is not None else 'GET', headers=h)
    with urllib.request.urlopen(r, timeout=20) as f:
        return json.loads(f.read().decode() or '{}')


def gh_api(path):
    r = urllib.request.Request(GH_API + path, headers={
        'authorization': 'Bearer ' + TOKEN,
        'accept': 'application/vnd.github+json',
        'user-agent': 'event-contract-gh-executor'})
    with urllib.request.urlopen(r, timeout=12) as f:
        return json.loads(f.read().decode() or '{}')


def earlier_master():
    """返回比本 run 更早且仍在运行的 resident run id；run id 最小者为主控。"""
    me = int(RUN_ID) if RUN_ID.isdigit() else 0
    if not me:
        return None
    j = gh_api('/repos/%s/actions/workflows/%s/runs?status=in_progress&per_page=100'
               % (REPO, RESIDENT_WF))
    older = [x['id'] for x in (j.get('workflow_runs') or [])
             if x.get('status') == 'in_progress' and x.get('id', 0) < me]
    return min(older) if older else None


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


def run_once():
    """拉一次任务 → 逐笔下单 → 回写。返回本轮任务数；异常向上抛给调用方决定。"""
    d = cloud('/auto/gh/tasks')
    tasks = d.get('tasks') or []
    if not tasks:
        return 0
    print('待执行任务:', len(tasks), flush=True)
    results = []
    for t in tasks:
        st, code, msg, ok = place(t)
        print('  acct=%s ts=%s status=%s ok=%s code=%s' %
              (t.get('acct_id'), t.get('sig_ts'), st, ok, code), flush=True)
        results.append({'acct_id': t.get('acct_id'), 'sig_ts': t.get('sig_ts'),
                        'ok': ok, 'status': st, 'code': code, 'msg': msg})
    r = cloud('/auto/gh/result', {'items': results})
    print('回写完成:', r.get('done'), flush=True)
    return len(tasks)


def resident():
    if not RUN_ID or not TOKEN:
        print('缺少运行身份，拒绝执行')
        return 1
    # 选主：先查一次，随机抖动后再查一次，消除同时启动的竞态；run id 最小者胜出。
    em = earlier_master()
    if em:
        print('已有更早的常驻运行 %s，本次退出' % em, flush=True)
        return 0
    time.sleep(random.uniform(3, 8))
    em = earlier_master()
    if em:
        print('已有更早的常驻运行 %s，本次退出' % em, flush=True)
        return 0
    print('成为常驻执行器 run=%s，最长轮值 %d 秒' % (RUN_ID, RESIDENT_MAX_SEC), flush=True)
    t0 = time.time()
    last_check = 0.0
    while time.time() - t0 < RESIDENT_MAX_SEC:
        n = 0
        try:
            n = run_once()
        except Exception as e:
            print('轮询异常:', type(e).__name__, flush=True)
        now = time.time()
        if now - last_check > MASTER_CHECK_SEC:
            last_check = now
            try:
                em = earlier_master()
            except Exception as e:
                print('选主复查异常:', type(e).__name__, flush=True)
                em = None
            if em:
                print('发现更早的常驻运行 %s，让出主控' % em, flush=True)
                break
        if not n:
            time.sleep(POLL_SEC)
    print('常驻轮值结束，由后续 cron run 接管', flush=True)
    return 0


def main():
    if not RUN_ID or not TOKEN:
        print('缺少运行身份，拒绝执行')
        return 1
    try:
        run_once()
    except Exception as e:
        print('执行失败:', type(e).__name__)
        return 1
    return 0


if __name__ == '__main__':
    RESIDENT = '--resident' in sys.argv[1:]
    sys.exit(resident() if RESIDENT else main())
