#!/usr/bin/env python3
# 把 iptv.m3u / live.m3u 重新归类分组（央视 / 卫视 / 陕西本地 / 影视 / 体育 / 纪实科教 / 少儿 / 购物生活 / 专业 / 其他）
# 同频道多版本（标清/高清/12M/265）去重，保留更优的一条
import re, sys, os

SRC_DIR = os.path.dirname(os.path.abspath(__file__))

GROUP_ORDER = ["央视", "卫视", "陕西本地", "影视剧场", "体育", "纪实科教",
               "少儿卡通", "购物生活", "专业频道", "其他"]

# 显式映射（按显示名，去掉“高清/HD/4K”后匹配）
EXPLICIT = {
    "家庭影院": "影视剧场", "怀旧剧场": "影视剧场", "动作电影": "影视剧场",
    "影迷电影": "影视剧场", "第一剧场": "影视剧场", "风云剧场": "影视剧场",
    "热播好剧": "影视剧场", "CHC家庭影院": "影视剧场",

    "风云足球": "体育", "央视台球": "体育", "高尔夫网球": "体育", "快乐垂钓": "体育",

    "老故事": "纪实科教", "世界地理": "纪实科教", "金鹰纪实": "纪实科教",
    "兵器科技": "纪实科教", "电视指南": "纪实科教", "中学生": "纪实科教",
    "早期教育": "纪实科教", "卫生健康": "纪实科教", "书画": "纪实科教",
    "地方戏曲": "纪实科教", "央视文化精品": "纪实科教",

    "金鹰卡通": "少儿卡通", "嘉佳卡通": "少儿卡通", "优漫卡通": "少儿卡通",

    "置业频道": "其他", "女性时尚": "其他",
    "CETV-1": "纪实科教", "CETV-4": "纪实科教", "快乐购": "购物生活",
}

def bare(name):
    """去掉画质/编码后缀，用于判断频道本体"""
    n = name
    for s in ("高清", "超清", "HD", "hd", "4K", "4k", "12M", "265", "HEVC"):
        n = n.replace(s, "")
    return n.strip(" -")

def classify(tid, name):
    n = bare(name)
    if n in EXPLICIT:
        return EXPLICIT[n]
    # 央视标准频道
    if re.fullmatch(r"CCTV-\d+(PLUS|\+)?", n) or n in ("CGTN", "CCTV-NEWS"):
        return "央视"
    if n.startswith("CCTV-") and re.search(r"(台球|高尔夫|文化|卫生|台球)", n):
        return "专业频道"
    # 卫视（含农林/兵团/北京卫视4k）
    if "卫视" in n:
        return "卫视"
    # 陕西 / 西安本地
    if re.fullmatch(r"陕西[一二三四五六七八九十]套", n) or n.startswith("西安") or n.startswith("陕西卫视") is False and re.fullmatch(r"陕西[一二三四五六七八]", n):
        return "陕西本地"
    if re.match(r"西安[-－]?[0-9一二三四]", n) or "西安教育" in n or "丝路" in n:
        return "陕西本地"
    # 购物 / 生活
    if "购物" in n or "聚鲨" in n or "优选" in n or "生活" in n or "康养" in n or "健康养生" in n:
        return "购物生活"
    if tid.startswith("GITV-GG"):
        return "购物生活"
    return "其他"

def quality_rank(name, tid):
    """越大越优：高清 > 非高清；非 265 优先"""
    r = 0
    if "4K" in name or "4k" in name:
        r += 30
    if "高清" in name or "-HD" in tid or tid.endswith("-HD") or "-HQ" in tid:
        r += 20
    if "12M" in name or "MD" in tid:
        r += 10
    if "265" in tid or "265" in name:
        r -= 5
    return r

def parse(path):
    items = []
    lines = open(path, encoding="utf-8").read().splitlines()
    for i, ln in enumerate(lines):
        if not ln.startswith("#EXTINF"):
            continue
        tid = (re.search(r'tvg-id="([^"]*)"', ln) or [None, ""])[1]
        nm = (re.search(r'tvg-name="([^"]*)"', ln) or [None, ""])[1]
        if not nm:
            m = re.search(r',(.+)$', ln)
            nm = m.group(1).strip() if m else tid
        url = ""
        for j in range(i + 1, min(i + 4, len(lines))):
            if lines[j].startswith("http"):
                url = lines[j].strip()
                break
        items.append({"tid": tid, "name": nm, "url": url,
                      "catchup": re.search(r'catchup-source="[^"]*"', ln),
                      "line": ln})
    return items

def build(src, out, keep_catchup):
    items = parse(src)
    # 去重：同一频道本体，保留画质最优
    best = {}
    for it in items:
        key = (bare(it["name"]).upper(), )
        cur = best.get(key)
        if cur is None or quality_rank(it["name"], it["tid"]) > quality_rank(cur["name"], cur["tid"]):
            best[key] = it
    picked = list(best.values())

    for it in picked:
        it["group"] = classify(it["tid"], it["name"])

    order = {g: i for i, g in enumerate(GROUP_ORDER)}
    picked.sort(key=lambda x: (order.get(x["group"], 99), x["name"]))

    out_lines = ['#EXTM3U url-tvg="http://192.168.2.1:8088/epg.xml" x-tvg-url="http://192.168.2.1:8088/epg.xml"']
    stat = {}
    for n, it in enumerate(picked, 1):
        g = it["group"]
        stat[g] = stat.get(g, 0) + 1
        cu = ""
        if keep_catchup and it["catchup"]:
            cu = " " + it["catchup"].group(0)
        out_lines.append('#EXTINF:-1 tvg-id="%s" tvg-name="%s" tvg-chno="%d" group-title="%s"%s,%s'
                         % (it["tid"], it["name"], n, g, cu, it["name"]))
        out_lines.append(it["url"])
    open(out, "w", encoding="utf-8").write("\n".join(out_lines) + "\n")
    print("== %s ==" % os.path.basename(out))
    print("  原始 %d 条 → 去重后 %d 条" % (len(items), len(picked)))
    for g in GROUP_ORDER:
        if stat.get(g):
            print("  %-6s %3d" % (g, stat[g]))

if __name__ == "__main__":
    build(os.path.join(SRC_DIR, "iptv.m3u"), os.path.join(SRC_DIR, "iptv-grouped.m3u"), True)
    build(os.path.join(SRC_DIR, "live.m3u"), os.path.join(SRC_DIR, "live-grouped.m3u"), False)
