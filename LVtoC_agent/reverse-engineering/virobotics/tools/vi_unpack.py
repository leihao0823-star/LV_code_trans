import zlib, re, os, sys, json, hashlib

MAGICS = [(b'\x78\x01',), (b'\x78\x9c',), (b'\x78\xda',)]

def scan_zlib(buf, base=0, depth=0, max_depth=2):
    """Return list of decompressed blobs found in buf (recursive)."""
    out = []
    i = 0
    n = len(buf)
    while i < n - 1:
        if buf[i] == 0x78 and buf[i+1] in (0x01, 0x9c, 0xda):
            d = zlib.decompressobj()
            try:
                res = d.decompress(buf[i:i+4_000_000])
                if d.eof or len(res) > 16:
                    consumed = (len(buf) - i) - len(d.unused_data)
                    if 0 < consumed <= n - i and len(res) > 8:
                        out.append({
                            'offset': base + i,
                            'compressed_len': consumed,
                            'output_len': len(res),
                            'data': res,
                            'depth': depth,
                        })
                        i += max(consumed, 1)
                        continue
            except Exception:
                pass
        i += 1
    if depth < max_depth:
        for item in list(out):
            sub = scan_zlib(item['data'], 0, depth + 1, max_depth)
            for s in sub:
                s['parent_offset'] = item['offset']
            out.extend(sub)
    return out

def printable_strings(buf, minlen=4):
    s, cur = [], bytearray()
    for c in buf:
        if 32 <= c < 127:
            cur.append(c)
        else:
            if len(cur) >= minlen:
                s.append(cur.decode('latin1'))
            cur = bytearray()
    if len(cur) >= minlen:
        s.append(cur.decode('latin1'))
    return s

def extract_file(path, outdir):
    d = open(path, 'rb').read()
    streams = scan_zlib(d)
    os.makedirs(outdir, exist_ok=True)
    meta = {'path': path, 'file_size': len(d), 'streams': []}
    for k, s in enumerate(streams):
        fn = os.path.join(outdir, f"stream_{k:02d}_off{s['offset']:06x}_d{s['depth']}.bin")
        open(fn, 'wb').write(s['data'])
        meta['streams'].append({
            'index': k, 'offset': s['offset'], 'depth': s['depth'],
            'compressed_len': s['compressed_len'], 'output_len': s['output_len'],
            'sha256': hashlib.sha256(s['data']).hexdigest(),
            'file': fn,
            'strings': printable_strings(s['data']),
            'head_hex': s['data'][:48].hex(),
        })
    return meta

if __name__ == '__main__':
    if sys.argv[1] == 'extract':
        out = []
        for p in sys.argv[3:]:
            out.append(extract_file(p, os.path.join(sys.argv[2], os.path.splitext(os.path.basename(p))[0])))
        print(json.dumps(out, indent=1, ensure_ascii=False))
    elif sys.argv[1] == 'summary':
        for p in sys.argv[2:]:
            d = open(p, 'rb').read()
            ss = scan_zlib(d)
            print('='*20, os.path.basename(p), len(d), 'streams', len(ss))
            for s in ss:
                print(f"  off={s['offset']:#08x} comp={s['compressed_len']:6d} out={s['output_len']:7d} depth={s['depth']} head={s['data'][:24].hex()}")
                strs = printable_strings(s['data'], 5)
                if strs:
                    print('    strings:', str(strs[:14]))
