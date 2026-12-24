# -*- coding: utf-8 -*-
"""
事件合约全自动下单 · 干净出口中继（Python 标准库，零第三方依赖）

为什么需要它
------------
币安事件合约没有官方 API，只能用登录态凭证调网页端私有 bapi 接口；而 Cloudflare Worker
出口是数据中心 IP，实测 https://www.binance.com/bapi/... 一律 403 Forbidden(币安 WAF)，
换 api.binance.com / api-gcp.binance.com / data-api.binance.vision 的同一路径也全部 403。
因此需要一台【非数据中心出口、且能访问币安】的服务转发下单请求：云端只把"方向/币/额度/凭证"
经 HTTPS 发到中继一次，中继转发给币安并把结果回传，凭证不落地、不写日志、不进缓存。

两种部署方式（推荐 A，电脑关机照跑）
------------------------------------
A. 云上常驻服务（Render / Railway / Fly.io / Koyeb / VPS / NAS 容器）
   1. 用本目录的 Dockerfile 建一个 Web Service（Render 可直接用 render.yaml 一键 Blueprint）；
      平台会给一个固定 https 网址，例如 https://event-contract-relay.onrender.com。
   2. 环境变量 RELAY_KEY 填一串自定义密钥(≥6位)；HOST/PORT 由 Dockerfile 或平台提供。
   3. 战绩页【设置通道】里：通道地址 = 平台给的 https 网址，通道密钥 = 同一串 RELAY_KEY。
      免费实例一般 15 分钟无请求会休眠，请用 UptimeRobot / cron-job.org 每 5 分钟 GET /ping 保活；
      想要真正零冷启动，用常驻实例或 VPS。
   4. 点【测试】确认：通道在线 + 该出口到币安可达（/probe 返回非 403/451）。

B. 自己常开的设备（电脑 / 旧手机 / 软路由，关机或断网即失效，且本机网络必须能连币安）
   1. 本文件同目录建 relay_key.txt 写入密钥，或设置环境变量 RELAY_KEY。
   2. python auto_relay.py  （默认 127.0.0.1:8787）
      另开终端：cloudflared tunnel --url http://127.0.0.1:8787
   3. 把 cloudflared 输出的 https 地址填到战绩页【通道地址】，密钥同上。

安全边界
--------
- 只接受 POST /order、POST /query 与 GET /ping、GET /probe；校验密钥后才转发；
- /order 的 url 白名单固定为 www.binance.com 的 bapi 下单端点，防止中继被当通用代理/SSRF；
- /query 仅限 www.binance.com/bapi/ 下的【只读资产/账户/订单查询】路径，显式排除所有写操作；
- 不打印/不落盘凭证、不记录请求体；只打印时间与"request"字样；
- /probe 只用无凭证的 GET 探测出口是否被风控，绝不下单；
- 建议只让平台/隧道暴露本端口，不要直接把 8787 映射到公网。
"""
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

HOST = os.environ.get('HOST', '127.0.0.1')
PORT = int(os.environ.get('PORT', '8787'))
KEY = (os.environ.get('RELAY_KEY') or
       (open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'relay_key.txt'), encoding='utf-8').read().strip()
        if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'relay_key.txt')) else ''))
