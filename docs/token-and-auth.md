# GITV 自动换 token（authd.py）使用说明

实测时间：2026-12-01 07:53，`--once --verify` 返回 `verify = OK`，playauth `returncode=0 Success`。

## 一、抓包还原出来的真实链路

```
① GET /itv/authenticationurl/<MAC12>/ygyhclient?<g>
   Host: sncmcc.loginauth.gitv.tv
   ← {"epgurl":"http://111.21.23.x:33200/EPG/jsp/AuthenticationURL?Action=Login&UserID=<MAC12>..."}
     从 epgurl 里取出 portal，例如 {{PORTAL}}

② GET /itv/encrytoken/<portal>/ygyhclient/<MAC12>/gitv/5.1.70/<BLOB>?<g>
   Host: sncmcc.loginauth.gitv.tv
   ← {"access_token":"<32 位 token>","refresh_token":"...","expires_in":"14399",
      "heartbit_interval":"10800","pppoeuser":"{{BROADBAND_ACCOUNT}}","areaid":"29",
      "groupid":"8888","packageID":"002", ...}

③ POST /itv/playauth/<portal>/?<g>
   Host: sncmcc-live.playauth.gitv.tv
   Authorization: <access_token>
   {"supercid":"-2","idflag":"1","businessType":"2","contentType":"1","cid":"<cid>","tid":"-1","playType":"2"}
   ← {"urls":[{"playurl":"http://..."}],"returncode":"0","description":"Success"}
```

### 一个必须纠正的坑

抓包里 `GET /itv/authorize/<portal>/ygyhclient/<MAC>` 返回的是 **`{"EncryToken":"32位大写hex"}`**，
这个东西 **不是** playauth 需要的令牌。拿它去调 playauth 会得到：

```
{"returncode":"117571586","description":"ERR- 157031001: Find session failed."}
```

真正能用的 `access_token` 来自 **第 ② 步的 encrytoken 接口**。所以脚本只做 ①②，跳过 authorize。
（`/itv/authorize` 和 `/itv/license` 是盒子上层流程用的，对我们没用。）

## 二、几个关键事实

| 项 | 值 | 含义 |
|---|---|---|
| `expires_in` | 14399 秒 | **token 只有 4 小时**，不是几天 |
| `heartbit_interval` | 10800 秒 | 官方心跳 3 小时，脚本按 3 小时续一次 |
| `pppoeuser` | {{BROADBAND_ACCOUNT}} | 授权绑的是**宽带线路/账号**，不只是盒子 MAC |
| `BLOB` | 128 字节 hex | 设备指纹，服务端**不校验新旧**，抓一次可长期复用 |
| `MAC` / `STBID` | {{STB_MAC}} / {{STB_ID}} | 唯一身份，无账号密码 |

`BLOB` 能复用的证据：我用 2026-10-04 抓包里的旧 BLOB 直接重放，照样拿到新 token。
换盒子 / 换宽带线路才需要重新抓一次。

## 三、跑起来

```sh
# 一次，看一眼结果（认证接口固定 111.20.43.8，playauth 让 DNS 自己解）
python3 authd.py --src-ip {{IPTV_SRC_IP}} --auth-ip 111.20.43.8 --once --verify --debug

# 常驻，自动续期并推给主服务（主服务有 /admin/token 接口，无需改代码）
python3 authd.py --src-ip {{IPTV_SRC_IP}} \
                 --push http://127.0.0.1:8088/admin/token
```

R5S 上用容器跑（推荐，重启自动拉起）：

```sh
docker run -d --name iptv-auth --network host --restart unless-stopped \
  -v /root/iptv-gw:/app -w /app docker.1ms.run/library/python:3.12-alpine \
  python3 authd.py --src-ip {{IPTV_SRC_IP}} \
                   --push http://127.0.0.1:8088/admin/token
```

> **`--iface eth3` 会自己从网卡取当前 IP**，DHCP 换地址时比写死 `--src-ip` 更省事。

### 走专网口才是关键

不指定源地址时走默认路由（家宽），此时能换到 token，但所有播放地址都是单播 CDN：

