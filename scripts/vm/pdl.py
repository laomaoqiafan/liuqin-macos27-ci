#!/usr/bin/env python3
"""Fetch one IPSW member into the unixnu ipsw cache with parallel HTTP range requests.

The stock extractor (unixnu.ipsw.RangeFile) streams one 8 MiB range per request; on a link that
needs a fresh TLS session for every request (a cloud VM behind a proxy) that is well under 1 MiB/s.
This tool keeps the cache layout of unixnu.ipsw.Ipsw.extract(): it resumes the existing
<member>.partial prefix, fills the rest with N parallel ranges, verifies the pinned SHA-256 and
renames the result to <member> (+ the .json record), so the next build reuses it. With --decrypt
the AEA archive is decrypted right away (the same unixnu.ipsw.decrypt_aea call the build makes).

Run from the core checkout:  python3 scripts/vm/pdl.py OS [--threads 24] [--chunk-mib 16]
"""
import argparse
import hashlib
import json
import os
import struct
import sys
import threading
import time
import zlib
import urllib.request
from pathlib import Path


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('component', help='manifest component, e.g. OS or Cryptex1,SystemOS')
    ap.add_argument('--threads', type=int, default=24)
    ap.add_argument('--chunk-mib', type=int, default=16)
    ap.add_argument('--no-decrypt', action='store_true')
    args = ap.parse_args()

    root = Path.cwd().resolve()
    sys.path.insert(0, str(root / 'scripts'))
    os.environ.setdefault('UNIXNU_DEVICE', str(root / 'device'))
    os.environ.setdefault('UNIXNU_UNIQUE_CHIP_ID', '0x84750A0B0C0D0001')
    os.environ.setdefault('UNIXNU_LAB_PASSWORD', 'unixnu')
    from unixnu.cli import parser as cli_parser, prepare
    from unixnu.config import Context
    from unixnu.ipsw import Ipsw, decrypt_aea, sha256_file

    ctx = Context(cli_parser().parse_args(['build', 'kernel', '-D', str(root / 'device'), '--os', 'macos-27']))
    prepare(ctx, ['kernel'])
    src = Ipsw(ctx)
    name, size, _ = src.info(args.component)
    entry = src.zip.getinfo(name)
    if entry.compress_type not in (0, 8):
        raise SystemExit(f'{name} uses zip method {entry.compress_type}; only stored and deflate members are supported')
    fetch_size = entry.compress_size   # bytes the IPSW holds for this member (equal to size when stored)
    stream = src.stream
    stream.seek(entry.header_offset)
    header = stream.read(30)
    if header[:4] != b'PK\x03\x04':
        raise SystemExit('unexpected zip local header')
    name_len, extra_len = struct.unpack_from('<HH', header, 26)
    data_offset = entry.header_offset + 30 + name_len + extra_len
    dest = src.cache / Path(name).name
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_suffix(dest.suffix + '.partial')
    chunk = args.chunk_mib << 20
    start_from = 0
    if partial.is_file() and partial.stat().st_size <= fetch_size:
        start_from = partial.stat().st_size // chunk * chunk
    log(f'{args.component}: {name} size {size} bytes, data at {data_offset}, resume from {start_from} '
        f'({start_from * 100 // max(size, 1)}%), {args.threads} threads x {args.chunk_mib} MiB')
    if dest.is_file() and dest.stat().st_size == size:
        log('already complete:', dest)
    else:
        with open(partial, 'ab') as f:
            f.truncate(fetch_size)
        fd = os.open(partial, os.O_WRONLY)
        lock = threading.Lock()
        next_chunk = [start_from // chunk]
        done = [start_from]
        failed = []
        t0 = time.time()

        def worker():
            while not failed:
                with lock:
                    index = next_chunk[0]
                    next_chunk[0] += 1
                a = index * chunk
                if a >= fetch_size:
                    return
                b = min(a + chunk, fetch_size) - 1
                data = None
                for attempt in range(8):
                    try:
                        request = urllib.request.Request(src.spec, headers={'Range': f'bytes={data_offset + a}-{data_offset + b}'})
                        with urllib.request.urlopen(request, timeout=180) as response:
                            data = response.read()
                        if len(data) != b - a + 1:
                            raise OSError(f'short range {len(data)} != {b - a + 1}')
                        break
                    except Exception as exc:  # noqa: BLE001
                        if attempt == 7:
                            with lock:
                                failed.append((a, repr(exc)))
                            return
                        time.sleep(2 ** attempt)
                os.pwrite(fd, data, a)
                with lock:
                    done[0] += len(data)

        def progress():
            last = done[0]
            while threading.active_count() > 2 and not failed:
                time.sleep(10)
                now = done[0]
                rate = (now - last) / 10 / 1048576
                last = now
                left = (fetch_size - now) / max(rate * 1048576, 1)
                log(f'{now * 100 // fetch_size}%  {rate:.1f} MiB/s  eta {left / 60:.1f} min')
            return

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(args.threads)]
        for t in threads:
            t.start()
        monitor = threading.Thread(target=progress, daemon=True)
        monitor.start()
        for t in threads:
            t.join()
        os.fsync(fd)
        os.close(fd)
        if failed:
            raise SystemExit(f'{len(failed)} ranges failed, first at {failed[0][0]}: {failed[0][1]}')
        log(f'ranges complete in {time.time() - t0:.0f}s')
        if entry.compress_type == 8:
            # deflate: expand the fetched bytes exactly as zipfile would, then keep the plain member
            plain = dest.with_suffix(dest.suffix + '.plain')
            inflate = zlib.decompressobj(-15)
            written = 0
            with open(partial, 'rb') as source, open(plain, 'wb') as target:
                while True:
                    block = source.read(8 << 20)
                    if not block:
                        break
                    data = inflate.decompress(block)
                    target.write(data)
                    written += len(data)
                data = inflate.flush()
                target.write(data)
                written += len(data)
            if written != size or not inflate.eof:
                plain.unlink(missing_ok=True)
                raise SystemExit(f'{name}: inflate produced {written} bytes, the zip says {size}')
            plain.replace(partial)
            log(f'{name}: inflated {fetch_size} -> {written} bytes')
        log('verifying SHA-256')
    if partial.stat().st_size != size:
        raise SystemExit('size mismatch')
    digest = sha256_file(partial)
    pin = src.config.get('sha256', {}).get(dest.name)
    log('sha256', digest, 'pin', pin)
    if pin and digest != pin:
        raise SystemExit('SHA-256 differs from the board.toml pin')
    if not dest.is_file():
        partial.rename(dest)
    record = dest.with_suffix(dest.suffix + '.json')
    if not record.is_file():
        record.write_text(json.dumps({'component': args.component, 'member': name, 'size': size, 'sha256': digest,
                                      'source': 'remote' if src.remote else 'local'}, indent=2) + '\n')
    log('cached', dest)
    if dest.suffix == '.aea' and not args.no_decrypt:
        plain = decrypt_aea(dest)
        log('decrypted', plain, plain.stat().st_size)


if __name__ == '__main__':
    main()