ALLOWED = 'https://www.binance.com/bapi/futures/v2/private/future/event-contract/place-order'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36'
# v288 只读查询白名单：只允许币安 /bapi/ 下的私有资产/账户/订单【查询】端点。
# v290: 用户抓包证实币安 App 的余额接口在 native.bsappapi.cc / www.bsappapi.cc 域，
#       故白名单扩到这两个【币安 App 自有域】；仍严格限定 /bapi/ + /private/ + 只读关键词，
#       并显式排除一切写操作关键词。/order 下单白名单 ALLOWED 一字未动。
# v291: 抓包证实 closed-order-list 为【只读】官方结算账单接口，旧 Q_DENY 的宽泛 "close"
#       把它误拦（400 url_not_allowed）。改为只拦写操作字面 close-order/close-position，
#       放行只读的 closed-order-list；/order 下单白名单 ALLOWED 仍一字未动。
Q_PREFIX = 'https://www.binance.com/bapi/'  # 保留供历史测试/诊断引用
Q_PREFIXES = ('https://www.binance.com/bapi/', 'https://native.bsappapi.cc/bapi/', 'https://www.bsappapi.cc/bapi/')
Q_NEED = re.compile(r'[/_-](balance|asset|account|wallet|overview|user-asset|user-info|user-data|order-list|order-history|history|position|wallet-group|setting|available-symbol)', re.I)
Q_DENY = re.compile(r'(place-order|cancel|withdraw|transfer|swap|convert|close-order|close-position|create|modify|repay|redeem|subscribe)', re.I)
# v293: 行情页改用【事件合约官方指数价 K 线】(抓包 26-12-24 10_52_19.p4thor 的
#   /fapi/v1/indexPriceKlines、continuousKlines，App 画图所用，也是官方 FAQ 的结算价源)。
#   这是【公开 GET】端点，无凭证、无写操作；单独白名单：固定域 + 固定端点 + 参数白名单 +
#   交易对/周期/条数枚举，绝不变成任意 URL 代理。/order 下单白名单 ALLOWED 一字未动。
Q_KLINE_PREFIXES = ('https://www.binance.com/fapi/v1/', 'https://fapi.binance.com/fapi/v1/')
Q_KLINE_PATHS = ('indexPriceKlines', 'continuousKlines')
Q_KLINE_PAIRS = ('BTCUSDT', 'ETHUSDT')
Q_KLINE_ITVS = ('1m', '3m', '5m', '15m', '30m', '1h')


def query_kline_allowed(u):
    if not isinstance(u, str) or len(u) > 300 or ' ' in u or '\n' in u or '#' in u:
        return False
    pref = next((p for p in Q_KLINE_PREFIXES if u.startswith(p)), None)
    if not pref:
        return False
    rest = u[len(pref):]
    path, sep, qs = rest.partition('?')
    if path not in Q_KLINE_PATHS or not sep:
        return False
    try:
        params = urllib.parse.parse_qs(qs, strict_parsing=True)
    except Exception:
        return False
    allowed = {'pair', 'interval', 'limit', 'contractType', 'startTime', 'endTime'}
    if set(params) - allowed:
        return False
    if params.get('pair', [''])[0] not in Q_KLINE_PAIRS:
        return False
    if params.get('interval', [''])[0] not in Q_KLINE_ITVS:
        return False
    if path == 'continuousKlines' and params.get('contractType', [''])[0] != 'PERPETUAL':
        return False
    try:
        lim = int(params.get('limit', ['0'])[0])
    except Exception:
        return False
    return 5 <= lim <= 1000


