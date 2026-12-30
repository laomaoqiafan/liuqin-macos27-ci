#!/usr/bin/env python3
"""Add UniXNU's entry probe + panic screen (--no-reset) to kernel.macho inside a boot.img.

Runs on Linux (GitHub ubuntu runner): extracts EFI/UniXNU/Payloads/kernel.macho from the
payload FAT inside boot.img, runs scripts/patch-xnu-entry-probe.py --panic-screen --no-reset
and scripts/seal-source-crypto-kernel.py, patches unixnu.toml args to add vc-text=1 -v,
then writes the kernel and TOML back into the same FAT clusters (all in place).
"""
import hashlib
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


def align(x, a):
    return (x + a - 1) // a * a


class Fat:
    def __init__(self, buf, base):
        self.buf = buf
        self.base = base
        self.bps = struct.unpack_from('<H', buf, base + 11)[0]
        self.spc = buf[base + 13]
        self.rsv = struct.unpack_from('<H', buf, base + 14)[0]
        self.nfat = buf[base + 16]
        self.fatsz = struct.unpack_from('<I', buf, base + 36)[0]
        self.root = struct.unpack_from('<I', buf, base + 44)[0]
        self.data_off = base + (self.rsv + self.nfat * self.fatsz) * self.bps
        self.cbytes = self.bps * self.spc
        self.fat_off = base + self.rsv * self.bps

    def chain(self, c):
        out = []
        seen = set()
        while 2 <= c < 0x0FFFFFF8:
            if c in seen:
                raise SystemExit('FAT cluster loop')
            seen.add(c)
            out.append(c)
            c = struct.unpack_from('<I', self.buf, self.fat_off + c * 4)[0] & 0x0FFFFFFF
        return out

    def clus_off(self, c):
        return self.data_off + (c - 2) * self.cbytes

    def read_file(self, c, size):
        data = b''.join(bytes(self.buf[self.clus_off(x):self.clus_off(x) + self.cbytes]) for x in self.chain(c))
        return data[:size]

    def write_file(self, clusters, data):
        off = 0
        for c in clusters:
            o = self.clus_off(c)
            n = min(self.cbytes, len(data) - off)
            self.buf[o:o + n] = data[off:off + n]
            off += n
        assert off == len(data)

    def listdir(self, c):
        buf = self.read_file(c, len(self.chain(c)) * self.cbytes)
        res = []
        lfn = []
        i = 0
        while i + 32 <= len(buf):
            e = buf[i:i + 32]
            i += 32
            if e[0] == 0:
                break
            if e[11] == 0x0F:
                lfn.append((e[1:11] + e[14:26] + e[28:32]).decode('utf-16le', 'ignore'))
                continue
            if e[0] == 0xE5:
                lfn = []
                continue
            name = e[0:8].decode('latin1').rstrip()
            ext = e[8:11].decode('latin1').rstrip()
            if lfn:
                nm = ''.join(reversed(lfn)).split('\x00')[0]
            else:
                nm = name + ('.' + ext if ext else '')
            lfn = []
            hi = struct.unpack_from('<H', e, 20)[0]
            lo = struct.unpack_from('<H', e, 26)[0]
            res.append((nm, e[11], (hi << 16) | lo, struct.unpack_from('<I', e, 28)[0]))
        return res

    def find(self, name, c=None):
        if c is None:
            c = self.root
        for nm, attr, clus, sz in self.listdir(c):
            if nm in ('.', '..') or nm.startswith('.'):
                continue
            if attr & 0x10:
                r = self.find(name, clus)
                if r:
                    return r
            elif nm == name:
                return (clus, sz)
        return None


def main():
    boot = Path(sys.argv[1])
    out = Path(sys.argv[2])
    root = Path(__file__).resolve().parents[1]
    buf = bytearray(boot.read_bytes())
    ks, rs = struct.unpack_from('<2I', buf, 8)
    page = struct.unpack_from('<I', buf, 36)[0] or 4096
    base = align(page + ks, page)
    assert buf[base + 510:base + 512] == b'\x55\xaa', 'payload FAT not found at computed ramdisk offset'
    fat = Fat(buf, base)
    km = fat.find('kernel.macho')
    tm = fat.find('unixnu.toml')
    if not km or not tm:
        raise SystemExit('kernel.macho / unixnu.toml not found in payload')
    km_clus, km_sz = km
    tm_clus, tm_sz = tm
    km_clusters = fat.chain(km_clus)
    tm_clusters = fat.chain(tm_clus)
    with tempfile.TemporaryDirectory() as tmp:
        kpath = Path(tmp) / 'kernel.macho'
        kpath.write_bytes(fat.read_file(km_clus, km_sz))

        toml = fat.read_file(tm_clus, tm_sz).decode()
        m = re.search(r'args = "([^"]*)"', toml)
        if not m:
            raise SystemExit('args line not found in unixnu.toml')
        old_args = m.group(1)
        if 'vc-text=1' in old_args:
            new_args = old_args
        else:
            trimmed = old_args.replace(' build-tag=liuqin-macos27', '')
            new_args = (trimmed + ' vc-text=1 -v')
            if len(new_args) > len(old_args):
                raise SystemExit('kernel args would overflow the DarwinBoot 1000-byte limit')
            new_args += ' ' * (len(old_args) - len(new_args))
        if len(new_args) != len(old_args):
            raise SystemExit('args length changed')
        new_toml = toml.replace('args = "%s"' % old_args, 'args = "%s"' % new_args, 1).encode()
        if len(new_toml) != tm_sz:
            raise SystemExit('toml size changed')

        env = dict(os.environ)
        env['UNIXNU_UEFI'] = str(root / 'uefi')
        env['UNIXNU_XNU_ARCH'] = 'arm64e'
        env['WDT_DISABLE'] = os.environ.get('WDT_DISABLE', '1')
        subprocess.run([sys.executable, str(root / 'scripts/patch-xnu-entry-probe.py'), str(kpath),
                        '--panic-screen', '--no-reset'], check=True, env=env, cwd=str(root))
        subprocess.run([sys.executable, str(root / 'scripts/seal-source-crypto-kernel.py'), str(kpath),
                        '--kernel-args', new_args.strip()], check=True, env=env, cwd=str(root))
        patched = kpath.read_bytes()
        if len(patched) != km_sz:
            raise SystemExit('kernel size changed')
    fat.write_file(km_clusters, patched)
    fat.write_file(tm_clusters, new_toml)
    out.write_bytes(buf)
    print('args tail:', new_args[-80:])
    print('sha256', hashlib.sha256(buf).hexdigest(), 'size', len(buf))


if __name__ == '__main__':
    main()
