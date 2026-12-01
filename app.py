#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IPTV Gateway —— 陕西移动 GITV 平台 直播 / 7天回看 / EPG 自建网关
纯标准库实现，无第三方依赖，适合在 OpenWrt docker 里跑。

路由：
  GET /                    简易索引页
  GET /diag                逐段自检（JSON）
  GET /live.m3u            直播 m3u（可被客户端直接导入）
  GET /live/<chn>.m3u8     直播 m3u8（内部换签 + 分片改写）
  GET /l/<token>/<seg>     直播分片代理
  GET /replay.m3u?date=    某天的回看节目表 m3u（每条节目一个流）
  GET /r/<token>.m3u8      回看 m3u8（内部换签 + 分片改写）
  GET /r/<token>/<seg>     回看分片代理
  GET /epg.xml             XMLTV 节目单
  GET /channels.json       原始频道列表（调试用）
"""

import base64, gzip, json, os, re, ssl, sys, time, threading, socket, subprocess
import http.client
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, urljoin
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

CST = timezone(timedelta(hours=8))
UTC = timezone.utc
ROOT = os.path.dirname(os.path.abspath(__file__))

# ---------------- 配置 ----------------
DEF = {
    "partner": "SAXYD",
    "area": "SAXYD",
    "mac": os.environ.get("STB_MAC", "aa:bb:cc:dd:ee:01"),
    "stbid": os.environ.get("STB_ID", ""),
    "model": "ZXV10 B860C3",
    "manufacturer": "ZTE Corporation",
    "apk_version": "4.3.72",
    "app_version_code": "4372",
    "rom_version": "0300.110.2506",
    "portal": "",                              # 由 authd 鉴权时动态取得
    "gitv_token": "",
    "access_token": "",
    "user_agent": "okhttp/3.8.1",
    "listen": "0.0.0.0:8080",
    "public_base": "http://192.168.2.1:8080",
    "hosts": {
        "epg": "live.epg.gitv.tv",
        "live": "saxyd-livod.dispatcher.gitv.tv",
        "loginauth": "sncmcc.loginauth.gitv.tv",
        "playauth": "sncmcc-live.playauth.gitv.tv",
    },
    "cache_ttl": 600,
    # authd 续期托管：app.py 是容器 PID1，子进程随容器启动，不再依赖 docker exec
    "authd_autostart": True,
    "authd_interval": 10800,
    "authd_iface": "eth3",
    "authd_src_ip": "",
    "authd_push": "",
    "epg_days": [-1, 0, 1],
    "replay_channels": [],       # 空 = 所有支持回看的频道
    "replay_days": 7,
    "max_programs_per_channel": 60,
    "min_live_index": 0,
}


def load_cfg():
    c = dict(DEF)
    p = os.path.join(ROOT, "config.json")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            c.update(json.load(f))
    if os.environ.get("LISTEN"):
        c["listen"] = os.environ["LISTEN"]
    if os.environ.get("PUBLIC_BASE"):
        c["public_base"] = os.environ["PUBLIC_BASE"]
    # 公开版：设备身份与专网地址支持环境变量覆盖，便于在 .env / compose 里配置
    for _k, _e in (("mac", "STB_MAC"), ("stbid", "STB_ID"),
                   ("portal", "PORTAL"), ("iptv_src_ip", "IPTV_SRC_IP")):
        if os.environ.get(_e):
            c[_k] = os.environ[_e]
    if not c.get("hosts"):
        c["hosts"] = DEF["hosts"].copy()
    return c


CFG = load_cfg()
LOCK = threading.RLock()
LOG = lambda *a: print(*a, file=sys.stderr, flush=True)


# ---------------- HTTP 基础 -------------------
def _cdn_source():
    """CDN 域名走 IPTV 专线源 IP（配合 table 101 策略路由），返回 (ip,0) 或 None"""
    ip = (CFG.get("iptv_src_ip") or "").strip()
    return (ip, 0) if ip else None


def _is_cdn(host):
    h = host or ""
    if h.startswith("dbiptv") or h.startswith("39.134.") or h.startswith("211.137."):
        return True
    for d in (CFG.get("cdn_hosts") or []):
        if h.startswith(d):
            return True
    return False


def _conn(url, timeout=20):
    p = urlsplit(url)
    sa = _cdn_source() if _is_cdn(p.hostname) else None
    if p.scheme == "https":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return http.client.HTTPSConnection(p.hostname, p.port or 443, timeout=timeout,
                                           context=ctx, source_address=sa)
    return http.client.HTTPConnection(p.hostname, p.port or 80, timeout=timeout,
                                      source_address=sa)


def req(url, method="GET", headers=None, body=None, redirect=True,
        timeout=20, max_redirects=6, read_limit=None):
    """返回 dict(status, headers, body, url, location)"""
    hdrs = {"User-Agent": CFG["user_agent"], "Accept-Encoding": "identity"}
    hdrs.update(headers or {})
    cur = url
    for _ in range(max_redirects + 1):
        p = urlsplit(cur)
        path = p.path or "/"
        if p.query:
            path += "?" + p.query
        c = _conn(cur, timeout)
        try:
            c.request(method, path, body=body, headers=hdrs)
            r = c.getresponse()
            data = r.read(read_limit) if read_limit else r.read()
        finally:
            try:
                c.close()
            except Exception:
                pass
        h = {k.lower(): v for k, v in r.getheaders()}
        if redirect and r.status in (301, 302, 303, 307, 308) and h.get("location"):
            cur = urljoin(cur, h["location"])
            continue
        return {"status": r.status, "headers": h, "body": data, "url": cur,
                "location": h.get("location")}
    return {"status": 0, "headers": {}, "body": b"", "url": cur, "location": None}


def gq(**kw):
    """GITV LIVOD 公共参数（与抓包一致）"""
    p = {
        "gAreaId": "CHN", "gAppChannel": "DEFAULT",
        "gSoftTermId": "TERMINAL", "gManufacturer": CFG["manufacturer"],
        "gModel": CFG["model"], "gMac": CFG["mac"], "gStbId": CFG["stbid"],
        "gOsType": "android", "gOsVersion": "9", "gApiLevel": "28",
        "gAppVersionCode": CFG["app_version_code"],
        "gAppVersionName": CFG["apk_version"],
        "gDowngrade": "EMERGENCY", "gProductLineCode": "LIVOD",
        "gRomVersion": CFG["rom_version"],
        "gTimestamp": str(int(time.time() * 1000)), "gRequests": "1",
        "gThirdPartyCDN": "0", "gGroupCode": "",
        "gUserId": CFG["stbid"][-12:], "isIty": "1",
        "gCityCode": "DEFAULT", "verType": "0",
    }
    p.update(kw)
    return p


def common(**kw):
    """LIVOD 请求的客户端身份参数"""
    p = {
        "version": "0.0.0.0", "apkVersion": CFG["apk_version"],
        "mac": CFG["mac"], "partnerCode": CFG["partner"],
        "userId": CFG["stbid"][-12:], "group": "",
        "gitvcsess": "0000", "gitvsess": "0000", "platform": "LIVE",
    }
    p.update(kw)
    return p


def addq(url, **kw):
    p = urlsplit(url)
    q = dict(parse_qsl(p.query, keep_blank_values=True))
    q.update({k: str(v) for k, v in kw.items()})
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), p.fragment))


def live_url(code):
    return ("http://%s/gitv_live/%s/%s.m3u8?p=GITV&area=%s"
            % (CFG["hosts"]["live"], code, code, CFG["area"]))


def back_url(code):
    return ("http://%s/gitv_live/%s/history.m3u8?p=GITV&area=%s"
            % (CFG["hosts"]["live"], code, CFG["area"]))


def b64u(s):
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def unb64u(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


# ---------------- 状态：token / 缓存 ----------------
class State:
    def __init__(self):
        self.gitv_token = CFG.get("gitv_token") or ""
        self.gitv_ts = time.time() if self.gitv_token else 0
        self.access_token = CFG.get("access_token") or ""
        self.access_exp = time.time() + 3600 if self.access_token else 0
        self.portal = CFG.get("portal") or ""   # playauth 用的 portal，必须与 token 同会话
        self.chn = None
        self.chn_ts = 0
        self.epg = {}          # (chnCode, date) -> (ts, json)
        self.streams = {}      # token -> (ts, m3u_url, base_url, segs{name:url})
        self.lock = threading.RLock()


S = State()
STATE_FILE = os.path.join(ROOT, "state.json")


def load_state():
    if not os.path.exists(STATE_FILE):
        return
    try:
        d = json.load(open(STATE_FILE, encoding="utf-8"))
        if d.get("gitv_token"):
            S.gitv_token = d["gitv_token"]
        if d.get("access_token"):
            S.access_token = d["access_token"]
        if d.get("portal"):
            S.portal = d["portal"]
        LOG("[state] 载入已保存的 token")
    except Exception as e:
        LOG("[state] 读取失败", repr(e))


def save_state():
    try:
        json.dump({"gitv_token": S.gitv_token, "access_token": S.access_token,
                   "portal": S.portal},
                  open(STATE_FILE, "w", encoding="utf-8"))
        os.chmod(STATE_FILE, 0o600)
    except Exception:
        pass


load_state()


def harvester():
    """被动嗅探盒子流量里的 token（可选，需要 tcpdump + NET_RAW）"""
    import subprocess
    iface = CFG.get("harvest_iface") or "any"
    LOG("[harvest] 启动嗅探 iface=%s" % iface)
    while True:
        try:
            p = subprocess.Popen(
                ["tcpdump", "-i", iface, "-A", "-s", "0", "-l", "-n", "tcp", "port", "80"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            for line in p.stdout:
                m = re.search(r"token=([0-9A-Fa-f]{200,})", line)
                if m and m.group(1) != S.gitv_token:
                    S.gitv_token = m.group(1)
                    S.gitv_ts = time.time()
                    save_state()
                    LOG("[harvest] 捕获新 GITV token, len=%d" % len(m.group(1)))
                a = re.search(r"Authorization: ([A-Za-z0-9+/=_\-]{16,})", line) \
                    or re.search(r'"access_token"\s*:\s*"([^"]{16,})"', line)
                if a and a.group(1) != S.access_token:
                    S.access_token = a.group(1)
                    S.access_exp = time.time() + 4 * 3600
                    save_state()
                    LOG("[harvest] 捕获新 access_token, len=%d" % len(a.group(1)))
        except FileNotFoundError:
            LOG("[harvest] 未安装 tcpdump，跳过")
            return
        except Exception as e:
            LOG("[harvest] 异常", repr(e))
        time.sleep(8)


# ---------------- authd 续期托管 ----------------
# app.py 是容器 PID1：把 authd 作为子进程托管，容器/路由器重启后自动跟着起来。
# 旧方案用 docker exec -d 起 authd，一旦 docker restart 所有 exec 进程全被杀掉，续期静默中断。
AUTHD = {"state": "init", "pid": None, "started": 0, "restarts": 0, "last_push": 0}


def _proc_argv(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "ignore")
    except Exception:
        return ""


def _other_authd_pids():
    """找出别人（docker exec / 手动）起的 authd，避免双实例互相踢会话"""
    me, out = os.getpid(), []
    try:
        for d in os.listdir("/proc"):
            if not d.isdigit() or int(d) == me:
                continue
            if "authd.py" in _proc_argv(int(d)):
                out.append(int(d))
    except Exception:
        pass
    return out


def authd_args():
    prog = os.path.join(ROOT, "authd.py")
    args = [sys.executable or "python3", "-u", prog]
    src = (CFG.get("authd_src_ip") or CFG.get("iptv_src_ip") or "").strip()
    iface = (CFG.get("authd_iface") or "").strip()
    if src:
        args += ["--src-ip", src]
    elif iface:
        args += ["--iface", iface]
    push = (CFG.get("authd_push") or "").strip()
    if not push:
        push = "http://127.0.0.1:%s/admin/token" % CFG["listen"].split(":")[1]
    args += ["--push", push, "--interval", str(int(CFG.get("authd_interval") or 10800))]
    args += list(CFG.get("authd_extra_args") or [])
    return args


def authd_supervisor():
    if not CFG.get("authd_autostart", True):
        LOG("[authd] 自动续期已关闭（authd_autostart=false）")
        AUTHD["state"] = "off"
        return
    if not os.path.exists(os.path.join(ROOT, "authd.py")):
        LOG("[authd] 找不到 authd.py，跳过自动续期")
        AUTHD["state"] = "missing"
        return
    LOG("[authd] 续期托管已启动")
    while True:
        try:
            if _other_authd_pids():
                AUTHD["state"] = "external"      # 已有人工实例，等它退出再接管
                time.sleep(60)
                continue
            a = authd_args()
            LOG("[authd] 拉起子进程：" + " ".join(a[1:]))
            p = subprocess.Popen(a, stdout=sys.stderr, stderr=sys.stderr,
                                 cwd=ROOT, close_fds=True)
            AUTHD.update(state="running", pid=p.pid, started=time.time())
            while p.poll() is None:
                time.sleep(20)
            AUTHD.update(state="exited", pid=None)
            AUTHD["restarts"] += 1
            LOG("[authd] 子进程退出 rc=%s，30 秒后重启" % p.returncode)
        except Exception as e:
            AUTHD["state"] = "error"
            LOG("[authd] 托管异常", repr(e))
        time.sleep(30)


# ---------------- GITV token 引导 ----------------
TOKEN_RE = re.compile(r"token=([0-9A-Fa-f]{64,})")


def _scan_token(text, url=""):
    if url:
        m = TOKEN_RE.search(url)
        if m:
            return m.group(1)
    if isinstance(text, bytes):
        text = text.decode("utf-8", "ignore")
    m = TOKEN_RE.search(text or "")
    return m.group(1) if m else None


def ensure_gitv_token(force=False):
    """GITV token 非必需（实测无 token 也能取 EPG / 回看调度），仅用于部分 CDN 场景"""
    if S.gitv_token and not force:
        return S.gitv_token
    u = "http://%s/chnInfos/%s/0.json" % (CFG["hosts"]["epg"], CFG["partner"])
    try:
        r = req(u, redirect=False, timeout=12)
        t = _scan_token(r["body"], r["location"] or "")
        if t:
            S.gitv_token, S.gitv_ts = t, time.time()
            save_state()
            LOG("[token] 从 302 捕获 token len=%d" % len(t))
            return t
    except Exception as e:
        LOG("[token] 探测失败", repr(e))
    return S.gitv_token or ""


def hdr_token():
    return {"token": S.gitv_token} if S.gitv_token else {}


# ---------------- access_token ----------------
def _launcher():
    return {
        "gTimestamp": str(int(time.time() * 1000)), "gRequests": "1",
        "gAreaId": "CHN", "gAppChannel": "DEFAULT", "gSoftTermId": "TERMINAL",
        "gManufacturer": CFG["manufacturer"], "gModel": CFG["model"],
        "gMac": CFG["mac"], "gStbId": CFG["stbid"], "gOsType": "android",
        "gOsVersion": "9", "gApiLevel": "28",
        # 关键：盒子 Launcher 用 5.1.70，LIVOD 参数只会拿到 epgurl
        "gAppVersionCode": "5170", "gAppVersionName": "5.1.70",
        "gDowngrade": "NONEMERGENCY", "gProductLineCode": "Launcher",
    }


def ensure_access_token(force=False):
    with S.lock:
        if S.access_token and not force and time.time() < S.access_exp:
            return S.access_token
    mac12 = CFG["mac"].replace(":", "").upper()
    u = "http://%s/itv/authenticationurl/%s/ygyhclient?%s" % (
        CFG["hosts"]["loginauth"], mac12, urlencode(_launcher()))
    r = req(u, timeout=15)
    try:
        j = json.loads(r["body"].decode("utf-8", "ignore"))
    except Exception:
        LOG("[auth] 解析失败", r["status"], r["body"][:120])
        return S.access_token or None
    tok = j.get("access_token") or j.get("accessToken")
    if tok:
        # portal 必须与 token 成对更新：只有拿到新 token 才同步 portal
        epg = j.get("epgurl") or ""
        m = re.search(r"http://([^/]+)/", epg)
        if m and m.group(1) != S.portal:
            S.portal = m.group(1)
            LOG("[auth] portal 同步为 %s" % S.portal)
        exp = int(j.get("expires_in") or 14400)
        S.access_token = tok
        S.access_exp = time.time() + max(600, exp - 300)
        save_state()
        LOG("[auth] access_token 刷新成功, 有效期 %ss" % exp)
        return tok
    # 不在 IPTV 网段时只会拿到 epgurl，沿用旧 token
    LOG("[auth] 未返回 access_token（epgurl=%s），沿用现有 token" % (j.get("epgurl") or "")[:60])
    S.access_exp = time.time() + 600
    return S.access_token or None


def playauth(cid, play_type="2", _retry=0):
    if not ensure_access_token():
        raise RuntimeError("无 access_token（先跑 /diag 看 loginauth 是否放行）")
    url = "http://%s/itv/playauth/%s/?%s" % (
        CFG["hosts"]["playauth"], S.portal or CFG["portal"], urlencode(gq()))
    body = json.dumps({"supercid": "-2", "playType": play_type, "idflag": "1",
                       "businessType": "2", "contentType": "1", "tid": "-1",
                       "cid": cid}).encode()
    r = req(url, "POST", headers={
        "Authorization": S.access_token,
        "Content-Type": "application/json; charset=utf-8",
        "Host": CFG["hosts"]["playauth"],
    }, body=body, timeout=15)
    j = json.loads(r["body"].decode("utf-8", "ignore") or "{}")
    urls = j.get("urls") or []
    if urls:
        return urls[0]["playurl"]
    desc = (j.get("description") or "").lower()
    if _retry == 0 and ("session" in desc or "auth" in desc):
        ensure_access_token(force=True)
        return playauth(cid, play_type, 1)
    raise RuntimeError("playauth 失败: %s" % json.dumps(j, ensure_ascii=False)[:200])


# ---------------- EPG ----------------
def epg_get(path, params=None, retry_add_mac=True):
    """path 形如 chnInfos/SAXYD/0.json"""
    ensure_gitv_token()
    u = "http://%s/%s" % (CFG["hosts"]["epg"], path)
    p = {"token": S.gitv_token} if S.gitv_token else {}
    p.update(common())
    p.update(gq())
    p.update(params or {})
    r = req(addq(u, **p), timeout=20)
    raw = r["body"]
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    try:
        j = json.loads(raw.decode("utf-8", "ignore"))
    except Exception:
        j = {}
    # 抓包里客户端在空响应时会加 add_mac 重试
    if (not j.get("data")) and retry_add_mac:
        r2 = req(addq(u, **{**p, "add_mac": CFG["mac"]}), timeout=20)
        raw = r2["body"]
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        j = json.loads(raw.decode("utf-8", "ignore"))
    return j


def get_channels(force=False):
    with S.lock:
        if S.chn and not force and time.time() - S.chn_ts < CFG["cache_ttl"]:
            return S.chn
    j = epg_get("chnInfos/%s/0.json" % CFG["partner"])
    data = j.get("data") or []
    if not data:
        raise RuntimeError("chnInfos 为空: %s" % str(j)[:200])
    S.chn, S.chn_ts = data, time.time()
    LOG("[epg] 频道 %d 个" % len(data))
    return data


def get_dayepg(chn_code, date):
    key = (chn_code, date)
    with S.lock:
        v = S.epg.get(key)
        if v and time.time() - v[0] < CFG["cache_ttl"]:
            return v[1]
    b = b64u(chn_code)
    j = epg_get("chnDayEpg/%s/%s/%s.json" % (CFG["partner"], b, date))
    with S.lock:
        S.epg[key] = (time.time(), j)
    return j


def back_dates(chn_code):
    b = b64u(chn_code)
    j = epg_get("chnBackDateList/%s/%s.json" % (CFG["partner"], b))
    return j.get("extra", {}).get("backDay"), j.get("data") or []


# ---------------- 播放地址换签 ----------------
def mint_live(play_url):
    u = addq(play_url, **common(), **gq(), p="GITV", area=CFG["area"], token=S.gitv_token or "")
    r = req(u, redirect=False, timeout=15)
    if r["status"] in (301, 302, 303, 307, 308) and r["location"]:
        return urljoin(u, r["location"])
    body = r["body"]
    if b"#EXTM3U" in body:
        return u
    try:
        j = json.loads(body.decode("utf-8", "ignore"))
    except Exception:
        raise RuntimeError("直播换签失败 status=%s body=%s" % (r["status"], body[:120]))
    cid = j.get("u") or j.get("cid")
    if cid:
        return playauth(cid, "2")
    if j.get("urls"):
        return j["urls"][0]["playurl"]
    raise RuntimeError("直播换签返回未知: %s" % json.dumps(j, ensure_ascii=False)[:200])


def mint_replay(play_url, start_ms, end_ms):
    u = addq(play_url, **common(), **gq(), p="GITV", area=CFG["area"],
             token=S.gitv_token or "",
             start=int(start_ms / 1000), end=int(end_ms / 1000))
    r = req(u, timeout=15)
    if r["status"] in (301, 302, 303, 307, 308) and r["location"]:
        purl = urljoin(u, r["location"])
    else:
        body = r["body"]
        try:
            j = json.loads(body.decode("utf-8", "ignore"))
        except Exception:
            raise RuntimeError("回看鉴权失败 status=%s body=%s" % (r["status"], body[:120]))
        if j.get("urls"):
            purl = j["urls"][0]["playurl"]
        else:
            cid = j.get("u")
            if not cid:
                raise RuntimeError("回看鉴权无 cid: %s" % json.dumps(j, ensure_ascii=False)[:200])
            purl = playauth(cid, "2")
    return shape_tvod(purl, start_ms, end_ms)


def shape_tvod(purl, start_ms, end_ms):
    """把 live 形态的 playurl 改成 TVOD + playseek"""
    p = urlsplit(purl)
    path = p.path.replace("/PLTV/", "/TVOD/", 1)
    q = dict(parse_qsl(p.query, keep_blank_values=True))
    a = datetime.fromtimestamp(start_ms / 1000, UTC).strftime("%Y%m%d%H%M%S")
    b = datetime.fromtimestamp(end_ms / 1000, UTC).strftime("%Y%m%d%H%M%S")
    q.update({"servicetype": "3", "playseek": "%s-%s" % (a, b), "timezone": "UTC",
              "RTS": str(int(time.time()))})
    return urlunsplit((p.scheme, p.netloc, path, urlencode(q), ""))


# ---------------- m3u8 改写 ----------------
def fetch_m3u8(m3u_url):
    """跟随跳转拿最终 m3u8，返回 (文本, 最终URL)"""
    r = req(m3u_url, timeout=20)
    txt = r["body"].decode("utf-8", "ignore")
    if "#EXTM3U" not in txt:
        raise RuntimeError("不是 m3u8: status=%s head=%s" % (r["status"], txt[:80]))
    return txt, r["url"]


def rewrite(txt, base, seg_prefix, cache_key=None, segs_map=None):
    out = []
    for line in txt.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            if s.startswith("#EXT-X-KEY") or s.startswith("#EXT-X-MAP"):
                k = re.findall(r'URI="([^"]+)"', s)
                if k:
                    absu = urljoin(base, k[0])
                    if segs_map is not None:
                        name = os.path.basename(urlsplit(absu).path) or str(len(segs_map))
                        segs_map[name] = absu
                        s = s.replace(k[0], seg_prefix + name)
            out.append(s)
            continue
        absu = urljoin(base, s)
        name = os.path.basename(urlsplit(absu).path) or str(len(segs_map or {}))
        if segs_map is not None:
            segs_map[name] = absu
        out.append(seg_prefix + name)
    return "\n".join(out) + "\n"


def get_minted(key, mint):
    """换签后的播放地址，缓存 90 秒（超过就重新换签）"""
    with S.lock:
        v = S.streams.get(key)
        if v and time.time() - v.get("mint_ts", 0) < 90 and v.get("m3u"):
            return v
    m3u_url = mint()
    with S.lock:
        v = S.streams.setdefault(key, {})
        v.update({"m3u": m3u_url, "mint_ts": time.time(), "segs": {}, "text": "",
                  "base": "", "pl_ts": 0})
        return v


def fetch_playlist(key, mint):
    """每次都取最新 playlist（直播是滑窗），失败则重新换签"""
    v = get_minted(key, mint)
    try:
        txt, base = fetch_m3u8(v["m3u"])
    except Exception:
        with S.lock:
            v.pop("mint_ts", None)
        v = get_minted(key, mint)
        txt, base = fetch_m3u8(v["m3u"])
    segs = {}
    filled = rewrite(txt, base, "", None, segs)
    with S.lock:
        v.update({"segs": segs, "text": filled, "base": base, "pl_ts": time.time()})
    return v


def serve_segment(handler, segmap, name):
    url = segmap.get(name)
    if not url:
        handler.send_error(404, "segment not in map")
        return
    p = urlsplit(url)
    c = _conn(url, timeout=25)
    hdr = {"User-Agent": CFG["user_agent"]}
    rng = handler.headers.get("Range")
    if rng:
        hdr["Range"] = rng
    path = p.path + ("?" + p.query if p.query else "")
    try:
        c.request("GET", path, headers=hdr)
        r = c.getresponse()
    except Exception as e:
        handler.send_error(502, str(e))
        return
    handler.send_response(r.status)
    clen = r.getheader("Content-Length")
    for k in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
        if r.getheader(k):
            handler.send_header(k, r.getheader(k))
    if not clen:
        handler.send_header("Connection", "close")
        handler.close_connection = True
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    try:
        while True:
            b = r.read(64 * 1024)
            if not b:
                break
            handler.wfile.write(b)
    except Exception:
        pass
    finally:
        c.close()


# ---------------- XMLTV ----------------
def prefetch(pairs, workers=16):
    """并发拉一批 (chnCode, date) 节目单"""
    from concurrent.futures import ThreadPoolExecutor

    def one(t):
        try:
            get_dayepg(t[0], t[1])
        except Exception:
            pass
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, pairs))


def xmltv():
    chans = [c for c in get_channels() if c.get("chnCode")]
    now = datetime.now(CST)
    dates = [(now + timedelta(days=d)).strftime("%Y%m%d") for d in CFG["epg_days"]]
    pairs = [(c["chnCode"], d) for c in chans for d in dates]
    prefetch(pairs)
    buf = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<tv generator-info-name="iptv-gw">']
    for c in chans:
        buf.append('  <channel id="%s"><display-name>%s</display-name></channel>'
                   % (escape(c["chnCode"]), escape(c.get("chnName") or c["chnCode"])))
    want = set(dates)
    for c in chans:
        for d in dates:
            j = S.epg.get((c["chnCode"], d))
            if not j:
                continue
            for pg in j[1].get("data") or []:
                st = datetime.fromtimestamp(pg["startTime"] / 1000, CST)
                en = datetime.fromtimestamp(pg["endTime"] / 1000, CST)
                if st.strftime("%Y%m%d") not in want:
                    continue
                buf.append('  <programme start="%s +0800" stop="%s +0800" channel="%s">'
                           % (st.strftime("%Y%m%d%H%M%S"), en.strftime("%Y%m%d%H%M%S"),
                              escape(c["chnCode"])))
                buf.append('    <title>%s</title>' % escape(pg.get("title") or ""))
                if pg.get("tag"):
                    buf.append('    <category>%s</category>' % escape(pg["tag"]))
                if pg.get("canReplay"):
                    buf.append('    <desc>可回看</desc>')
                buf.append('  </programme>')
    buf.append("</tv>")
    return "\n".join(buf)


# ---------------- m3u 生成 ----------------
def live_m3u(base):
    chans = get_channels()
    out = ['#EXTM3U url-tvg="%s/epg.xml" x-tvg-url="%s/epg.xml"' % (base, base)]
    n = 0
    for c in chans:
        code = c.get("chnCode")
        if not code or c.get("chn_status") not in (None, "1", 1):
            continue
        name = c.get("chnName") or code
        num = c.get("chnNum") or 0
        out.append('#EXTINF:-1 tvg-id="%s" tvg-name="%s" tvg-chno="%s" group-title="直播",%s'
                   % (escape(code), escape(name), num or (n + 1), name))
        out.append("%s/live/%s.m3u8" % (base, code))
        n += 1
    LOG("[m3u] 直播 %d 路" % n)
    return "\n".join(out) + "\n"


MULTICAST_CHANNELS = [
    ("央视", "CCTV-1 综合", "CCTV-1-HD", "239.10.3.34:9000"),
    ("央视", "CCTV-10 科教", "G_CCTV-10-HD", "239.10.3.39:9000"),
    ("央视", "CCTV-11 戏曲", "G_CCTV-11-HQ", "239.10.3.7:9000"),
    ("央视", "CCTV-12 社会与法", "G_CCTV-12-HD", "239.10.3.40:9000"),
    ("央视", "CCTV-14 少儿", "G_CCTV-14-HD", "239.10.3.41:9000"),
    ("央视", "CCTV-15 音乐", "G_CCTV-15", "239.10.3.11:9000"),
    ("央视", "CCTV-17 农业农村", "G_CCTV-17", "239.10.3.83:9000"),
    ("央视", "CCTV-2 财经", "G_CCTV-2-HD", "239.10.3.35:9000"),
    ("央视", "CCTV-3 综艺", "G_CCTV-3-HD", "239.10.3.85:9000"),
    ("央视", "CCTV-4 中文国际", "G_CCTV-4-HD", "239.10.3.3:9000"),
    ("央视", "CCTV-5 体育", "G_CCTV-5-HD", "239.10.3.86:9000"),
    ("央视", "CCTV-5+ 体育赛事", "G_CCTV-5PLUS", "239.10.3.36:9000"),
    ("央视", "CCTV-6 电影", "G_CCTV-6-HD", "239.10.3.87:9000"),
    ("央视", "CCTV-7 国防军事", "G_CCTV-7-HD", "239.10.3.37:9000"),
    ("央视", "CCTV-8 电视剧", "G_CCTV-8-HD", "239.10.3.88:9000"),
    ("央视", "CCTV-9 记录", "G_CCTV-9-HD", "239.10.3.38:9000"),
    ("央视", "CETV-1", "G_CETV-1", "239.10.3.71:9000"),
    ("央视", "CGTN", "G_CCTV-NEWS", "239.10.3.33:9000"),
    ("卫视", "东南卫视", "DNWS", "239.10.3.24:9000"),
    ("卫视", "东方卫视", "DFWS-HD", "239.10.3.43:9000"),
    ("卫视", "内蒙古卫视", "G_NEIMENGGU-CQ", "239.10.3.57:9000"),
    ("卫视", "农林卫视", "G_NONGLIN", "239.10.3.81:9000"),
    ("卫视", "北京卫视", "BTV-1", "239.10.3.42:9000"),
    ("卫视", "厦门卫视", "", "239.10.3.65:9000"),
    ("卫视", "吉林卫视", "G_JILIN", "239.10.3.19:9000"),
    ("卫视", "四川卫视", "SCWS", "239.10.3.28:9000"),
    ("卫视", "天津卫视", "TJWS", "239.10.3.50:9000"),
    ("卫视", "安徽卫视", "G_ANHUI-HD", "239.10.3.45:9000"),
    ("卫视", "山东卫视", "SDWS", "239.10.3.46:9000"),
    ("卫视", "山西卫视", "SXWS", "239.10.3.32:9000"),
    ("卫视", "广东卫视", "GDWS-HD", "239.10.3.51:9000"),
    ("卫视", "广西卫视", "GXWS", "239.10.3.64:9000"),
    ("卫视", "新疆卫视", "G_XINJIANG", "239.10.3.61:9000"),
    ("卫视", "江苏卫视", "G_JIANGSU-HD", "239.10.3.44:9000"),
    ("卫视", "江西卫视", "G_JIANGXI-HD", "239.10.3.56:9000"),
    ("卫视", "河北卫视", "G_HEBEI", "239.10.3.31:9000"),
    ("卫视", "河南卫视", "G_HENAN-CQ", "239.10.3.26:9000"),
    ("卫视", "浙江卫视", "G_ZHEJIANG", "239.10.3.48:9000"),
    ("卫视", "海南卫视", "LYWS", "239.10.3.63:9000"),
    ("卫视", "深圳卫视", "SZWS-HD", "239.10.3.47:9000"),
    ("卫视", "湖北卫视", "G_HUBEI-HD", "239.10.3.54:9000"),
    ("卫视", "湖南卫视", "HNWS-HD", "239.10.3.53:9000"),
    ("卫视", "甘肃卫视", "G_GANSU", "239.10.3.62:9000"),
    ("卫视", "西藏卫视", "G_XIZANG-HD", "239.10.3.60:9000"),
    ("卫视", "贵州卫视", "G_GUIZHOU", "239.10.3.18:9000"),
    ("卫视", "辽宁卫视", "G_LIAONING-HD", "239.10.3.49:9000"),
    ("卫视", "重庆卫视", "G_CHONGQING", "239.10.3.30:9000"),
    ("卫视", "陕西卫视", "G_SHANXI", "239.10.3.72:9000"),
    ("卫视", "黑龙江卫视", "HLJWS-HD", "239.10.3.52:9000"),
    ("陕西本地", "西安教育台", "G_XIANJIAOYU", "239.10.3.95:9000"),
    ("陕西本地", "西安-1", "G_XIAN-1", "239.10.3.100:9000"),
    ("陕西本地", "陕西七套", "G_SHANXI-7", "239.10.3.79:9000"),
    ("陕西本地", "陕西五套", "G_SHANXI-5", "239.10.3.77:9000"),
    ("陕西本地", "陕西一套", "G_SHANXI-1", "239.10.3.73:9000"),
    ("陕西本地", "陕西三套", "G_SHANXI-3", "239.10.3.75:9000"),
    ("陕西本地", "陕西八套", "G_SHANXI-8", "239.10.3.80:9000"),
    ("陕西本地", "陕西二套", "G_SHANXI-2", "239.10.3.74:9000"),
]


def mc_m3u(base):
    """组播列表：走 msd_lite(7088)，流量经 IPTV 专网，不占家宽上行"""
    msd = (CFG.get("msd_lite_base") or "http://192.168.2.1:7088").rstrip("/")
    out = ['#EXTM3U url-tvg="%s/epg.xml" x-tvg-url="%s/epg.xml"' % (base, base)]
    for n, (grp, name, tid, addr) in enumerate(MULTICAST_CHANNELS, 1):
        if tid:
            out.append('#EXTINF:-1 tvg-id="%s" tvg-name="%s" tvg-chno="%d" group-title="%s",%s'
                       % (tid, name, n, grp, name))
        else:
            out.append('#EXTINF:-1 tvg-name="%s" tvg-chno="%d" group-title="%s",%s'
                       % (name, n, grp, name))
        out.append("%s/rtp/%s" % (msd, addr))
    LOG("[m3u] 组播列表 %d 路" % len(MULTICAST_CHANNELS))
    return "\n".join(out) + "\n"


# ---------------- 分组整理 ----------------
GROUP_ORDER = ["央视", "卫视", "陕西本地", "影视剧场", "体育", "纪实科教",
               "少儿卡通", "购物生活", "专业频道", "其他"]

GROUP_EXPLICIT = {
    "家庭影院": "影视剧场", "怀旧剧场": "影视剧场", "动作电影": "影视剧场",
    "影迷电影": "影视剧场", "第一剧场": "影视剧场", "风云剧场": "影视剧场",
    "热播好剧": "影视剧场",
    "风云足球": "体育", "央视台球": "体育", "高尔夫网球": "体育", "快乐垂钓": "体育",
    "老故事": "纪实科教", "世界地理": "纪实科教", "金鹰纪实": "纪实科教",
    "兵器科技": "纪实科教", "电视指南": "纪实科教", "中学生": "纪实科教",
    "早期教育": "纪实科教", "卫生健康": "纪实科教", "书画": "纪实科教",
    "地方戏曲": "纪实科教", "央视文化精品": "纪实科教",
    "CETV-1": "纪实科教", "CETV-4": "纪实科教",
    "金鹰卡通": "少儿卡通", "嘉佳卡通": "少儿卡通", "优漫卡通": "少儿卡通",
    "置业频道": "其他", "女性时尚": "其他", "快乐购": "购物生活",
}


def _bare(name):
    n = name or ""
    for s in ("高清", "超清", "HD", "hd", "4K", "4k", "12M", "265", "HEVC"):
        n = n.replace(s, "")
    return n.strip(" -")


def _classify(code, name):
    n = _bare(name)
    if n in GROUP_EXPLICIT:
        return GROUP_EXPLICIT[n]
    if re.fullmatch(r"CCTV-\d+(PLUS|\+)?", n) or n in ("CGTN", "CCTV-NEWS"):
        return "央视"
    if n.startswith("CCTV-"):
        return "专业频道"
    if "卫视" in n:
        return "卫视"
    if re.fullmatch(r"陕西[一二三四五六七八]套", n) or n.startswith("西安") or "丝路" in n:
        return "陕西本地"
    if "购物" in n or "聚鲨" in n or "优选" in n or "生活" in n or "康养" in n or "健康养生" in n:
        return "购物生活"
    if (code or "").startswith("GITV-GG"):
        return "购物生活"
    return "其他"


def _qrank(code, name):
    r = 0
    name, code = name or "", code or ""
    if "4K" in name or "4k" in name:
        r += 30
    if "高清" in name or code.endswith("-HD") or "-HD" in code or "-HQ" in code:
        r += 20
    if "12M" in name or "-MD" in code:
        r += 10
    if "265" in code or "265" in name:
        r -= 5
    return r


def _nkey(name):
    """自然排序：CCTV-2 排在 CCTV-10 前面"""
    n = _bare(name or "")
    return [(0, int(t), "") if t.isdigit() else (1, 0, t)
            for t in re.findall(r"\d+|\D+", n)]


def _extra_lines(start_no):
    """config.extra_channels：直连上游地址的补充频道，追加在分组列表末尾"""
    out, n = [], start_no
    for ch in (CFG.get("extra_channels") or []):
        name = (ch.get("name") or "").strip()
        url = (ch.get("url") or "").strip()
        if not name or not url:
            continue
        n += 1
        out.append('#EXTINF:-1 tvg-name="%s" tvg-chno="%d" group-title="%s",%s'
                   % (escape(name), n, escape(ch.get("group") or "其他"), name))
        out.append(url)
    return out, n


def grouped_m3u(base, with_catchup=True, live_map=None):
    """按央视/卫视/陕西本地等分组，同名多版本去重保留最佳画质"""
    live_map = live_map or {}
    chans = [dict(c) for c in get_channels()
             if c.get("chnCode") and c.get("chn_status") in (None, "1", 1)]
    best = {}
    for c in chans:
        k = _bare(c.get("chnName") or c["chnCode"]).upper()
        cur = best.get(k)
        if cur is None or _qrank(c["chnCode"], c.get("chnName")) > _qrank(cur["chnCode"], cur.get("chnName")):
            best[k] = c
    picked = list(best.values())
    for c in picked:
        c["_g"] = _classify(c["chnCode"], c.get("chnName"))
    order = {g: i for i, g in enumerate(GROUP_ORDER)}
    picked.sort(key=lambda c: (order.get(c["_g"], 99), _nkey(c.get("chnName") or "")))

    out = ['#EXTM3U url-tvg="%s/epg.xml" x-tvg-url="%s/epg.xml"' % (base, base)]
    n = 0
    for c in picked:
        code = c["chnCode"]
        name = c.get("chnName") or code
        n += 1
        if with_catchup:
            cu = "%s/c/%s.m3u8?b=${(b)yyyyMMddHHmmss}&e=${(e)yyyyMMddHHmmss}" % (base, code)
            out.append('#EXTINF:-1 tvg-id="%s" tvg-name="%s" tvg-chno="%d" group-title="%s" '
                       'catchup="default" catchup-source="%s",%s'
                       % (escape(code), escape(name), n, c["_g"], cu, name))
        else:
            out.append('#EXTINF:-1 tvg-id="%s" tvg-name="%s" tvg-chno="%d" group-title="%s",%s'
                       % (escape(code), escape(name), n, c["_g"], name))
        out.append(live_map.get(code) or "%s/live/%s.m3u8" % (base, code))
    extra, n2 = _extra_lines(n)
    if extra:
        out.extend(extra)
    LOG("[m3u] 分组列表 %d 路（原始 %d，去重 %d，msd 映射 %d，直连补充 %d）"
        % (n, len(chans), len(chans) - n, len(live_map), n2 - n))
    return "\n".join(out) + "\n"


def replay_m3u(date, base):
    chans = [c for c in get_channels()
             if c.get("chnCode") and c.get("chn_status") in (None, "1", 1)]
    want = CFG["replay_channels"] or []
    if want:
        chans = [c for c in chans if c["chnCode"] in want]
    prefetch([(c["chnCode"], date) for c in chans])
    now_ms = time.time() * 1000
    cap = int(CFG.get("max_total_replay") or 3000)
    out = ["#EXTM3U"]
    n = 0
    for c in chans:
        j = S.epg.get((c["chnCode"], date))
        if not j:
            continue
        items = 0
        for pg in j[1].get("data") or []:
            if not pg.get("canReplay") or pg.get("endTime", 0) > now_ms:
                continue
            st = datetime.fromtimestamp(pg["startTime"] / 1000, CST)
            if st.strftime("%Y%m%d") != date:
                continue
            tok = b64u("%s|%d|%d" % (c["chnCode"], pg["startTime"], pg["endTime"]))
            title = "[回看] %s %s %s" % (c.get("chnName") or c["chnCode"],
                                       st.strftime("%m-%d %H:%M"), pg.get("title") or "")
            out.append('#EXTINF:-1 tvg-id="%s" group-title="7天回看",%s'
                       % (escape(c["chnCode"]), escape(title)))
            out.append("%s/r/%s.m3u8" % (base, tok))
            items += 1
            n += 1
            if n >= cap:
                break
            if items >= CFG["max_programs_per_channel"]:
                break
    LOG("[m3u] 回看 %s 共 %d 条" % (date, n))
    return "\n".join(out) + "\n"



# ---------------- 直播源对齐（msd_lite / udpxy） ----------------
LIVESRC = {"ts": 0, "data": None, "stats": {}}


def canon(name):
    s = (name or "").upper().strip()
    for w in ("高清", "标清", "超清", "蓝光", "频道", "中央"):
        s = s.replace(w, "")
    s = s.replace("PLUS", "+").replace("＋", "+").replace("超高清", "")
    s = re.sub(r"(?<![A-Z])(HD|SD|UHD|FHD)(?![A-Z])", "", s)
    s = re.sub(r"[\s\-_·./|]+", "", s)
    return s


def key_of(name):
    c = canon(name)
    m = re.match(r"^CCTV(\d{1,3})(\+)?(K)?", c)
    if m:
        return "CCTV%d%s%s" % (int(m.group(1)), "+" if m.group(2) else "",
                               "K" if m.group(3) else "")
    return c


def load_live_source(force=False, src=None):
    """读取 msd_lite/udpxy 导出的 m3u（本地文件或 URL），解析出 名称→组播地址"""
    src = src if src is not None else (CFG.get("live_m3u_source") or "")
    if not src:
        return None
    if not force and LIVESRC["data"] is not None and time.time() - LIVESRC["ts"] < 300 \
            and LIVESRC.get("src") == src:
        return LIVESRC["data"]
    try:
        if src.startswith("http://") or src.startswith("https://"):
            r = req(src, timeout=10)
            txt = r["body"].decode("utf-8", "ignore")
        else:
            path = src if os.path.isabs(src) else os.path.join(ROOT, src)
            txt = open(path, encoding="utf-8", errors="ignore").read()
    except Exception as e:
        LOG("[src] 读取直播源失败", src, repr(e))
        return None
    items = []
    cur = None
    for line in txt.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            name = line.split(",", 1)[1].strip() if "," in line else ""
            tid = ""
            m = re.search(r'tvg-id="([^"]*)"', line)
            if m:
                tid = m.group(1)
            cur = {"name": name, "tvg_id": tid}
        elif line.startswith("#"):
            continue
        elif cur is not None:
            cur["url"] = line
            items.append(cur)
            cur = None
    LIVESRC["data"] = items
    LIVESRC["ts"] = time.time()
    LIVESRC["src"] = src
    LOG("[src] 直播源 %d 条" % len(items))
    return items


def build_map(src_items=None):
    """GITV 频道 <-> 直播源 一一配对（按名称打分，避免一个源条目被多个频道抢）"""
    chans = [c for c in get_channels()
             if c.get("chnCode") and c.get("chn_status") in (None, "1", 1)]
    items = src_items if src_items is not None else load_live_source()
    mapped, used = {}, set()

    def score(c, it):
        v = 0
        cn, inn = c.get("chnName") or "", it.get("name") or ""
        if c["chnCode"] == it.get("tvg_id"):
            v += 30
        if canon(cn) == canon(inn):
            v += 12
        if ("高清" in inn) == ("高清" in cn) or canon(cn) == canon(inn):
            v += 5
        if ("4K" in inn.upper() or "超高清" in inn) == ("4K" in cn.upper() or "超高清" in cn):
            v += 3
        return v

    for it in items or []:
        best, bv = None, 0
        for c in chans:
            if c["chnCode"] in used:
                continue
            if key_of(c.get("chnName")) != key_of(it.get("name")) and canon(c.get("chnName") or "") != canon(it.get("name") or ""):
                continue
            v = score(c, it)
            if v > bv:
                best, bv = c, v
        if best:
            mapped[best["chnCode"]] = it
            used.add(best["chnCode"])
    unmatched = [(c["chnCode"], c.get("chnName") or c["chnCode"])
                 for c in chans if c["chnCode"] not in mapped]
    return {"channels": chans, "items": items, "mapped": mapped,
            "unmatched": unmatched}


def iptv_m3u(base):
    """统一订阅入口：超清去重后按 央视/卫视/陕西本地 等分组，带 catchup 回看模板。
    客户端只导入这一个地址，频道分组由 group-title 决定。"""
    m = build_map()
    live_map = {code: it["url"] for code, it in (m.get("mapped") or {}).items()}
    txt = grouped_m3u(base, True, live_map)
    LOG("[m3u] 统一分组入口已生成（msd 映射 %d 条）" % len(live_map))
    return txt


def _m3u_entry(code, live_url, base, n):
    ch = next((c for c in get_channels() if c.get("chnCode") == code), {})
    name = ch.get("chnName") or code
    cu = ("%s/c/%s.m3u8?b=${(b)yyyyMMddHHmmss}&e=${(e)yyyyMMddHHmmss}" % (base, code))
    ext = ('#EXTINF:-1 tvg-id="%s" tvg-name="%s" tvg-chno="%s" group-title="直播" '
           'catchup="default" catchup-source="%s",%s'
           % (escape(code), escape(name), n + 1, cu, name))
    return [ext, live_url]


def parse_bts(v):
    digits = re.sub(r"\D", "", v or "")
    if len(digits) < 12:
        return None
    try:
        dt = datetime.strptime(digits[:14].ljust(14, "0"), "%Y%m%d%H%M%S").replace(tzinfo=CST)
    except Exception:
        return None
    return int(dt.timestamp() * 1000)


def pick_window(b_ms, e_ms):
    """播放器可能给 CST 也可能给 UTC，自动找落在 7 天窗口内的那个"""
    now = time.time() * 1000
    for shift in (0, -8 * 3600 * 1000, 8 * 3600 * 1000):
        b, e = b_ms + shift, e_ms + shift
        if b < now + 120000 and e <= now + 120000 and b >= now - 8 * 86400000:
            return b, e, shift
    return b_ms, e_ms, 0


def xmltv_gz():
    raw = xmltv().encode("utf-8")
    return gzip.compress(raw, 6)


# ---------------- HTTP 服务 ----------------
class H(BaseHTTPRequestHandler):
    server_version = "iptv-gw/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        LOG("[http] " + fmt % args)

    def do_POST(self):
        p = urlsplit(self.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            body = {}
        if p.path == "/admin/token":
            t = (body.get("gitv_token") or "").strip()
            a = (body.get("access_token") or "").strip()
            po = (body.get("portal") or "").strip()
            if t:
                S.gitv_token, S.gitv_ts = t, time.time()
            if a:
                S.access_token, S.access_exp = a, time.time() + int(body.get("expires_in") or 14399)
                AUTHD["last_push"] = time.time()
            if po:
                S.portal = po
            save_state()
            return self._send(200, {"ok": True, "gitv_token_len": len(S.gitv_token),
                                    "access_token_len": len(S.access_token),
                                    "portal": S.portal})
        return self._send(404, {"error": "not found"})

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False, indent=1)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):
        base = CFG["public_base"].rstrip("/")
        p = urlsplit(self.path)
        path, q = p.path, dict(parse_qsl(p.query))

        try:
            if path in ("/", "/index.html"):
                return self._send(200, {
                    "live": base + "/live.m3u",
                    "replay": base + "/replay.m3u?date=" + datetime.now(CST).strftime("%Y%m%d"),
                    "epg": base + "/epg.xml",
                    "diag": base + "/diag",
                })

            if path == "/diag":
                return self._send(200, diag())

            if path == "/channels.json":
                return self._send(200, {"count": len(get_channels()), "data": get_channels()})

            if path in ("/iptv.m3u", "/iptv.m3u8"):
                return self._send(200, iptv_m3u(base), "audio/x-mpegurl; charset=utf-8")

            if path == "/map":
                m = build_map(load_live_source(force=True, src=q.get("src")) if q.get("src") else None)
                return self._send(200, {
                    "source": q.get("src") or CFG.get("live_m3u_source") or "",
                    "channels": len(m["channels"]),
                    "source_items": len(m["items"] or []),
                    "matched": len(m["mapped"]),
                    "unmatched": [{"code": c, "name": val} for c, val in m["unmatched"]][:60],
                    "sample": {k: v["url"] for k, v in list(m["mapped"].items())[:5]},
                })

            if path.startswith("/c/") and path.endswith(".m3u8"):
                code = path[len("/c/"):-len(".m3u8")]
                b = parse_bts(q.get("b") or q.get("start"))
                e = parse_bts(q.get("e") or q.get("end"))
                if not b or not e or e <= b:
                    return self._send(400, {"error": "bad b/e, need yyyyMMddHHmmss"})
                b, e, shift = pick_window(b, e)
                b, e, shift = pick_window(b, e)
                tok = b64u("%s|%d|%d" % (code, b, e))
                key = "R|" + tok
                v = fetch_playlist(key, lambda: _mint_replay_key(key))
                txt = rewrite(v["text"], v["base"], "%s/r/%s/" % (base, tok))
                return self._send(200, txt, "application/vnd.apple.mpegurl",
                                  {"X-Catchup-Shift": str(int(shift / 3600000))})

            if path == "/epg.xml.gz":
                data = xmltv_gz()
                self.send_response(200)
                self.send_header("Content-Type", "application/xml; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "public, max-age=1800")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except Exception:
                    pass
                return

            if path == "/live.m3u":
                return self._send(200, grouped_m3u(base, False), "audio/x-mpegurl; charset=utf-8")

            if path in ("/mc.m3u", "/mc.m3u8"):
                return self._send(200, mc_m3u(base), "audio/x-mpegurl; charset=utf-8")

            if path in ("/live-grouped.m3u", "/live-grouped.m3u8"):
                return self._send(200, grouped_m3u(base, False), "audio/x-mpegurl; charset=utf-8")

            if path in ("/iptv-grouped.m3u", "/iptv-grouped.m3u8"):
                return self._send(200, grouped_m3u(base, True), "audio/x-mpegurl; charset=utf-8")

            if path.startswith("/live/") and path.endswith(".m3u8"):
                code = path[len("/live/"):-len(".m3u8")]
                key = "L|" + code
                v = fetch_playlist(key, lambda: _mint_by_key(key))
                txt = rewrite(v["text"], v["base"], "%s/l/%s/" % (base, b64u(key)))
                return self._send(200, txt, "application/vnd.apple.mpegurl")

            if path.startswith("/l/"):
                tok, _, name = path[len("/l/"):].partition("/")
                key = unb64u(tok)
                v = fetch_playlist(key, lambda: _mint_by_key(key))
                return serve_segment(self, v["segs"], name)

            if path == "/replay.m3u":
                d = q.get("date") or datetime.now(CST).strftime("%Y%m%d")
                return self._send(200, replay_m3u(d, base), "audio/x-mpegurl; charset=utf-8")

            if path.startswith("/r/") and path.endswith(".m3u8"):
                tok = path[len("/r/"):-len(".m3u8")]
                key = "R|" + tok
                v = fetch_playlist(key, lambda: _mint_replay_key(key))
                txt = rewrite(v["text"], v["base"], "%s/r/%s/" % (base, tok))
                return self._send(200, txt, "application/vnd.apple.mpegurl")

            if path.startswith("/r/"):
                tok, _, name = path[len("/r/"):].partition("/")
                key = "R|" + tok
                v = fetch_playlist(key, lambda: _mint_replay_key(key))
                return serve_segment(self, v["segs"], name)

            if path == "/epg.xml":
                return self._send(200, xmltv(), "application/xml; charset=utf-8")

            return self.send_error(404)
        except Exception as e:
            LOG("[err]", path, repr(e))
            return self._send(500, {"error": repr(e), "path": path})


# 供路由使用的惰性换签
def _mint_by_key(key):
    code = key.split("|", 1)[1]
    chans = get_channels()
    c = next((x for x in chans if x.get("chnCode") == code), None)
    if not c:
        raise RuntimeError("unknown channel " + code)
    return mint_live(live_url(code))


def _mint_replay_key(key):
    tok = key.split("|", 1)[1]
    s = unb64u(tok)
    code, a, b = s.split("|")
    chans = get_channels()
    c = next((x for x in chans if x.get("chnCode") == code), None)
    if not c:
        raise RuntimeError("unknown channel " + code)
    return mint_replay(back_url(code), int(a), int(b))


def diag():
    res = {"config": {"partner": CFG["partner"], "mac": CFG["mac"], "base": CFG["public_base"]},
           "steps": []}

    def step(name, fn):
        t0 = time.time()
        try:
            v = fn()
            res["steps"].append({"step": name, "ok": True, "ms": int((time.time() - t0) * 1000),
                                 "result": v})
            return v
        except Exception as e:
            res["steps"].append({"step": name, "ok": False, "ms": int((time.time() - t0) * 1000),
                                 "error": repr(e)})
            return None

    def net():
        out = {}
        for h in (CFG["hosts"]["epg"], "111.20.34.157", CFG["hosts"]["live"],
                  CFG["hosts"]["loginauth"], CFG["hosts"]["playauth"], "dbiptv.sn.chinamobile.com"):
            for port in (80, 29010 if h == "111.20.34.157" else 80):
                try:
                    s = socket.create_connection((h, port), timeout=4)
                    out["%s:%d" % (h, port)] = "ok"
                    s.close()
                except Exception as e:
                    out["%s:%d" % (h, port)] = repr(e)
        return out

    step("网络连通", net)
    step("GITV token", lambda: {"len": len(S.gitv_token),
                                "head": (S.gitv_token or "")[:12],
                                "verified": bool(epg_get("chnInfos/%s/0.json" % CFG["partner"]).get("data"))})
    step("频道列表", lambda: len(get_channels(force=True)))
    step("节目单(今天)", lambda: len(get_dayepg(get_channels()[0]["chnCode"],
                                                datetime.now(CST).strftime("%Y%m%d")).get("data", [])))
    step("回看天数", lambda: back_dates(get_channels()[0]["chnCode"])[0])
    step("access_token", lambda: {"len": len(S.access_token or ""),
                                  "head": (S.access_token or "")[:6],
                                  "exp_in_s": int(S.access_exp - time.time()) if S.access_exp else 0})
    step("authd 续期", lambda: {"state": AUTHD["state"], "pid": AUTHD["pid"],
                                "restarts": AUTHD["restarts"],
                                "uptime_s": int(time.time() - AUTHD["started"]) if AUTHD["started"] else 0,
                                "push_age_s": int(time.time() - AUTHD["last_push"]) if AUTHD["last_push"] else None})
    step("直播换签实测", lambda: _diag_mint())
    return res


def _diag_mint():
    chans = get_channels()
    c = next((x for x in chans if x.get("chnCode")), None)
    if not c:
        raise RuntimeError("无频道")
    u = mint_live(live_url(c["chnCode"]))
    return {"channel": c["chnCode"], "ok": bool(u),
            "m3u8_host": urlsplit(u).netloc, "has_tvod": "/TVOD/" in u}


def main():
    host, port = CFG["listen"].split(":")
    srv = ThreadingHTTPServer((host, int(port)), H)
    srv.daemon_threads = True
    LOG("iptv-gw listening on %s:%s  base=%s" % (host, port, CFG["public_base"]))
    ensure_gitv_token()
    def warm():
        try:
            chans = get_channels(force=True)
            d = datetime.now(CST).strftime("%Y%m%d")
            prefetch([(c["chnCode"], d) for c in chans if c.get("chnCode")], 12)
            LOG("[warm] 今日节目单预热完成")
        except Exception as e:
            LOG("[warm]", repr(e))
    threading.Thread(target=warm, daemon=True).start()
    if CFG.get("harvest"):
        threading.Thread(target=harvester, daemon=True).start()
    threading.Thread(target=authd_supervisor, daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
