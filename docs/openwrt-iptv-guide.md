# 把运营商 IPTV 搬进 OpenWrt：全屋免盒子实战总结

> 环境：陕西移动 / GITV 平台 / 中兴 ZXV10 B860C3 / 友善 R5S + ImmortalWrt
> 说明：本文按「一遍成功」的标准流程编写，可直接当视频教程脚本用。

---

## 一、这套方案最终做到了什么

一台软路由接上光猫的 IPTV 口，家里所有设备（Apple TV、手机、平板、电视盒子）不用再接运营商的机顶盒，就能看：

| 能力 | 实现方式 | 实测 |
| --- | --- | --- |
| 直播（单播 HLS） | 运营商 CDN，服务端代理转发 | 单路 5–6.3 Mbps |
| 直播（组播，省带宽） | msd_lite 从专网 join | 实测 89 个地址可出流，去重后保留 57 路，单路约 5.2 Mbps |
| 7 天回看 | catchup 模板按时间段换签 | 正常 |
| 节目单 EPG | 拉运营商 EPG 转 XMLTV | 2.85 MB / 152 频道，57 路组播里 56 路有条目 |

关键点只有一个：**让路由器以一个"合法机顶盒"的身份接入 IPTV 专网**，拿到专网 IP 和业务 token，剩下的都是常规 HTTP 代理的活。

第二条主线是**把流量从家宽挪到专线**：组播天然走 eth3，回看只要让请求绑定专网源 IP 也能走 eth3。实测播放 4 秒组播，eth3 进 5559 KB，pppoe 只进 12 KB。

---

## 二、原理：家里其实有三张网

```
                    ┌─────────────────────────────┐
   光猫 INTERNET ───┤ eth0  pppoe-wan  10.52.x.x  │──→ 家宽上网
                    │                             │
   光猫 IPTV ───────┤ eth3  DHCP 100.109.x.x/21   │──→ IPTV 专网（本文主角）
                    │                             │
   家里设备 ────────┤ eth1/eth2  br-lan 192.168.2.1│──→ 内网
                    └─────────────────────────────┘
                            R5S / ImmortalWrt
```

三张网的用途完全不同：

- **家宽（pppoe）**：上互联网。IPTV 平台的地址公网也能直接访问（实测家宽 `curl 111.20.34.157` 一样返回 200），区别只在于流量从哪条线路出去、占不占家里带宽
- **IPTV 专网（eth3）**：DHCP 拿到 100.109.x.x，鉴权、调度、CDN、组播都在这个体系里；**组播只有从 eth3 join 才拿得到**，家宽侧没有
- **内网（br-lan）**：客户端在这里访问我们自建的服务

服务就架在路由器上，用 Docker 跑一个单文件 Python 服务，端口 8088。

---

## 三、准备工作

### 需要从机顶盒上拿到的四样东西

| 信息 | 从哪来 | 用途 |
| --- | --- | --- |
| 机顶盒 MAC | 机身标签 | 鉴权身份（只认 MAC，无账号密码） |
| STBID | 系统设置里 | DHCP option12 + 鉴权参数 |
| option60 串 | 抓包 DHCP | 专网准入（61 字节 hex） |
| 频道表 | 抓包里的 `/chnInfos` 请求 | 152 个频道的 chnCode 与内容 ID |

### 硬件与系统

- 软路由至少 3 个网口：1 个 WAN、1 个 IPTV、1 个以上 LAN
- 系统用 ImmortalWrt（内核 6.12），装好 Docker
- 客户端与路由器同一内网

---

## 四、第 1 步：抓包取证

### 抓包位点

把机顶盒接到一个可以被镜像的口上，或者在 OpenWrt 上做网桥，把机顶盒所在口和抓包口桥在一起，抓 `br-xxx`。

```sh
# 路由器上直接抓（机顶盒插在 eth1，抓 br-lan）
tcpdump -i br-lan -s 0 -w /tmp/iptv.pcap \
  '(udp port 67 or udp port 68) or (tcp port 80 and host 111.20.34.157)'
```

抓包期间做三件事，一次就能抓全：

