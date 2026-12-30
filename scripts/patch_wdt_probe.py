#!/usr/bin/env python3
"""Colour probe of the Gunyah watchdog at XNU entry.

Stub at the entry point (before the original code runs):
  SMC(0x86000005, 2)          # Gunyah watchdog CONTROL disable
  SMC(0x86000006, 0)          # Gunyah watchdog STATUS -> x0 (0 = still armed)
  paint 1/16 band 1: green (0xFF00FF00) when STATUS != 0 after the disable
                     red   (0xFFFF0000) when STATUS == 0 (still armed)
Then branches to the original entry address (x0 boot-args pointer preserved).

Runs on ubuntu-latest (needs clang + lld + llvm-nm): patches kernel.macho inside
boot.img in place (FAT cluster chain) and re-seals the source crypto boot text.
"""
import hashlib
import importlib.util
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


STUB = """.text
.global _start
_start:
  mov x9, x0
  movz w0, #0x0005
  movk w0, #0x8600, lsl #16
  mov x1, #2
  mov x2, xzr
  mov x3, xzr
  smc #0
  mov x10, x0
  movz w0, #0x0006
  movk w0, #0x8600, lsl #16
  mov x1, xzr
  mov x2, xzr
  mov x3, xzr
  smc #0
  mov x11, x0
  mov x0, x9
  movz w12, #0xFF00
  movk w12, #0xFF00, lsl #16
  movz w13, #0x0000
  movk w13, #0xFFFF, lsl #16
  cmp x11, #0
  csel w6, w12, w13, ne
  ldr x1, [x0, #0x28]
  ldr x2, [x0, #0x38]
  ldr x3, [x0, #0x48]
  mul x2, x2, x3
  lsr x2, x2, #4
  bic x2, x2, #7
  mov x4, #1
  mul x5, x2, x4
  add x1, x1, x5
1:
  stp w6, w6, [x1], #8
  subs x2, x2, #8
  b.hi 1b
  dsb sy
  b target
"""


def main():
    boot = Path(sys.argv[1])
    out = Path(sys.argv[2])
    panic = load('patch_boot_panic', ROOT / 'scripts/patch_boot_panic.py')
    probe = load('probe', ROOT / 'scripts/patch-xnu-entry-probe.py')

    buf = bytearray(boot.read_bytes())
    ks, rs = struct.unpack_from('<2I', buf, 8)
    page = struct.unpack_from('<I', buf, 36)[0] or 4096
    base = panic.align(page + ks, page)
    if buf[base + 510:base + 512] != b'\x55\xaa':
        raise SystemExit('payload FAT not found at computed ramdisk offset')
    fat = panic.Fat(buf, base)
    km = fat.find('kernel.macho')
    tm = fat.find('unixnu.toml')
    if not km or not tm:
        raise SystemExit('kernel.macho / unixnu.toml not found in payload')
    km_clus, km_sz = km
    tm_clus, tm_sz = tm
    km_clusters = fat.chain(km_clus)
    tm_clusters = fat.chain(tm_clus)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        kpath = tmp / 'kernel.macho'
        kpath.write_bytes(fat.read_file(km_clus, km_sz))
        toml = fat.read_file(tm_clus, tm_sz).decode()
        m = re.search(r'args = "([^"]*)"', toml)
        if not m:
            raise SystemExit('args line not found')
        args = m.group(1)
        data = bytearray(kpath.read_bytes())
        probe.load_segments(data)
        probe.rebase(kpath, data)
        entry_va = probe.ENTRY_VA
        target = probe.START_FIRST_CPU
        expected = probe.branch(entry_va, target)
        word = struct.unpack_from('<I', data, probe.file_offset(entry_va))[0]
        if word != expected:
            raise SystemExit(f'entry {entry_va:#x} holds {word:#x}, expected {expected:#x}')
        # zero cave in the entry segment
        seg = next(s for s in probe.SEGMENTS if s[0] <= target < s[0] + s[1])
        seg_va, seg_size, seg_off, seg_filesize = seg
        blob = bytes(data[seg_off:seg_off + seg_filesize])
        need = 0x200
        base_va = None
        i = 0
        while True:
            j = blob.find(b'\x00' * need, i)
            if j < 0:
                break
            s = j
            while s > 0 and blob[s - 1] == 0:
                s -= 1
            start_va = seg_va + s
            if start_va % 8 == 0:
                base_va = start_va
                break
            i = j + need
        if base_va is None:
            raise SystemExit('no zero cave')
        code = probe.assemble(STUB, base_va, {'target': target}, tmp)
        print(f'stub {len(code)} bytes at {base_va:#x}, entry {entry_va:#x} -> {base_va:#x}, target {target:#x}')
        data[probe.file_offset(base_va):probe.file_offset(base_va) + len(code)] = code
        struct.pack_into('<I', data, probe.file_offset(entry_va), probe.branch(entry_va, base_va))
        kpath.write_bytes(data)
        env = dict(os.environ)
        env['UNIXNU_UEFI'] = str(ROOT / 'uefi')
        env['UNIXNU_XNU_ARCH'] = 'arm64e'
        subprocess.run([sys.executable, str(ROOT / 'scripts/seal-source-crypto-kernel.py'), str(kpath),
                        '--kernel-args', args.strip()], check=True, env=env, cwd=str(ROOT))
        patched = kpath.read_bytes()
        if len(patched) != km_sz:
            raise SystemExit('kernel size changed')
    fat.write_file(km_clusters, patched)
    out.write_bytes(buf)
    print('args:', args.strip()[-60:])
    print('sha256', hashlib.sha256(buf).hexdigest(), 'size', len(buf))


if __name__ == '__main__':
    main()
