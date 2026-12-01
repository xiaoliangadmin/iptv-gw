#!/usr/bin/env python3
# 用实测扫描结果校验旧组播表，修正端口、剔除失效、映射 tvg-id，生成组播 m3u
import re, json

BASE = "http://192.168.2.1:7088/rtp/"
SCAN = {}          # 239.10.3.x:9000 -> 字节数
for line in open("/tmp/scan3.txt", encoding="utf-8"):
    p = line.split()
    if len(p) == 3 and p[1] == "200" and p[2].isdigit() and int(p[2]) > 100000:
        SCAN[int(p[0])] = int(p[2])

CH = json.load(open("/tmp/channels.json", encoding="utf-8"))["data"]


def find_tid(name):
    """尽量把组播频道名对上频道表的 chnCode，用于 EPG"""
    n = name.strip()
    m = re.search(r"CCTV-(\d+)(\+)?", n)
    if m:
        num, plus = m.group(1), m.group(2)
        pat = r"CCTV-%s(PLUS|\+)?" % num
        cands = [c for c in CH if re.fullmatch(pat, (c.get("chnName") or "").replace("高清", "").strip())]
        if cands:
            for c in cands:
                if "高清" in (c.get("chnName") or ""):
                    return c["chnCode"]
            return cands[0]["chnCode"]
    for c in CH:
        cn = (c.get("chnName") or "").replace("高清", "").strip()
        if cn == n:
            return c["chnCode"]
    return ""


def parse_old(path):
    lines = open(path, encoding="utf-8").read().splitlines()
    out = []
    for i, l in enumerate(lines):
        if not l.startswith("#EXTINF"):
            continue
        name = l.split(",", 1)[-1].strip()
        g = (re.search('group-title="([^"]*)"', l) or [None, ""])[1]
        url = ""
        for j in range(i + 1, min(i + 4, len(lines))):
            if lines[j].startswith("http"):
                url = lines[j].strip()
                break
        if "/rtp/" not in url:
            continue
        out.append((g, name, url.split("/rtp/")[-1].strip()))
    return out


def main():
    items = parse_old("/Users/netmask/Desktop/tcpdump/shanxi_iptv.m3u")
    seen_addr, kept, dropped = {}, [], []

    for g, name, addr in items:
        ip, port = addr.rsplit(":", 1)
        last = int(ip.split(".")[-1])
        # 端口修正：8999 → 9000
        if port != "9000":
            addr = "%s:9000" % ip
        ok = last in SCAN
        if not ok:
            dropped.append((name, addr, "无流"))
            continue
        if addr in seen_addr:
            dropped.append((name, addr, "与「%s」重复" % seen_addr[addr]))
            continue
        seen_addr[addr] = name
        grp = {"组播-央视": "央视", "组播-卫视": "卫视", "组播-本地": "陕西本地"}.get(g, "其他")
        kept.append((grp, name, find_tid(name), addr))

    order = {"央视": 0, "卫视": 1, "陕西本地": 2, "其他": 3}
    kept.sort(key=lambda x: (order.get(x[0], 9), x[1]))

    out = ['#EXTM3U url-tvg="http://192.168.2.1:8088/epg.xml" x-tvg-url="http://192.168.2.1:8088/epg.xml"']
    for n, (grp, name, tid, addr) in enumerate(kept, 1):
        if tid:
            out.append('#EXTINF:-1 tvg-id="%s" tvg-name="%s" tvg-chno="%d" group-title="%s",%s'
                       % (tid, name, n, grp, name))
        else:
            out.append('#EXTINF:-1 tvg-name="%s" tvg-chno="%d" group-title="%s",%s'
                       % (name, n, grp, name))
        out.append(BASE + addr)
    open("/Users/netmask/Desktop/tcpdump/iptv-gw/iptv-multicast.m3u", "w", encoding="utf-8").write("\n".join(out) + "\n")

    print("旧表组播 %d 条 → 有效 %d 条，丢弃 %d 条" % (len(items), len(kept), len(dropped)))
    for nm, a, why in dropped:
        print("  丢弃: %-14s %-20s %s" % (nm, a, why))
    print("\n有效分组：")
    for grp in ("央视", "卫视", "陕西本地", "其他"):
        sub = [k for k in kept if k[0] == grp]
        if sub:
            print("  %-6s %d" % (grp, len(sub)))
    print("\ntvg-id 命中 %d / %d（其余无 EPG）" % (sum(1 for k in kept if k[2]), len(kept)))

    # 供 app.py 内置的常量
    with open("/tmp/mc_const.py", "w", encoding="utf-8") as f:
        f.write("MULTICAST_CHANNELS = [\n")
        for grp, name, tid, addr in kept:
            f.write('    ("%s", "%s", "%s", "%s"),\n' % (grp, name, tid, addr))
        f.write("]\n")


if __name__ == "__main__":
    main()
