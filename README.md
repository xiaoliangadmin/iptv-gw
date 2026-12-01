# iptv-gw — 运营商 IPTV 直播 / 7 天回看 / EPG 网关

把家里的 IPTV 专线接进内网，用一个 Docker 服务同时输出**组播直播**、**单播直播**、**7 天回看**和 **XMLTV 节目单**，所有客户端只导入一条订阅地址。

单文件 Python（纯标准库）+ `network_mode: host`，跑在 OpenWrt 路由器（实测 NanoPi R5S / ImmortalWrt）的 Docker 里，端口 `8088`。

> 本仓库是**脱敏公开版**：所有设备身份、宽带账号、专网地址都已替换成 `{{...}}` 占位符，按下面的表填成自己的值即可。
> 原始方案在陕西移动 GITV 平台（中兴 ZXV10 B860C3）上实测；其它省份/平台的接口参数可能不同，但整体思路通用。
>
> 配套图文教程：[从抓包开始，把 IPTV 做成一条订阅地址](https://www.netlabnote.top/posts/iptv-gateway-one-subscription/)

## 它能做什么

| 业务 | 链路 | 入口 | 媒体流量 |
|---|---|---|---|
| 组播直播 | msd_lite 从专网口加入组播 | `/mc.m3u` | 专线 |
| 单播直播（备用 / 外网） | 本服务代理 CDN HLS | `/live.m3u`、`/iptv.m3u` | 专线 |
| 7 天回看 | catchup 模板现签 TVOD | `/iptv.m3u` 的 catchup | 专线 |
| 节目单 | 拉运营商 EPG 转 XMLTV | `/epg.xml`、`/epg.xml.gz` | 家宽 |

组播是主用（一份流分发给所有终端，省带宽），单播是兜底（组播池里没有的频道、回看、外网访问）。

**不做什么**：不破解、不共享账号。token 绑本人的宽带线路 + 机顶盒身份，只适合自用。

## 工作原理

```
机顶盒/光猫 IPTV 口 ── eth3（DHCP，专网 IP {{IPTV_SRC_IP}}）
                         │
                         ├─ 策略路由：独立表 + 按源 IP 选表 → 专网网关 {{IPTV_GATEWAY}}
                         │
        ┌────────────────┴─────────────────┐
        │                                  │
   msd_lite :7088                    iptv-gw :8088
   组播 → HTTP-TS                     ├─ /live  单播直播（playauth 换签 → 拉 CDN → 改写成 /l/ 分片）
   （/mc.m3u）                        ├─ /c     回看（TVOD 换签 → /r/ 分片）
                                      ├─ /epg   XMLTV
                                      └─ /iptv.m3u  唯一订阅入口
```

三件事必须同时成立：

1. **专网口拿到 IP**，且 `hostname` 用完整 STBID（运营商按 STBID 准入）；
2. **策略路由**只对源地址 = 专网 IP 的流量生效（写 main 表会把家宽带偏）；
3. **服务只对 CDN 域名绑定专网源 IP**，鉴权与 EPG 仍走家宽（量只有几 KB）。

## 前置条件

- OpenWrt / ImmortalWrt 路由器，能装 Docker，至少 3 个网口（一个接 IPTV）；
- 家里有运营商 IPTV 业务，且能拿到机顶盒的 **MAC / STBID / option60 / 设备指纹**；
- 会抓一次 DHCP 包（见 `samples/option60.example.txt`）；
- 能接受"只给自己用"。

## 快速开始

```sh
git clone https://github.com/xiaoliangadmin/iptv-gw.git /root/iptv-gw && cd /root/iptv-gw

# 1. 生成配置
cp config.example.json config.json

# 2. 填自己的值（见下一节占位符表）
vi config.json

# 3. 部署：建镜像、起容器、自动写回 public_base
sh install.sh

# 4. 自检
curl http://192.168.2.1:8088/diag
```

客户端只导入一条地址：

```
http://<路由器IP>:8088/iptv.m3u
```

## 占位符与配置

仓库里出现的 `{{...}}` 都需要替换成你自己的值：

| 占位符 | 含义 | 从哪里来 | 填到哪 |
|---|---|---|---|
| `{{STB_MAC}}` | 机顶盒 MAC（冒号分隔） | 机顶盒机身标签 / 抓包 | `config.json` 的 `mac` 或环境变量 `STB_MAC` |
| `{{STB_MAC12}}` | 同上，12 位无分隔大写 | 去掉冒号 | 接口路径里（代码自动从 mac 生成） |
| `{{STB_ID}}` | 完整 STBID | 机顶盒标签 / 抓包 | `config.json` 的 `stbid` 或 `STB_ID` |
| `{{STB_SN}}` | 盒子序列号 | 机身标签 | 拼 DHCP option60 |
| `{{BLOB}}` | encrytoken 接口里的 256 位 hex 设备指纹 | 抓一次鉴权请求的 URL | `ENCRY_TOKEN` 环境变量或 `--blob` |
| `{{IPTV_SRC_IP}}` | 专网口 DHCP 拿到的地址 | `ip -4 addr show eth3` | `config.json` 的 `iptv_src_ip` 或 `IPTV_SRC_IP` |
| `{{IPTV_GATEWAY}}` | 专网网关 | 同接口默认路由 | `autostart.sh` 自动取，或用 `IPTV_GW` 覆盖 |
| `{{PORTAL}}` | 鉴权时随机下发的 portal | 运行时自动获取，一般不用填 | `config.json` 的 `portal` 可留空 |
| `{{BROADBAND_ACCOUNT}}` | 宽带账号（出现在鉴权返回体里） | 运营商 | **不需要填**，仅文档说明用 |

也可以全部用环境变量注入（Docker / compose 里更顺手）：

```sh
STB_MAC=aa:bb:cc:dd:ee:ff STB_ID=XXXX... IPTV_SRC_IP=100.100.x.x docker compose up -d
```

配置项说明（`config.example.json`）：

| 键 | 说明 |
|---|---|
| `partner` / `area` | 平台区域码（示例为某省 GITV） |
| `mac` / `stbid` / `portal` | 设备身份，`portal` 可留空由 authd 动态取 |
| `listen` / `public_base` | 监听地址与对外基地址（`install.sh` 会用 LAN IP 写回） |
| `iptv_src_ip` | 专网源 IP，CDN 请求绑定它才走专线 |
| `cdn_hosts` | 需要绑定专网源 IP 的域名前缀 |
| `extra_channels` | 追加到列表末尾的直连频道（不经代理，走家宽） |
| `authd_autostart` / `authd_interval` | 托管续期进程开关与间隔（默认 3 小时） |
| `msd_lite_base` | msd_lite 地址，组播列表入口 |
| `harvest` | 是否开 tcpdump 被动嗅探 token（默认关） |

## 输出接口

| 地址 | 作用 |
|---|---|
| `/iptv.m3u` | **唯一订阅入口**：分组 + catchup 回看 + EPG 头 |
| `/live.m3u` | 同样分组，不含回看模板 |
| `/mc.m3u` | 组播列表（直连 msd_lite） |
| `/replay.m3u?date=YYYYMMDD` | 整日回看，给不吃 catchup 的播放器 |
| `/live/<chnCode>.m3u8` | 单播直播，按频道现签 |
| `/c/<chnCode>.m3u8?b=&e=` | 回看入口，按起止时间现签 |
| `/epg.xml`、`/epg.xml.gz` | XMLTV 节目单 |
| `/map` | 单播与组播配对结果 |
| `/diag` | 八步自检：网络 / GITV token / 频道 / 节目单 / 回看 / access_token / authd 续期 / 换签 |
| `POST /admin/token` | 接收 authd 推送的新 token + portal |

## token 与自动续期

- 鉴权两步：`/itv/authenticationurl` 拿 `epgurl`（内含 portal）→ `/itv/encrytoken` 拿 `access_token`；
- `access_token` 有效期 14399 秒（4 小时），与 portal **成对**，换 portal 即换会话；
- `authd.py` 每 3 小时刷新并 `POST /admin/token`；
- **`app.py` 是容器 PID1，启动时把 `authd.py` 作为子进程托管**，容器重启自动跟随，退出 30 秒后自动重启；
- `/diag` 的 `authd 续期` 一步能看到 `state/pid/restarts/push_age_s`。

细节见 `docs/token-and-auth.md`。

## 目录结构

```
.
├─ app.py                 主服务（单文件，纯标准库）
├─ authd.py               token 刷新与推送
├─ autostart.sh           开机/接口变动：建策略路由 → 起容器 → 同步 iptv_src_ip
├─ install.sh             一键部署（首次从 config.example.json 生成 config.json）
├─ config.example.json    配置模板（无敏感值）
├─ Dockerfile / docker-compose.yml
├─ gen_groups.py          生成分组单播列表
├─ gen_mc.py              生成组播列表（校验地址、修端口、匹配 EPG）
├─ tools/tsname.py        从组播流解析 SDT 取真实台名
├─ samples/iptv-multicast.m3u   57 路组播示例
├─ samples/option60.example.txt DHCP option60 结构说明（脱敏）
└─ docs/
   ├─ openwrt-iptv-guide.md   从抓包到跑通的完整实战（长文）
   ├─ single-cast.md          单播链路：回看 / 备用 / 外网 / 排错
   └─ token-and-auth.md       鉴权链路与 token 机制
```

## 几条一定要知道的坑

1. `ip route add ... dev eth3` 不带 `via` → 内核当成直连网段发 ARP，包死在这一层；抓包只看到 `ARP, Request who-has`。
2. 专网路由写进 main 表 → 路由器自身和家宽流量被带偏；必须用独立表 + `ip rule from <专网IP>`。
3. `EncryToken` 不是 `access_token`，拿它调 playauth 必报 `ERR- 157031001: Find session failed`。
4. `docker exec -d` 起的 authd 会被 `docker restart` 杀掉，续期静默中断；交给 PID1 托管。
5. 只对 CDN 域名绑定专网源 IP；全量绑定会导致目标不在专网网段时包被丢弃。
6. `tcpdump` 在部分网卡驱动上抓不到组播包，判断组播是否出流只能看 `/proc/net/dev` 计数。
7. BusyBox `awk` 对 `/proc/net/dev` 用 `%d` 打印超过 2.1G 的计数会截断；差值恒 0 时要改用 `%.0f`。
8. msd_lite 不监听 `127.0.0.1`，本机测试必须用 LAN 地址。

更多坑位、实测数据、SDT 验名、回看签名流程都在 `docs/openwrt-iptv-guide.md`。

## 免责声明

- 仅限本人在自己的宽带线路上自用，**不要公开分享带 token 的播放地址**；
- 本仓库不含任何真实设备身份、宽带账号或运营商凭证；
- 接口与平台随时可能变化，遇到失效请按 `docs/` 里的排查路径定位，不要提交含敏感信息的日志/抓包。

## License

MIT