1. **给机顶盒断电重启** —— 抓 DHCP 四步交互（option12/option60 就在这里）
2. **开机后进直播** —— 抓鉴权 `authenticationurl` / `encrytoken` 和频道列表请求
3. **切三个频道**（一个高清、一个 4K、一个普通台）—— 抓调度接口的应答

### 从包里要提出来的东西

| 目标 | 过滤特征 |
| --- | --- |
| DHCP option60 | DHCP Request / Discover 报文里的 option 60 字段，61 字节 hex |
| 频道表 | `GET /chnInfos/<区域码>/0.json`，返回 152 条 JSON |
| 鉴权 | Host 里带 `loginauth.gitv.tv` 的请求 |
| 调度 | Host 里带 `dispatcher.gitv.tv`，响应含 `multicastAddr` 或单播 `u` 字段 |

> 录制提示：这一段适合放一张「抓包结果四样东西」的对照表截图，比讲抓包细节更好懂。

---

## 五、第 2 步：专网接入

新建一个只跑 IPTV 的接口，**不要动原来的 wan 和 lan**：

```sh
uci set network.IPTV=interface
uci set network.IPTV.proto='dhcp'
uci set network.IPTV.device='eth3'
uci set network.IPTV.hostname='{{STB_ID}}'   # 完整 STBID
uci set network.IPTV.defaultroute='0'                              # 别抢默认路由
uci set network.IPTV.peerdns='0'                                   # 别用专网 DNS
uci add_list network.IPTV.sendopts='0x3c:<option60 的 61 字节 hex>'
uci commit network
/etc/init.d/network reload
```

验证：

```sh
ip -4 -br addr show eth3
# eth3  UP  {{IPTV_SRC_IP}}/21
```

### 这里有两个必踩的坑

**坑 1：`hostname` 必须写完整 STBID**

写短了或者写成 `OpenWrt`，DHCP 拿不到地址——运营商侧是按 STBID 做准入的。

**坑 2：`defaultroute` 一定要设 0**

不设的话，DHCP 会把专网网关塞成默认路由，你的家宽就断了，而且路由表会被搅乱，后面所有排查都会失真。

---

## 六、第 3 步：策略路由（全篇最大的坑）

专网拿到 IP 之后，直接 `curl` 专网地址大概率不通。原因不是运营商封了，而是**路由写错了**。

### 错误写法（很多人卡在这）

```sh
ip route add 111.20.0.0/16 dev eth3        # 错！
```

内核会把 `111.20.0.0/16` 当成**直连网段**，直接在你的 eth3 上发 ARP：

```
ARP, Request who-has 111.20.43.8 tell {{IPTV_SRC_IP}}
```

111.20.x 根本不在专网二层，没人应答，包就死在这一步。看起来像"网络不通"，实际上一个 TCP 包都没发出去。

### 正确写法：必须带网关

```sh
# 单独一张路由表，别污染 main 表
ip route add 111.20.0.0/16 via {{IPTV_GATEWAY}} dev eth3 table 101
ip route add 111.21.0.0/16 via {{IPTV_GATEWAY}} dev eth3 table 101
ip route add 211.137.0.0/16 via {{IPTV_GATEWAY}} dev eth3 table 101
# 回看 CDN，等第 8 步再补也行
ip route add 39.134.0.0/16 via {{IPTV_GATEWAY}} dev eth3 table 101

# 只让源地址是专网 IP 的流量走这张表
ip rule add from {{IPTV_SRC_IP}} table 101 priority 1001
```

验证（立刻能看到差别）：

```sh
curl -s -m 8 --interface {{IPTV_SRC_IP}} \
  -H "Host: sncmcc.loginauth.gitv.tv" \
  "http://111.20.43.8/itv/authenticationurl/..."
# http=200  time=0.012s
```

### 为什么不能直接加到 main 表

如果写 `ip route add 111.20.0.0/16 via {{IPTV_GATEWAY}} dev eth3`（不指定表），路由器自身访问鉴权服务也会被带进专网，结果家宽侧反而访问不通。

