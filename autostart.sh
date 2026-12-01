#!/bin/sh
# IPTV 网关自启：专网策略路由 + 容器 + token 续期
# 用法：/root/iptv-gw/autostart.sh，由 /etc/rc.local 和 /etc/hotplug.d/iface/ 调用
# 环境变量：IPTV_IFACE（默认 eth3）、IPTV_GW（不填则从该接口的默认路由里取）

IFACE="${IPTV_IFACE:-eth3}"

SRC=$(ip -4 -o addr show dev "$IFACE" 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -1)
[ -z "$SRC" ] && { logger -t iptv "$IFACE 无 IP，跳过"; exit 0; }

# 专网网关：先取该接口上的默认路由，取不到就用 IPTV_GW
GW="${IPTV_GW:-$(ip route show dev "$IFACE" 2>/dev/null | awk '/ via /{print $3; exit}')}"
[ -z "$GW" ] && { logger -t iptv "$IFACE 没取到网关，设置 IPTV_GW 后重试"; exit 0; }

# 专网目标网段必须经网关转发；写成 dev eth3 会被当直连网段、只发 ARP 而不通
# 111.20/111.21 = 鉴权与播放调度；211.137 + 39.134 = CDN（直播与回看的单播流）
for n in 111.20.0.0/16 111.21.0.0/16 211.137.0.0/16 39.134.0.0/16; do
    ip route add "$n" via "$GW" dev "$IFACE" table 101 2>/dev/null
done

# 仅源地址=专网接口的流量走专网，家宽侧服务不受影响
ip rule add from "$SRC" table 101 priority 1001 2>/dev/null
logger -t iptv "策略路由就绪 src=$SRC gw=$GW"

# 容器
if ! docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^iptv-gw$'; then
    docker start iptv-gw >/dev/null 2>&1
    sleep 8
fi

# 专网接口是 DHCP，IP 变了要同步 CDN 源绑定地址，否则回看会悄悄退回走家宽
CUR=$(docker exec iptv-gw python3 -c "import json;print(json.load(open('/app/config.json')).get('iptv_src_ip',''))" 2>/dev/null)
if [ "$CUR" != "$SRC" ]; then
    docker exec iptv-gw python3 -c "import json;p='/app/config.json';c=json.load(open(p));c['iptv_src_ip']='$SRC';json.dump(c,open(p,'w'),ensure_ascii=False,indent=1)" 2>/dev/null
    logger -t iptv "iptv_src_ip 更新为 $SRC，重启服务"
    docker restart iptv-gw >/dev/null 2>&1
    sleep 8
fi

# token 续期由 app.py（容器 PID1）托管的 authd 子进程负责，容器起来就自动续期
# 不要再用 docker exec 起 authd：exec 进程会被 docker restart 杀掉，且会和托管实例双跑互踢会话
logger -t iptv "自启完成（authd 由 app.py 托管）"
exit 0