```
http://dbiptv.sn.chinamobile.com/PLTV/88888888/224/3221225804/index.m3u8?...
```

要的是让**媒体流量**从 `100.109.x` 发出，请求才能进 `table 101` 走专线。`--iface eth3` 只解决绑定源 IP，
**路由还得单独处理**，否则包仍从 pppoe 出去被丢弃：

```sh
ip route add 111.20.0.0/16  via {{IPTV_GATEWAY}} dev eth3 table 101
ip route add 111.21.0.0/16  via {{IPTV_GATEWAY}} dev eth3 table 101
ip route add 211.137.0.0/16 via {{IPTV_GATEWAY}} dev eth3 table 101
ip route add 39.134.0.0/16  via {{IPTV_GATEWAY}} dev eth3 table 101
ip rule  add from {{IPTV_SRC_IP}} table 101 priority 1001
```

`via` 不能省，不带 `via` 的写法会被当成直连网段，只发 ARP。改路由前先 `ip route show table 101`
看现状，别和 openbox / tailscale 的规则打架。

### 续期进程由 app.py 托管（不再手动补刀）

`app.py` 是容器 PID1，启动时会 `Popen` 一个 `authd.py` 子进程并看护它：

- 子进程随容器启停，`docker restart` / 路由器重启都不会丢；
- 退出（崩溃、DNS 失败等）30 秒后自动重启，`/diag` 的 `authd 续期` 里能看到 `restarts`；
- 第一轮立刻鉴权并 `POST /admin/token`，之后每 `authd_interval`（默认 10800 秒）刷新一次；
- 启动前会扫描 `/proc`，发现别处已有 authd（例如手动 `docker exec` 起的）就先不抢，等它退出再接管，**避免双实例互相踢会话**。

相关配置（`config.json`）：

```json
{"authd_autostart": true, "authd_interval": 10800, "authd_iface": "eth3",
 "authd_src_ip": "", "authd_push": ""}
```

`authd_src_ip` 优先，留空则用 `iptv_src_ip`；`authd_push` 留空时自动拼
`http://127.0.0.1:<listen 端口>/admin/token`。想临时关掉就设 `authd_autostart: false` 后重启。

确认状态：

```sh
curl -s http://192.168.2.1:8088/diag | grep -A6 'authd 续期'
docker logs --tail 20 iptv-gw | grep authd
```

**手动 `docker exec` 跑 authd 只用于排障**，跑完记得让它退出，并且不要与托管实例长期并存。

## 四、参数

| 参数 | 说明 |
|---|---|
| `--mac` / `--stbid` | 换盒子时改这两个 |
| `--blob` | 换盒子/换线路后重新抓一次 encrytoken 的 URL 取新值 |
| `--iface` / `--src-ip` | 指定源接口或源 IP（专网段） |
| `--auth-ip` | 授权服务 IP，默认 DNS 解析；DNS 不通时填 111.20.43.8 |
| `--live-ip` | playauth 服务 IP，默认 111.20.34.223 |
| `--portal` | 跳过第 ① 步直接给 portal |
| `--push` | token 推给主服务（`POST /admin/token`） |
| `--verify` / `--cid` | 用指定频道验证 token 是否真能用 |
| `--interval` | 刷新间隔，0 = 按 expires_in 的 75%（约 3 小时） |
| `--once` / `--debug` | 跑一次就退出 / 打印原始响应 |

## 五、已确认的结论

1. **playauth 不会给组播地址**。不管从家宽还是专网调，返回的 `playurl` 都是 CDN 单播 m3u8。
   组播是另一套体系：固定池 `239.10.3.x:9000`，用 msd_lite 从 eth3 加入即可，实测 89 个地址能出流。
   所以"要不要额外心跳保活"这个问题不存在，组播根本不经 playauth。
2. `/itv/license/`（Header 带 token、`Content-Length: 0`）可以跳过，playauth 依然 `returncode=0 Success`。
   只有出现"token 有效但播放 403"时才需要补这一步。
3. `access_token` 绑的是**宽带账号 + 盒子身份**，换线路或换盒子才需要重新申请；日常换 IP 不影响。