def query_allowed(u):
    if query_kline_allowed(u):
        return True
    if not isinstance(u, str) or len(u) > 300:
        return False
    pref = next((p for p in Q_PREFIXES if u.startswith(p)), None)
    if not pref:
        return False
    path = u[len(pref):].split('?')[0]
    return ('/private/' in path and bool(Q_NEED.search(path)) and not bool(Q_DENY.search(path))
            and ' ' not in u and '\n' not in u)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # 不记录 URL/请求体（可能含密钥与登录态凭证）
        sys.stderr.write('[%s] %s\n' % (self.log_date_time_string(), 'request'))

    def _send(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _probe_binance(self):
        """只做无凭证 GET，判断本出口到币安下单接口是否被风控，绝不产生订单。"""
        t0 = time.time()
        try:
            r = urllib.request.Request(ALLOWED, method='GET', headers={
                'user-agent': UA, 'accept': 'application/json, text/plain, */*',
                'clienttype': 'web', 'origin': 'https://www.binance.com',
                'referer': 'https://www.binance.com/zh-CN/futures/event-contract'})
            with urllib.request.urlopen(r, timeout=6) as resp:
                return {'status': resp.status, 'blocked': resp.status in (403, 451) or resp.status >= 500, 'ms': int((time.time() - t0) * 1000)}
        except urllib.error.HTTPError as e:
            return {'status': e.code, 'blocked': e.code in (403, 451) or e.code >= 500, 'ms': int((time.time() - t0) * 1000)}
        except Exception:
            return {'status': 0, 'blocked': True, 'ms': int((time.time() - t0) * 1000)}

    def do_GET(self):
        p = self.path.split('?')[0]
        if p == '/ping':
            # v288: query 能力标记，云端据此判断是否需要提示用户升级通道；不是新端点、不带凭证。
            return self._send(200, {'ok': True, 'service': 'event-contract-relay',
                                   'relayReady': bool(KEY), 'query': True, 'ver': 'v288'})
        if p == '/probe':
            return self._send(200, self._probe_binance())
        return self._send(404, {'ok': False, 'error': 'not_found'})

    def _forward(self, url, method, hdrs, body, timeout=8, limit=4000):
        # 禁止中继侧伪造来源/主机头；/query 的只读账单 20 行约 6KB，故查询上限放宽到 24KB
        hdrs = {str(k): str(v) for k, v in hdrs.items() if str(k).lower() not in ('host', 'content-length', 'connection')}
        data = json.dumps(body, separators=(',', ':')).encode('utf-8') if method == 'POST' else None
        try:
            r = urllib.request.Request(url, data=data, method=method, headers=hdrs)
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return {'status': resp.status, 'body': resp.read().decode('utf-8', 'replace')[:limit]}
        except urllib.error.HTTPError as e:
            return {'status': e.code, 'body': e.read().decode('utf-8', 'replace')[:limit]}
        except Exception:
            # 错误文案可能含内部地址，统一收敛，不回传细节
            return {'status': 0, 'body': json.dumps({'success': False, 'message': 'relay upstream error'})}

    def do_POST(self):
        try:
            n = int(self.headers.get('Content-Length') or '0')
            if n <= 0 or n > 65536:
                return self._send(400, {'ok': False, 'error': 'bad_length'})
            req = json.loads(self.rfile.read(n).decode('utf-8'))
        except Exception:
            return self._send(400, {'ok': False, 'error': 'bad_json'})
        p = self.path.split('?')[0]
        if p not in ('/order', '/query'):
            return self._send(404, {'ok': False, 'error': 'not_found'})
        if not KEY or str(req.get('k') or '') != KEY:
            return self._send(401, {'ok': False, 'error': 'bad_key'})
        url = str(req.get('url') or '')
        if p == '/order' and url != ALLOWED:
            return self._send(400, {'ok': False, 'error': 'url_not_allowed'})
        if p == '/query' and not query_allowed(url):
            return self._send(400, {'ok': False, 'error': 'url_not_allowed'})
        hdrs = req.get('headers') or {}
        body = req.get('body') or {}
        method = str(req.get('method') or ('POST' if p == '/order' else 'GET')).upper()
        if (not isinstance(hdrs, dict) or not isinstance(body, dict)
                or method not in ('GET', 'POST') or (p == '/order' and method != 'POST')):
            return self._send(400, {'ok': False, 'error': 'bad_payload'})
        # v293: 公开指数价 K 线 1000 根约 130KB，单独放宽上限；私有账单/余额仍 24KB，/order 仍 4KB。
        rlimit = 4000 if p == '/order' else (240000 if query_kline_allowed(url) else 24000)
        return self._send(200, self._forward(url, method, hdrs, body,
                                             8 if p == '/order' else 6, rlimit))


if __name__ == '__main__':
    if not KEY:
        print('缺少密钥：请设置环境变量 RELAY_KEY，或在本目录创建 relay_key.txt')
        sys.exit(1)
    print('事件合约中继已启动: http://%s:%d  (密钥已配置)' % (HOST, PORT))
    if HOST == '127.0.0.1':
        print('本机模式：另开终端运行 cloudflared tunnel --url http://127.0.0.1:%d' % PORT)
    else:
        print('云端常驻模式：平台提供的 https 网址即战绩页的「通道地址」')
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