用「独立表 + 按源地址选表」的好处是：**只有一个 IP 的流量走专网，家宽和 LAN 完全不受影响**。

---

## 七、第 4 步：鉴权，token 是怎么来的

这一层是两步链路，缺一不可：

### 第一步：拿 portal 地址

```sh
GET http://sncmcc.loginauth.gitv.tv/itv/authenticationurl/<MAC12>/ygyhclient?<参数>
→ {"epgurl":"http://{{PORTAL}}/EPG/jsp/AuthenticationURL?Action=Login&UserID=<MAC12>..."}
```

注意返回的 `epgurl` 里藏了一个 **portal**（`111.21.23.x:33200`），**每次都不一样**。

### 第二步：拿 access_token

```sh
GET http://sncmcc.loginauth.gitv.tv/itv/encrytoken/<portal>/ygyhclient/<MAC12>/gitv/5.1.70/<BLOB>?<参数>
→ {"access_token":"32 位","refresh_token":"...","expires_in":"14399",
   "pppoeuser":"你的宽带账号","areaid":"29","groupid":"8888"}
```

### 三个关键认知

**认知 1：`EncryToken` 不是 `access_token`**

抓包里还有个 `/itv/authorize/` 接口会返回 `{"EncryToken":"32位大写hex"}`，拿它去调 playauth 一定失败：

```
ERR- 157031001: Find session failed
```

真正能用的是 `encrytoken` 接口返回的 `access_token`。

**认知 2：portal 必须和 token 成对使用**

playauth 的 URL 路径里带 portal，服务端是按 **portal + token 联合校验会话**的。portal 每次取 token都会变，如果你把 portal 写死在配置文件里，token 一换就会 `Find session failed`。

这是整套服务里最隐蔽的一个坑——现象是"上一秒还能播，换个时段全 500"。

**认知 3：token 只有 4 小时**

`expires_in=14399`（约 4 小时），`heartbit_interval=10800`（3 小时）。所以必须做续期，我做了个 `authd.py`：

- 每 3 小时从专网重新取 token
- 取到后用 `POST /admin/token` 推给主服务，**同时把 portal 一起推**
- 主服务收到成对的 token + portal 才更新，避免上面那个坑

续期进程**由主服务自己托管**，不要用 `docker exec` 起——容器是整套方案的运行单元，
`docker restart` 会把所有 `exec` 出来的进程一并杀掉，续期就静默中断了（这是踩过的坑，见坑位表第 19 条）。

`app.py` 是容器 PID1，启动时 `Popen` 一个 `authd.py` 子进程并看护：崩了 30 秒后重启，
容器重启后自动跟着起来。参数在 `config.json` 里给：

```json
{"authd_autostart": true, "authd_interval": 10800, "authd_iface": "eth3"}
```

### 还有一个事实

授权是绑**接入线路 + 设备 MAC** 的：返回体里的 `pppoeuser` 就是你的宽带账号。所以这套东西只能在你自己的线路上用。

---

## 八、第 5 步：起服务

单文件 Python（只用标准库），Docker 跑，`network_mode: host`：

```yaml
services:
  iptv-gw:
    build: .
    container_name: iptv-gw
    restart: unless-stopped
    network_mode: host      # 必须：要复用路由器上的专网策略路由
    cap_add:
      - NET_RAW             # 抓 token 用
      - NET_ADMIN
    volumes:
      - ./config.json:/app/config.json
      - ./state.json:/app/state.json
    environment:
      - TZ=Asia/Shanghai
```

### 为什么用 host 网络

容器要访问 111.20.x.x 的专网服务，而专网路由是通过 `ip rule from <源IP>` 实现的——只有 host 网络才能继承主机的路由策略。bridge 网络里容器有独立 IP，规则匹配不上。

### 服务对外路由

