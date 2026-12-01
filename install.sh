#!/bin/sh
# OpenWrt 一键部署：sh install.sh [路由器LAN_IP]
set -e
cd "$(dirname "$0")"

RAW="${1:-$(uci get network.lan.ipaddr 2>/dev/null || echo 192.168.2.1)}"
ROUTER_IP="${RAW%%/*}"          # uci 新版会返回 192.168.2.1/24，这里去掉掩码
PORT=8088

case "$ROUTER_IP" in
  *[!0-9.]*|"") echo "取到的 IP 不合法：$RAW，改用 192.168.2.1"; ROUTER_IP=192.168.2.1 ;;
esac

# 首次部署：从示例生成配置，需要先填 MAC / STBID / portal（或改用环境变量）
if [ ! -f config.json ]; then
  cp config.example.json config.json
  echo "已生成 config.json，请先填写 stbid、mac 等字段（见 README 的占位符表）"
fi

[ -f state.json ] || echo '{}' > state.json

sed -i "s|\"public_base\": *\"[^\"]*\"|\"public_base\": \"http://$ROUTER_IP:$PORT\"|" config.json
echo "public_base -> http://$ROUTER_IP:$PORT"

echo "---- build ----"
if ! docker build --network host -t iptv-gw:latest . ; then
  echo "!! 装 tcpdump 失败，改用无 tcpdump 镜像（嗅探后续用宿主 tcpdump + /admin/token 注入）"
  docker build --network host --build-arg WITH_TCPDUMP=0 -t iptv-gw:latest .
fi

echo "---- run ----"
docker rm -f iptv-gw >/dev/null 2>&1 || true
docker run -d --name iptv-gw --network host --restart unless-stopped \
  --cap-add NET_RAW --cap-add NET_ADMIN \
  -e TZ=Asia/Shanghai \
  -v "$PWD/config.json:/app/config.json" \
  -v "$PWD/state.json:/app/state.json" \
  iptv-gw:latest >/dev/null

sleep 5
echo "---- /diag ----"
curl -s "http://127.0.0.1:$PORT/diag" || echo "自检请求失败，查看 docker logs iptv-gw"
echo
echo "订阅(推荐): http://$ROUTER_IP:$PORT/iptv.m3u   <- 客户端只导入这一个"
echo "直播 m3u   : http://$ROUTER_IP:$PORT/live.m3u"
echo "整日回看   : http://$ROUTER_IP:$PORT/replay.m3u?date=$(date +%Y%m%d)"
echo "EPG        : http://$ROUTER_IP:$PORT/epg.xml.gz"
echo "对齐检查   : http://$ROUTER_IP:$PORT/map"
