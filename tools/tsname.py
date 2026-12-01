#!/usr/bin/env python3
# 从 msd_lite 拉 TS 流，解析 SDT 取频道名
import sys, urllib.request, socket, concurrent.futures

def decode(b):
    for enc in ('utf-8', 'gb18030', 'big5'):
        try:
            s = b.decode(enc).strip()
            if s and all(31 < ord(c) < 0xFFFD for c in s):
                return s
        except Exception:
            pass
    return b.decode('utf-8', 'ignore').strip()

def parse_names(buf):
    names = []
    chunks = []
    n = len(buf) - (len(buf) % 188)
    for off in range(0, n, 188):
        p = buf[off:off + 188]
        if p[0] != 0x47:
            continue
        pid = ((p[1] & 0x1F) << 8) | p[2]
        if pid != 0x11:          # SDT
            continue
        # payload 起始偏移取决于 adaptation_field_control
        afc = (p[3] >> 4) & 0x03
        if afc in (0, 2):        # 无 payload
            continue
        i = 4
        if afc == 3:             # 有调整字段，需跳过
            i = 5 + p[4]
        if i < 188:
            chunks.append(p[i:])

    # SDT section 常跨包，先拼成连续 buffer 再按 section_length 切
    data = b"".join(chunks)
    pos = 0
    while pos + 3 <= len(data):
        idx = data.find(b"\x42", pos)      # table_id 0x42 = actual TS SDT
        if idx < 0 or idx + 3 > len(data):
            break
        slen = ((data[idx + 1] & 0x0F) << 8) | data[idx + 2]
        if slen < 9 or idx + 3 + slen > len(data):
            pos = idx + 1
            continue
        sec = data[idx: idx + 3 + slen]
        pos = idx + 3 + slen
        body = sec[11:3 + slen - 4]
        j = 0
        while j + 5 <= len(body):
            dlen = ((body[j + 3] & 0x0F) << 8) | body[j + 4]
            ds = body[j + 5:j + 5 + dlen]
            j += 5 + dlen
            k = 0
            while k + 2 <= len(ds):
                tag = ds[k]; ln = ds[k + 1]; d = ds[k + 2:k + 2 + ln]; k += 2 + ln
                if tag == 0x48 and len(d) > 3:
                    pl = d[1]; q = 2 + pl
                    if q < len(d):
                        nl = d[q]; nm = d[q + 1:q + 1 + nl]
                        if nm:
                            t = decode(nm)
                            t = "".join(c for c in t if c.isprintable() and not (0xA0 <= ord(c) <= 0xFF)).strip()
                            if t:
                                names.append(t)
    return names

def probe(ip, port, sec=10, base='http://192.168.2.1:7088'):
    url = '%s/rtp/%s:%s' % (base, ip, port)
    buf = b''
    try:
        r = urllib.request.urlopen(url, timeout=sec + 1)
        end = __import__('time').time() + sec
        while __import__('time').time() < end and len(buf) < 6 * 1024 * 1024:
            ch = r.read(65536)
            if not ch:
                break
            buf += ch
        r.close()
    except Exception as e:
        return None, 'ERR:%s' % e
    ns = parse_names(buf)
    return (ns[0] if ns else None), '%dKB' % (len(buf) // 1024)

if __name__ == '__main__':
    ip, port = sys.argv[1], sys.argv[2]
    print(probe(ip, port))