| 路径 | 作用 |
| --- | --- |
| `/` | 首页 |
| `/diag` | 一键体检（网络、token、EPG 逐项打勾） |
| `/live/<频道>.m3u8` | 直播，服务端代拉并换签 |
| `/l/<token>/<切片>` | 直播切片转发 |
| `/c/<频道>.m3u8?b=&e=` | 回看，按时间段换签 |
| `/r/<token>/<切片>` | 回看切片转发 |
| `/replay.m3u?date=` | 当天全部回看条目 |
| `/epg.xml` `/epg.xml.gz` | 节目单 |
| `/iptv.m3u` | **唯一订阅入口**：113 台按 9 个 `group-title` 分组 + catchup 回看 + EPG |
| `/live.m3u` | 同样分组，不含回看模板 |
| `/iptv-grouped.m3u`、`/live-grouped.m3u` | 与上面两个同内容的兼容别名 |
| `/channels.json` | 频道清单 |
| `/map` | 频道映射诊断 |
| `POST /admin/token` | 接收 authd 推的 token |

### 设计要点

- **切片转发而不是重定向**：客户端拿到的是 `192.168.2.1:8088/l/xxx.hls.ts`，实际数据由服务端向上游取。好处是客户端不需要能访问运营商 CDN，也能绕开部分 CDN 的区域限制。
- **直播列表每次实时拉上游 m3u8**：HLS 是滑窗，缓存会导致首个切片 404。
- **回看做时间窗偏移**：播放器可能给北京时间也可能给 UTC，服务端自动试三种偏移，落在 7 天窗口里的那个才用。

---

## 九、第 6 步：列表、回看、EPG

### 频道分组与去重

运营商给 152 个频道，里面大量同名不同画质的副本（`CCTV-1` 和 `CCTV-1高清`、`陕西八套` 两个 ID 等）。

按画质去重后剩 **113 个**，再按内容分成 9 组：

| 分组 | 数量 |
| --- | --- |
| 央视 | 19 |
| 卫视 | 34 |
| 陕西本地 | 11 |
| 影视剧场 | 7 |
| 体育 | 4 |
| 纪实科教 | 13 |
| 少儿卡通 | 3 |
| 购物生活 | 18 |
| 其他 | 4 |

保留策略：`-HD` / `-HQ` / `4K` 优先，`265` 编码降权（兼容性更好）。

分组逻辑直接写在服务里，频道表变了刷新列表就是新的，不需要外部脚本。

### 回看模板

```xml
#EXTINF:-1 tvg-id="CCTV-1-HD" tvg-name="CCTV-1高清" group-title="央视" \
  catchup="default" \
  catchup-source="http://192.168.2.1:8088/c/CCTV-1-HD.m3u8?b=${(b)yyyyMMddHHmmss}&e=${(e)yyyyMMddHHmmss}",CCTV-1高清
```

播放器需要支持 `catchup-source` 模板（TiviMate、Kodi + 插件、部分电视盒子固件都支持）。

### 客户端导入

```
http://192.168.2.1:8088/iptv-grouped.m3u
```

一个地址，直播 + 回看 + 节目单全都有。

---

## 十、第 7 步：组播，把直播搬到专线

单播 HLS 是 CDN 流量，从 pppoe 家宽出去。看一路高清 6 Mbps，家里再有人刷视频就互相挤。组播是运营商在专网里本来就分发的那一份，加入组就能拿，不占家宽出口。

### 服务端配置

```sh
uci set msd_lite.instance=instance
uci set msd_lite.instance.enabled=1
uci set msd_lite.instance.network='IPTV'                # 关键：从 eth3 加入
uci set msd_lite.instance.address='192.168.2.1:7088'
uci commit msd_lite
/etc/init.d/msd_lite restart
```

访问形式：`http://192.168.2.1:7088/rtp/239.10.3.34:9000`

### 实测哪些地址真的能出流

旧表里的地址不能直接信，逐个 curl：

```sh
for i in $(seq 1 110); do
  printf "%3d " $i
  curl -s -m 1.5 -o /dev/null -w "%{http_code} %{size_download}\n" \
    "http://192.168.2.1:7088/rtp/239.10.3.$i:9000"
done
```

判据：`http=200` 且 1.5 秒内超过 100 KB。1–110 这一段里有 **89 个有效**，其余是空响应或 503。

两个必须知道的细节：

