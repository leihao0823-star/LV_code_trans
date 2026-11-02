import struct, sys, os, json, binascii

def parse_rsrc(path):
    data = open(path, 'rb').read()
    if data[:6] != b'RSRC\r\n':
        return None
    info_off, info_size, data_off, data_size = struct.unpack('>IIII', data[16:32])
    info = data[info_off:info_off+info_size]
    n = struct.unpack('>I', info[0x34:0x38])[0]
    entries = []
    p = 0x38
    for _ in range(n):
        tid = info[p:p+4].decode('latin1')
        rid, off = struct.unpack('>II', info[p+4:p+12])
        entries.append({'type': tid, 'id': rid, 'off': off})
        p += 12
    for i, e in enumerate(entries):
        nxt = entries[i+1]['off'] if i+1 < len(entries) else data_size
        e['size'] = nxt - e['off']
        e['file_off'] = data_off + e['off']
        e['sha256_size'] = e['size']
    return {'path': path, 'file_size': len(data), 'data_off': data_off,
            'data_size': data_size, 'count': n, 'resources': entries, '_data': data}

def extract(path, outdir):
    r = parse_rsrc(path)
    if not r: return None
    os.makedirs(outdir, exist_ok=True)
    data = r.pop('_data')
    for e in r['resources']:
        raw = data[e['file_off']:e['file_off']+e['size']]
        fn = os.path.join(outdir, f"{e['type']}_{e['id']}.bin")
        open(fn, 'wb').write(raw)
        e['extracted'] = fn
        # printable strings
        s = []
        cur = bytearray()
        for c in raw:
            if 32 <= c < 127:
                cur.append(c)
            else:
                if len(cur) >= 5: s.append(cur.decode('latin1'))
                cur = bytearray()
        if len(cur) >= 5: s.append(cur.decode('latin1'))
        e['strings'] = s
    return r

if __name__ == '__main__':
    mode = sys.argv[1]
    if mode == 'list':
        for path in sys.argv[2:]:
            r = parse_rsrc(path)
            print(os.path.basename(path), 'size', r['file_size'], 'count', r['count'])
            for e in r['resources']:
                print(f"  {e['type']:4s} id={e['id']:<3d} off=0x{e['off']:06x} size={e['size']:6d} fileoff=0x{e['file_off']:06x}")
    elif mode == 'extract':
        outdir = sys.argv[2]
        for path in sys.argv[3:]:
            r = extract(path, os.path.join(outdir, os.path.splitext(os.path.basename(path))[0]))
            print(json.dumps(r, indent=1, ensure_ascii=False))
    elif mode == 'strings':
        for path in sys.argv[2:]:
            r = parse_rsrc(path)
            print('='*20, os.path.basename(path))
            for e in r['resources']:
                print(f"-- {e['type']} id={e['id']} size={e['size']}")
