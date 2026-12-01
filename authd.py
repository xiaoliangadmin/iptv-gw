#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
authd.py —— 陕西移动 GITV 自动换 token 守护进程

背景（来自抓包还原）：
  1) GET  /itv/authenticationurl/<MAC12>/ygyhclient?<g>   -> 返回授权入口 portal 地址
  2) GET  /itv/authorize/<portal>/ygyhclient/<MAC12>?<g>  -> 返回 access_token（32 位）
  3) POST /itv/playauth/<portal>/?<g>  Header: Authorization: <token>
身份只靠 MAC + STBID，没有账号密码；但必须从专网 IP（100.109.x）发出。

用法（在 R5S 的容器里，或任何能走 IPTV 接口的主机上）：
    python3 authd.py --iface eth3 --push http://127.0.0.1:8088/admin/token
    python3 authd.py --src-ip <IPTV_SRC_IP> --auth-ip 111.20.43.8 --once --debug

每一步都可以单独调：
    --once      只跑一次就退出（排查用）
    --debug     打印原始 HTTP 响应
    --verify    拿到 token 后立刻用 playauth 验一次，不通过就重试
"""
import argparse, json, os, socket, http.client, time, re, random, subprocess, sys

# 设备身份一律从环境变量 / 命令行给，仓库里不保存真机 MAC、STBID 与指纹
MAC_FMT = os.environ.get('STB_MAC', 'aa:bb:cc:dd:ee:01')
STBID = os.environ.get('STB_ID', '')
# BLOB = encrytoken 接口 URL 里的 256 位 hex 设备指纹，抓包取得，每台盒子不同
BLOB = os.environ.get('ENCRY_TOKEN', '')

CFG = {'mac': MAC_FMT, 'stbid': STBID, 'blob': BLOB}
AUTH_HOST = 'sncmcc.loginauth.gitv.tv'
LIVE_HOST = 'sncmcc-live.playauth.gitv.tv'
CID_CCTV1 = '10000100000000050000000000595628'


class HConn(http.client.HTTPConnection):
    """支持绑定源地址的 HTTP 连接"""
    def __init__(self, host, port, src_ip=None, timeout=10):
        super().__init__(host, port, timeout=timeout)
        self.src_ip = src_ip

    def connect(self):
        src = (self.src_ip, 0) if self.src_ip else None
        self.sock = socket.create_connection((self.host, self.port), self.timeout, src)


def req(ip, port, host_header, path, method='GET', headers=None, body=None,
        src_ip=None, debug=False, timeout=10):
    c = HConn(ip, port, src_ip=src_ip, timeout=timeout)
    h = {'Host': host_header, 'Connection': 'close',
         'Accept-Encoding': 'identity', 'User-Agent': 'okhttp/3.8.1'}
    if headers:
        h.update(headers)
    try:
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        out = {'status': r.status, 'headers': dict(r.getheaders()), 'body': data}
    except Exception as e:
        out = {'status': 0, 'headers': {}, 'body': b'', 'err': repr(e)}
    finally:
        try: c.close()
        except Exception: pass
    if debug:
        print('  >> %s %s' % (method, path[:160]))
        print('  << %s %s' % (out['status'], out.get('err', '')))
        print('  << %s' % out['body'][:500].decode('utf8', 'ignore').replace('\n', ' '))
    return out


def g_params(product='Launcher', requests=1):
    """抓包里那套 g 参数，两个产品线各一套"""
    m = CFG['mac'].replace(':', '').upper()
    if product == 'Launcher':
        d = dict(gAppVersionCode='5170', gAppVersionName='5.1.70',
                 gProductLineCode='Launcher', gDowngrade='NONEMERGENCY')
    else:
        d = dict(gAppVersionCode='4372', gAppVersionName='4.3.72',
                 gProductLineCode='LIVOD', gDowngrade='EMERGENCY',
                 gRomVersion='0300.110.2506')
    base = dict(gAreaId='CHN', gAppChannel='DEFAULT', gSoftTermId='TERMINAL',
                gManufacturer='ZTE Corporation', gModel='ZXV10 B860C3',
                gMac=CFG['mac'], gStbId=CFG['stbid'], gOsType='android', gOsVersion='9',
                gApiLevel='28', gUserId=m, gCityCode='DEFAULT',
                gTimestamp=str(int(time.time() * 1000)), gRequests=str(requests),
                gThirdPartyCDN='0', gGroupCode='', isIty='1', verType='0')
    base.update(d)
    # 手动拼，空格用 %20，保持和真机一致的形态
    def q(v): return str(v).replace(' ', '%20').replace(':', '%3A')
    return '&'.join('%s=%s' % (k, q(v)) for k, v in base.items())


def pick(text, pats):
    for p in pats:
        m = re.search(p, text)
        if m:
            return next(g for g in m.groups() if g)
    return ''


def json_deep(obj, keys):
    """在任意层级里找第一个命中的 key"""
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and isinstance(obj[k], str) and obj[k]:
                return obj[k]
        for v in obj.values():
            r = json_deep(v, keys)
            if r: return r
    elif isinstance(obj, list):
        for v in obj:
            r = json_deep(v, keys)
            if r: return r
    return ''


def get_portal(ip, src, debug, fallback):
    m = CFG['mac'].replace(':', '').upper()
    path = '/itv/authenticationurl/%s/ygyhclient?%s' % (m, g_params('Launcher'))
    r = req(ip, 80, AUTH_HOST, path, src_ip=src, debug=debug)
    body = r['body'].decode('utf8', 'ignore')
    loc = r['headers'].get('Location', '')
    portal = pick(body + ' ' + loc, [r'(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d{2,5})',
                                     r'"(?:authenticationurl|url)"\s*:\s*"([^"]+)"'])
    if portal and '://' in portal:
        portal = pick(portal, [r'(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d{2,5})'])
    return portal or fallback


def get_access_token(ip, src, portal, debug):
    """真正的 token 在 encrytoken 接口里，不是 authorize 返回的 EncryToken"""
    m = CFG['mac'].replace(':', '').upper()
    path = '/itv/encrytoken/%s/ygyhclient/%s/gitv/5.1.70/%s?%s' % (
        portal, m, CFG['blob'], g_params('Launcher'))
    r = req(ip, 80, AUTH_HOST, path, src_ip=src, debug=debug)
    t = r['body'].decode('utf8', 'ignore')
    try:
        j = json.loads(t)
        return j.get('access_token', ''), int(j.get('expires_in', 0) or 0), j
    except Exception:
        mt = re.search(r'"access_token"\s*:\s*"([^"]+)"', t)
        return (mt.group(1) if mt else ''), 0, {}


def verify(live_ip, src, portal, token, cid, debug):
    path = '/itv/playauth/%s/?%s' % (portal, g_params('LIVOD', 2))
    body = json.dumps({"supercid": "-2", "idflag": "1", "businessType": "2",
                       "contentType": "1", "cid": cid, "tid": "-1", "playType": "2"},
                      separators=(',', ':'))
    r = req(live_ip, 80, LIVE_HOST, path, 'POST',
            {'Authorization': token, 'Content-Type': 'application/json; charset=utf-8',
             'Content-Length': str(len(body))}, body, src_ip=src, debug=debug)
    t = r['body'].decode('utf8', 'ignore')
    ok = r['status'] == 200 and ('urls' in t or 'multicastAddr' in t or 'playurl' in t)
    return ok, r['status'], t[:200]


def push(url, token, portal=''):
    from urllib.parse import urlparse
    u = urlparse(url)
    body = json.dumps({'access_token': token, 'portal': portal}, separators=(',', ':'))
    try:
        c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=8)
        c.request('POST', u.path, body=body,
                  headers={'Content-Type': 'application/json', 'Content-Length': str(len(body))})
        r = c.getresponse(); print('  [push] %s %s' % (r.status, r.read(120).decode('utf8', 'ignore')))
        c.close()
    except Exception as e:
        print('  [push] 失败', repr(e))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--mac', default=MAC_FMT)
    ap.add_argument('--stbid', default=STBID)
    ap.add_argument('--blob', default='', help='设备指纹（256 位 hex），默认读环境变量 ENCRY_TOKEN')
    ap.add_argument('--iface', default='', help='从这个接口自动取源 IP，例如 eth3')
    ap.add_argument('--src-ip', default='', help='手动指定源 IP（专网 100.109.x）')
    ap.add_argument('--auth-ip', default='', help='授权服务 IP，留空则用域名解析')
    ap.add_argument('--live-ip', default='111.20.34.223', help='playauth 服务 IP')
    ap.add_argument('--portal', default='', help='直接指定 portal，跳过第一步')
    ap.add_argument('--push', default='', help='把 token 推给服务，例如 http://127.0.0.1:8088/admin/token')
    ap.add_argument('--interval', type=int, default=3 * 3600, help='刷新间隔秒')
    ap.add_argument('--verify', action='store_true', help='拿到 token 后用 playauth 验证')
    ap.add_argument('--cid', default=CID_CCTV1)
    ap.add_argument('--once', action='store_true')
    ap.add_argument('--debug', action='store_true')
    a = ap.parse_args()

    CFG['mac'], CFG['stbid'] = a.mac, a.stbid
    CFG['blob'] = a.blob or CFG['blob']
    if not CFG['stbid'] or not CFG['blob']:
        print('[authd] 缺少设备身份：请用 --stbid / --blob 或环境变量 STB_ID / ENCRY_TOKEN 提供')
        return 2

    src = a.src_ip
    if a.iface:
        try:
            out = subprocess.check_output(['ip', '-4', '-o', 'addr', 'show', 'dev', a.iface]).decode()
            src = re.search(r'inet\s+(\d+\.\d+\.\d+\.\d+)', out).group(1)
            print('[authd] 接口 %s 源 IP = %s' % (a.iface, src))
        except Exception as e:
            print('[authd] 取 %s 的 IP 失败：%s' % (a.iface, e))

    auth_ip = a.auth_ip
    if not auth_ip:
        try:
            auth_ip = socket.gethostbyname(AUTH_HOST)
        except Exception:
            print('[authd] 域名解析失败，请用 --auth-ip 指定'); sys.exit(2)

    n = 0
    while True:
        n += 1
        print('\n[authd] 第 %d 轮 %s' % (n, time.strftime('%m-%d %H:%M:%S')))
        portal = a.portal or get_portal(auth_ip, src, a.debug, '')
        if not portal:
            print('  [x] 未取到 portal，30 秒后重试（可用 --portal 直接指定）')
            if a.once: return 1
            time.sleep(30); continue
        print('  portal = %s' % portal)
        token, exp, info = get_access_token(auth_ip, src, portal, a.debug)
        if not token:
            print('  [x] 未取到 access_token，30 秒后重试')
            if a.once: return 1
            time.sleep(30); continue
        print('  token  = %s  有效期 %s 秒  pppoeuser=%s'
              % (token, exp or '?', info.get('pppoeuser', '')))
        if a.verify:
            ok, st2, t2 = verify(a.live_ip, src, portal, token, a.cid, a.debug)
            print('  verify = %s (HTTP %s) %s' % ('OK' if ok else 'FAIL', st2, '' if ok else t2))
            if not ok:
                if a.once: return 1
                time.sleep(30); continue
        if a.push:
            push(a.push, token, portal)
        if a.once:
            return 0
        time.sleep(a.interval or max(600, int((exp or 14400) * 0.75)))


if __name__ == '__main__':
    sys.exit(main() or 0)