- **必须用 LAN 地址测**。msd_lite 只监听 `192.168.2.1:7088`，打 `127.0.0.1` 全是 000。
- **必须串行跑**。BusyBox 上的 `xargs -P` 并发在这里不可用，返回 0 行，白等。

### 旧表要校验，不能直接抄

65 条组播里 59 条有效，丢掉的 6 条：

| 频道 | 地址 | 原因 |
| --- | --- | --- |
| 宁夏卫视 | 239.10.3.58 | 无流 |
| 青海卫视 | 239.10.3.59 | 无流 |
| 云南卫视 | 239.10.3.27 | 无流 |
| 陕西影视 | 239.10.3.76 | 无流 |
| 西安都市 | 239.10.3.101 | 无流 |
| 陕西体育休闲 | 239.10.3.79 | 与陕西乐家购物地址重复 |

还有一条端口修正：**广东卫视旧表写的是 `51:8999`，实际要 `:9000`**。8999 上只有 99 KB/2s，等于没流。

再往下就是**按地址去重**。旧表里有两条"央视网1""央视网2"，名字很唬人，实际是把同一路流换了张皮：

| 旧表名 | 地址 | SDT 读出来是 | 处理 |
| --- | --- | --- | --- |
| CCTV 央视网1 | 239.10.3.67 | `IPTV-5+` | 与已收录的 CCTV-5+（`239.10.3.36`）重复，删 |
| CCTV 央视网2 | 239.10.3.66 | `IPTV-3+` | 与已收录的 CCTV-3（`239.10.3.85`）重复，删 |

另外 **CCTV-5+ 的 `tvg-id` 原本错写成 `G_CCTV-5-HD`**，会和 CCTV-5 抢同一份节目单，要改成 `G_CCTV-5PLUS`。

去完重，59 条落到 **57 条**（央视 18、卫视 31、陕西本地 8）。这一步没什么技巧，就是：**先验能不能出流，再验地址有没有重复，最后验名字对不对**。三步都不要省。

### 频道名别猜，从流里读

旧表的名字是人工标的，和 EPG 频道表对不上（"陕西新闻资讯" vs 频道表里的"陕西一套"）。TS 流里带 SDT 表，里面有 service_name，直接读出来：

```sh
python3 tsname.py 239.10.3.73 9000
# ('ShanXi-1 HD', '6144KB')
```

实测的 8 个本地台：

| 组播地址 | SDT 读到的名称 | 频道表 chnCode | 中文名 |
| --- | --- | --- | --- |
| 239.10.3.73 | ShanXi-1 HD | `G_SHANXI-1` | 陕西一套 |
| 239.10.3.74 | ShanXi-2 HD | `G_SHANXI-2` | 陕西二套 |
| 239.10.3.75 | ShanXi-3 HD | `G_SHANXI-3` | 陕西三套 |
| 239.10.3.77 | ShanXi-5 HD | `G_SHANXI-5` | 陕西五套 |
| 239.10.3.79 | ShanXi-7 HD | `G_SHANXI-7` | 陕西七套 |
| 239.10.3.80 | ShanXi-8 HD | `G_SHANXI-8` | 陕西八套 |
| 239.10.3.95 | XIjiao HD | `G_XIANJIAOYU` | 西安教育台 |
| 239.10.3.100 | XATV1-SD-IPTV | `G_XIAN-1` | 西安-1 |

对上之后，57 条列表里有 56 条带 `tvg-id`，EPG 全亮。

### 自己写 SDT 解析会踩的三个坑

1. **3 秒抓不够**。SDT 周期长，3 秒只能拿到 2 个包，要拉到 8–10 秒。
2. **SDT section 跨包**。得先把所有 PID=0x11 的包 payload 拼成连续 buffer，再按 `section_length` 切，逐包解析一定会漏。
3. **payload 偏移按 `adaptation_field_control` 算**，不能用 continuity_counter 那几位凑，带调整字段的包会整体偏移。

最终列表：央视 18、卫视 31、陕西本地 8，EPG 命中 56/57。缺的那一条是厦门卫视——频道表里没有这个台，拉不到节目单，不影响播放。

