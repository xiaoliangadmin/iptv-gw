# 单播链路使用说明（7 天回看 / 直播备用 / 外网访问）

## 什么时候用单播

组播（`/mc.m3u`）是主用，省带宽、延迟低，但组播池里只有 57 路，且**只能在家里的局域网内看**。
下面三种情况要靠单播：

1. 组播池里没有的频道（部分卫视、部分地方台）；
2. 回看（时移是 CDN 业务，天然单播）；
3. 手机/平板在外网访问（映射 8088 出去之后）。

## 三条链路

```
播放器 → http://192.168.2.1:8088/iptv.m3u
          ├─ 直播：/live/<chnCode>.m3u8   → gitv_live 调度 → playauth 换签 → 拉 CDN 分片 → 改写成本地地址
          ├─ 回看：catchup 模板 /c/…      → history 鉴权 → TVOD 换签 → 拉 CDN 分片 → 改写成本地地址
          └─ 节目单：/epg.xml.gz          → chnDayEpg 拉取 → 缓存 → 转 XMLTV
```

只有 EPG 那一步（节目单）不需要 token；直播和回看都要有效的 `access_token`，没有就是
`ERR- 157031001: Find session failed`。

## token 从哪来

不再靠抓包。`authd.py` 走两条接口自己申请：

```
① GET /itv/authenticationurl/<MAC12>/ygyhclient       ← 从 epgurl 里取 portal
② GET /itv/encrytoken/<portal>/...                    ← 拿到 access_token
```

每 3 小时刷一次，刷完 `POST /admin/token` 推给主服务。**token 和 portal 是成对的**，
所以二者必须一起更新。续期进程由 `app.py`（容器 PID1）托管：容器重启后它会重新鉴权并推送，
不需要再手动补一次 `--once --push`。

手动注入也行：

```sh
curl -X POST http://127.0.0.1:8088/admin/token \
  -H 'Content-Type: application/json' \
  -d '{"gitv_token":"...","access_token":"...","portal":"111.21.23.x:33200"}'
```

## 怎么让单播也走专线

调度和 CDN 都落在专网段，但光有路由不够：`ip rule` 按**源地址**选表，服务进程默认用家宽源 IP 发请求。
所以代码里对 CDN 显式绑定：

```python
IPTV_SRC = "{{IPTV_SRC_IP}}"

def _conn(url, timeout=20):
    p = urlsplit(url)
    sa = (IPTV_SRC, 0) if is_cdn(p.hostname) else None
    return http.client.HTTPConnection(
        p.hostname, p.port or 80, timeout=timeout, source_address=sa)
```

`is_cdn` 命中 `cdn_hosts`（`dbiptv.sn.chinamobile.com`）、`39.134.*`、`211.137.*`。
`sa=None` 时行为和默认完全一致，所以鉴权、EPG 这些不受影响。

**只绑 CDN，别全绑。** 绑了专网源 IP，目标就必须落在 `table 101` 的网段里，否则包从 pppoe 出去
带着专网源地址会被丢弃。

`config.json` 里 `iptv_src_ip` 要跟着 eth3 的 DHCP 地址走，`autostart.sh` 已经在接口变动时同步并重启服务。

## 实测（2026-12-01）

| 场景 | eth3（专线） | pppoe（家宽） |
|---|---|---|
| 组播直播 4 秒 | 5559 KB | 12 KB |
| 单播直播，m3u8 + 2 个切片 | 12811 KB | 1 KB |
| 回看，1 个切片（6.2 MB） | 6472 KB | 2 KB |
| 节目单一次刷新 | 4 KB | 2850 KB |

结论：**媒体面全在专线，节目单全在家宽，鉴权和调度的信令以 KB 计、也走家宽。**

## 客户端

- 播放列表：`http://192.168.2.1:8088/iptv.m3u`——**所有客户端只用这一个地址**。113 台去重后分 9 组（央视 19 / 卫视 34 / 陕西本地 11 / 影视剧场 7 / 体育 4 / 纪实科教 13 / 少儿卡通 3 / 购物生活 18 / 其他 4），带 catchup 模板
- 只要直播：`http://192.168.2.1:8088/live.m3u`（同一套分组，不带回看）
- 组播直播：`http://192.168.2.1:8088/mc.m3u`（57 台，走 msd_lite）
- EPG：列表头已带 `url-tvg` / `x-tvg-url`，手动填 `http://192.168.2.1:8088/epg.xml.gz`
- 回看：TiviMate / Televizo 点节目单往期节目即可；VLC / Kodi 用 `/replay.m3u?date=YYYYMMDD`

## 带宽

单播每一路是独立的一份流，实测一路高清约 6~10 Mbps：

| 场景 | 出口占用 |
|---|---|
| 1 台看 1 路单播 | 约 6~10 Mbps（专线） |
| 3 台看 3 路 | 约 20~30 Mbps |
| 同样 3 台看组播 | 约 5 Mbps（一份组播分发到 3 台） |

这就是组播存在的意义。日常看直播优先用 `/mc.m3u`，单播留给回看和外网。

## 排错

1. `/diag` 八步，先看 `access_token`、`authd 续期` 与「换签实测」。
2. 单台：`curl -s "http://192.168.2.1:8088/live/G_CCTV-5-HD.m3u8" | head`，应返回 `#EXTM3U` 与 `/l/...` 分片。
3. 分片：把返回的第一条分片地址整个 curl，应拿到 `video/mpeg` 的 TS，几 MB。
4. 500 且 body 是 `Find session failed` → token 与 portal 不同会话。看 `/diag` 的 `authd 续期`：
   正常是 `state=running` 且 `push_age_s` 递增；异常就 `docker restart iptv-gw`，托管会自己重登并推送。
5. 502 / 超时 → `ip route get 39.134.21.14` 看是否走 eth3；`iptv_src_ip` 是否还是 eth3 当前地址。
