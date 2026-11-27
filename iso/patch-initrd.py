#!/usr/bin/env python3
"""Put the Escrow OS Plymouth theme into a live ISO's initrd, in place.

    python3 iso/patch-initrd.py <initrd in> <initrd out> <theme dir>   (Python >= 3.14)

An Ubuntu initrd is a few uncompressed cpio archives (CPU microcode, firmware)
followed by one compressed cpio archive (the real initramfs). The early
archives are copied byte for byte; the main one is decompressed, gets the
theme files, a default.plymouth link pointing at them and Theme=escrow in
/etc/plymouth/plymouthd.conf, and is compressed again with the same codec.
Casper's own boot scripts are not touched, which is safer than regenerating the
whole initrd with update-initramfs inside the image.
"""

import os
import sys

MAGIC = (b"070701", b"070702")
THEMES = "usr/share/plymouth/themes"


def parse(buf, off=0):
    """newc entries from buf[off:] up to and including TRAILER!!! -> (entries, end)."""
    out = []
    while buf[off:off + 6] in MAGIC:
        h = buf[off:off + 110]
        f = [int(h[6 + 8 * i:14 + 8 * i], 16) for i in range(13)]
        nsize, fsize = f[11], f[6]
        name = buf[off + 110:off + 110 + nsize - 1].decode("utf-8", "surrogateescape")
        p = (off + 110 + nsize + 3) & ~3
        out.append({"name": name, "fields": f, "data": buf[p:p + fsize], "magic": h[:6]})
        off = (p + fsize + 3) & ~3
        if name == "TRAILER!!!":
            break
    return out, off


def build(entries):
    parts = []
    for e in entries:
        name = e["name"].encode("utf-8", "surrogateescape") + b"\0"
        f = list(e["fields"])
        f[6], f[11] = len(e["data"]), len(name)
        hdr = e["magic"] + b"".join(b"%08X" % v for v in f)
        blob = hdr + name
        blob += b"\0" * (-len(blob) % 4)
        blob += e["data"] + b"\0" * (-len(e["data"]) % 4)
        parts.append(blob)
    return b"".join(parts)


def entry(name, mode, data, ino, mtime):
    return {"name": name, "magic": b"070701", "data": data,
            "fields": [ino, mode, 0, 0, 1, mtime, len(data), 0, 0, 0, 0, 0, 0]}


def main(src, dst, theme_dir):
    data = open(src, "rb").read()
    off = 0
    while off < len(data) and data[off:off + 6] in MAGIC:
        _, off = parse(data, off)
        while off < len(data) and data[off] == 0:
            off += 1
    early, packed = data[:off], data[off:]
    if packed[:4] == bytes.fromhex("28b52ffd"):
        from compression import zstd
        codec = "zstd"
        raw = zstd.decompress(packed)
    elif packed[:2] == b"\x1f\x8b":
        import gzip
        codec, raw = "gzip", gzip.decompress(packed)
    else:
        import lzma
        codec, raw = "xz", lzma.decompress(packed)
    entries, _ = parse(raw)
    if not entries or entries[-1]["name"] != "TRAILER!!!":
        sys.exit("patch-initrd: main archive not recognised")
    trailer = entries.pop()
    if not any(e["name"].endswith("plymouth/script.so") for e in entries):
        sys.exit("patch-initrd: this initrd has no Plymouth script plugin; cannot use the theme")

    ino = max(e["fields"][0] for e in entries) + 1
    mtime = max(e["fields"][5] for e in entries)
    names = {e["name"]: e for e in entries}
    keep = [e for e in entries if not e["name"].startswith(f"{THEMES}/escrow")
            and e["name"] not in (f"{THEMES}/default.plymouth", "etc/plymouth/plymouthd.conf")]
    add = []
    if f"{THEMES}/escrow" not in names:
        add.append(entry(f"{THEMES}/escrow", 0o040755, b"", ino, mtime))
        ino += 1
    for fn in sorted(os.listdir(theme_dir)):
        with open(os.path.join(theme_dir, fn), "rb") as f:
            add.append(entry(f"{THEMES}/escrow/{fn}", 0o100644, f.read(), ino, mtime))
        ino += 1
    add.append(entry(f"{THEMES}/default.plymouth", 0o120777,
                     b"/usr/share/plymouth/themes/escrow/escrow.plymouth", ino, mtime))
    ino += 1
    add.append(entry("etc/plymouth/plymouthd.conf", 0o100644,
                     b"# Escrow OS boot splash\n[Daemon]\nTheme=escrow\n", ino, mtime))
    new = build(keep + add + [trailer])
    if codec == "zstd":
        from compression import zstd
        packed = zstd.compress(new, level=12)
    elif codec == "gzip":
        import gzip
        packed = gzip.compress(new, 9)
    else:
        import lzma
        packed = lzma.compress(new, check=lzma.CHECK_CRC32)
    with open(dst, "wb") as f:
        f.write(early + packed)
    print(f"patch-initrd: {codec}, {len(add)} entries added/replaced; "
          f"{len(data) / 1e6:.1f} MB -> {(len(early) + len(packed)) / 1e6:.1f} MB")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    main(*sys.argv[1:])