---

## 十一、第 8 步：让回看也走专线

组播只解决直播。回看是 CDN 时移，天生是单播。但它同样能走专线，只要两件事对上。

### 先看 CDN 到底在哪

回看的目标不是写死的，DNS 解析才知道：

```sh
nslookup dbiptv.sn.chinamobile.com
# 39.134.21.14
```

而 `table 101` 里原来只有 `111.20 / 111.21 / 211.137` 三段，39.134 不在里面，所以回看老老实实从 pppoe 出去了。

### 两步：补路由 + 绑源 IP

```sh
ip route add 39.134.0.0/16 via {{IPTV_GATEWAY}} dev eth3 table 101
```

光有路由不够。服务进程默认用家宽源 IP 发请求，而 `ip rule` 是按源地址选表的，所以要在代码里显式绑定：

```python
IPTV_SRC = "{{IPTV_SRC_IP}}"

def _conn(url, timeout=20):
    p = urlsplit(url)
    sa = (IPTV_SRC, 0) if is_cdn(p.hostname) else None
    return http.client.HTTPConnection(
        p.hostname, p.port or 80, timeout=timeout, source_address=sa)
```

`sa=None` 时行为和改造前完全一致，所以只影响 CDN 请求。

### 绑定范围要克制

**只绑 CDN，别把整个 `gitv.tv` 后缀都绑进去。** 绑了专网源 IP，目标就必须落在 `table 101` 的网段里，否则包从 pppoe 出去却带着专网源地址，会被丢弃。

鉴权和 EPG 流量很小（EPG 一天拉一次 2.85 MB），留在家宽反而少一层依赖——域名解析一改就得跟着改，不值得。

### 实测

| 场景 | eth3（专线） | pppoe（家宽） |
| --- | --- | --- |
| 组播直播 4 秒 | 5559 KB | 12 KB |
| 单播直播 m3u8 + 2 个切片 | 12811 KB | 1 KB |
| 回看切片 6.2 MB | 6472 KB | 2 KB |
| 节目单一次全量刷新 | 4 KB | 2850 KB |

那几 KB 的 pppoe 是鉴权、调度请求和建连开销，内容实体全在专线。**节目单是唯一真正吃家宽的，2.85 MB，一天拉一两次，缓存期内客户端拿到的是本地 184 KB 的 gzip。**

所以精确表述是：**媒体面（组播、单播分片、回看分片）全在专线，节目单和几 KB 的信令在家宽。** 如果有人问你"是不是全走专线了"，把这张表给他看比说"是"更可信。

### 验证"真的没漏"

别只信数字，按网段抓：

```sh
tcpdump -i pppoe-wan -c 12 -nn \
  "net 111.20.0.0/16 or net 111.21.0.0/16 or net 211.137.0.0/16 or net 39.134.0.0/16"
```

触发 EPG、直播、回看全流程，一个包都不出现，才算干净。

---

## 十二、坑位速查表

按出现频率排序，每条都是「现象 → 原因 → 解法」：

| # | 现象 | 原因 | 解法 |
| --- | --- | --- | --- |
| 1 | 专网 curl 超时，抓包只见 ARP Request | `ip route add ... dev eth3` 不带 `via`，被当直连网段 | 加 `via <专网网关>` |
| 2 | 加了专网路由后，家宽侧访问鉴权反而失败 | 路由写进 main 表，把路由器自身流量带偏 | 用独立表 `table 101` + `ip rule from <专网IP>` |
| 3 | playauth 报 `Find session failed` | 用了 `EncryToken` 而不是 `access_token` | 用 `encrytoken` 接口的 token |
| 4 | 上一秒能播，之后全部 500 | portal 与 token 不配套（portal 写死或单边更新） | portal 和 token 必须成对更新 |
| 5 | 服务自动续期时反而把 token 弄坏 | 拿不到 token 时也更新了 portal | 只在真正拿到新 token 时才同步 portal |
| 6 | IPTV 接口一起来家宽就断 | DHCP 抢了默认路由 | `defaultroute='0'` |
| 7 | 机顶盒接网桥拿不到 IP | 网桥上跑的是 DHCP 客户端而不是服务端 | 用独立接口跑 DHCP client，别用 br-lan |
| 8 | 容器里访问不到专网 | bridge 网络匹配不上 `ip rule` | `network_mode: host` |
| 9 | 切片请求 404 | HLS 滑窗很短，缓存了旧列表 | 每次实时拉 m3u8，不缓存列表 |
| 10 | 回看参数正确但报 bad b/e | 播放器给的是 UTC，服务按北京时间解析 | 自动试 0 / ±8 小时三种偏移 |
| 11 | 列表里同一频道出现两三次 | 平台给的是不同画质副本 | 按画质去重，保留 `-HD`/`-HQ`/`4K` |
| 12 | 组播地址一个都拿不到 | 调度接口按源 IP 段下发，家宽侧只给单播 | 从专网侧发起，或用已确认的组播段 |
| 13 | 组播列表里有这条，但拉不出流 | 端口抄错（`8999` vs `9000`），或该地址已被下架 | 逐个 curl 实测，端口统一 `9000` |
| 14 | 组播频道名和 EPG 对不上 | 旧表名字是人工标的，不是流里的真台标 | 拉流解析 SDT，取 service_name |
| 15 | 重启容器后直播全报 `Find session failed` | 重启后 authd 未推送，旧 portal 的会话已被后续鉴权踢掉 | 主服务托管 authd，启动即重登并推送；确认 `/diag` 里 `authd 续期` 为 running |
| 16 | 绑了专网源 IP 后 EPG/鉴权全挂 | 目标域名解析不在 `table 101` 网段，包从 pppoe 出去却带专网源地址，被丢弃 | 只对 CDN 域名绑定，别全量绑 |
| 17 | 担心内网设备访问 IPTV 平台地址被"带跑" | 不会。路由按**源 IP** 选表，内网设备源是 192.168.x，走 main 表 | 无需处理，验证 `ip route get <目标>` 即可 |
| 18 | 列表里同一个地址出现两次，名字还不一样 | 旧表是按"频道名"人工整理的，没按地址去重 | 按地址去重，名字一律以流里 SDT 为准 |
| 19 | 续期"一直有效"，实则几小时后就全掉 | `docker exec -d` 起的 authd 被 `docker restart` 杀掉，且日志被丢弃、无痕 | 续期交给容器 PID1 托管，退出自动重启 |

---

## 十三、运维

### 开机自启（已落地）

`/root/iptv-gw/autostart.sh`，挂在 `/etc/rc.local` 和 `/etc/hotplug.d/iface/99-iptv`：

1. 从 eth3 取当前 IP（DHCP 变了也能跟上）
2. 建 `table 101` 路由（`111.20` / `111.21` / `211.137` / `39.134` 四段）+ `ip rule`
3. 启动容器
4. eth3 IP 变了就同步 `config.json` 里的 `iptv_src_ip` 并重启服务，否则回看会悄悄退回走家宽
5. authd 续期进程不用管，由 `app.py`（PID1）托管，容器起来就在跑

```sh
# 手动跑一次
/root/iptv-gw/autostart.sh

# 确认策略路由
ip rule show | grep 1001
ip route show table 101
```

### 日常排障三条命令

```sh
# 1. 服务体检
curl -s http://192.168.2.1:8088/diag | head -40

# 2. 专网是否通（绑源地址测试）
curl -s -m 8 --interface {{IPTV_SRC_IP}} -o /dev/null -w "%{http_code}\n" \
  "http://111.20.43.8/itv/authenticationurl/..."

# 3. 组播是否出流
curl -s -m 4 -o /dev/null -w "%{http_code} %{size_download}\n" \
  "http://192.168.2.1:7088/rtp/239.10.3.34:9000"
```

### 容量参考

| 场景 | 码率 | R5S 表现 |
| --- | --- | --- |
| 高清单路 | 5–6.3 Mbps | 轻松 |
| 4K 单路 | 约 31 Mbps | 可行 |
| 2–3 路并发 | 12–19 Mbps | 正常 |

上行只算「客户端数量 × 码率」，服务端是代拉不转码，CPU 压力很小。

---

## 十四、边界与合规

说清楚三件事：

1. **只限自用**：这套方案的身份是"你自己的机顶盒"，用的是你自己宽带的授权。token 绑接入线路，拿去分享给别人既不可靠也不合适。
2. **别碰别人的线路**：教程里的方法适用于自己的宽带和自有设备，请勿用于他人网络。
3. **运营商策略会变**：组播池地址会变（实测 `239.10.2.x:6140` 和 `239.10.3.x:9000` 都出现过），频道上下架也会变。所以单播频道走"实时拉列表"，组播清单则定期用 `gen_mc.py` 复核一遍有效性和 EPG 匹配。

---

## 附：视频章节建议

按 25–30 分钟成片规划，建议拆成上下两集：上集到第 6 节（接通为止），下集从第 7 节（服务、组播、坑位）。

| # | 章节 | 时长 | 屏幕上要有什么 |
| --- | --- | --- | --- |
| 1 | 开场：成品演示 | 1.5 min | 客户端里翻频道、拖回看、开节目单，先给结果 |
| 2 | 三张网的原理图 | 2 min | 光猫两个口、eth0/eth3/br-lan 的拓扑图 |
| 3 | 抓包取证 | 3 min | 抓包命令 + 四个关键结果的对照表（不放抓包细节） |
| 4 | 专网接入 | 3 min | uci 命令逐条敲，`ip -4 -br addr` 出现 100.109.x.x |
| 5 | 策略路由 | 4 min | **对比演示**：错写法的 ARP 抓包 ←→ 正确写法的 200 响应 |
| 6 | 鉴权与 token | 4 min | 两步请求的返回体，标出 access_token 与 portal；讲 4 小时有效期 |
| 7 | 起服务与列表 | 3 min | `/diag` 全绿、播放器导入分组列表、切台 |
| 8 | 组播省带宽 + 回看走专线 | 5 min | **左右对比**：放组播时 `pppoe` 计数几乎不动、`eth3` 一路涨；再演示回看切片同样吃满专线 |
| 9 | 坑位表复盘 | 2 min | 速查表整屏，逐条讲现象与解法 |
| 10 | 收尾与边界 | 1 min | 只限自用的说明 |

**第 5 节的对比演示是全片最有价值的一段**：同一个 curl，错误路由下只看到 `ARP, Request who-has`，正确路由下 0.012 秒返回 200。观众一眼就懂"不通"到底卡在哪一层。

**第 8 节建议也做对比**：两个终端并排 `while true; do grep eth3 /proc/net/dev; done`，一边播组播一边刷网页，直观看到"看直播不抢家里网速"。

---

## 附：文件清单

| 文件 | 作用 |
| --- | --- |
| `app.py` | 主服务，单文件 ThreadingHTTPServer，纯标准库 |
| `authd.py` | token 自动续期 + 推送（token 与 portal 成对） |
| `autostart.sh` | 开机/接口变动时的自启脚本 |
| `config.json` | 频道区域、MAC、STBID、portal、端口等 |
| `state.json` | 运行时保存的 token / portal（权限 600） |
| `Dockerfile` / `docker-compose.yml` | 容器化 |
| `gen_groups.py` | 分组脚本（服务已内置同逻辑，此脚本作本地备用） |
| `gen_mc.py` | 组播列表生成：校验旧地址、修正端口、匹配 EPG、输出 m3u |
| `tsname.py` | 从组播流解析 SDT，取真实频道名（验名用） |
| `iptv-multicast.m3u` | 57 路组播列表（服务内置同一份数据） |
| `option60-真机原值.txt` | 机顶盒 DHCP option60 的原始值（照抄用） |

---

## 结尾：一句话总结

这套东西真正的难点就两个：**让路由以一个机顶盒的身份站进专网**，**把 token 和它绑定的 portal 一直保持成对新鲜**。这两件事解决了，剩下的全是 HTTP 转发，没有什么玄学。
