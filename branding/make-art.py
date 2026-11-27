"""Generate all Escrow OS artwork from one ASCII renderer (original work, no third-party marks).

    python branding/make-art.py              everything
    python branding/make-art.py logo grub    only some parts:
        palette logo icons grub plymouth wallpapers schemes

Needs Pillow and numpy (run it with Windows or any desktop Python; the outputs
are committed, so building the packages does not need either).

The look follows the supplied wallpaper, art/escrow-wallpaper.jpg: a pure black
screen drawn entirely in monospace glyphs from the density ramp " .:-=+*#%@",
grey by brightness, with a few amber glyphs as the only colour. `palette`
samples that wallpaper into palette.json, and every other image, the GRUB and
Plymouth themes, the terminal scheme and the apps' CSS read from it.

The logo keeps the overlay idea in ASCII: a dense lower sheet (your real files),
an outlined upper sheet (the agent's staged layer) and, where they overlap, amber
'+' glyphs: the changes waiting for your decision.
"""
import colorsys
import json
import os
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
ART = os.path.join(HERE, "art")
FONTS = os.path.join(HERE, "fonts")
WALLPAPER = os.path.join(ART, "escrow-wallpaper.jpg")
PALETTE = os.path.join(HERE, "palette.json")
RAMP = " .:-=+*#%@"


# ---------------------------------------------------------------- palette

def _hex(rgb):
    return "#%02x%02x%02x" % tuple(int(round(max(0, min(255, v)))) for v in rgb)


def _rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def sample_palette():
    a = np.asarray(Image.open(WALLPAPER).convert("RGB")).astype(float)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    warm = (r - b > 70) & (r > 150)
    amber = np.percentile(a[warm], 90, axis=0) / 255
    # JPEG blurs the colour of small glyphs: give the hue back some saturation
    hh, ll, ss = colorsys.rgb_to_hls(*amber)
    amber = np.array(colorsys.hls_to_rgb(hh, min(ll, 0.62), min(1.0, ss * 1.45))) * 255
    lum = a.mean(axis=2)
    grey = (np.abs(r - b) < 20) & (lum > 40)
    p = np.percentile(lum[grey], [5, 30, 55, 80, 97])
    pal = {
        "source": "sampled from branding/art/escrow-wallpaper.jpg by make-art.py",
        "black": "#000000",
        "grey": [_hex((v, v, v)) for v in p],      # darkest .. lightest glyph grey
        "fg": _hex((p[4],) * 3),                   # body text
        "dim": _hex((p[1],) * 3),                  # secondary text
        "faint": "#262626",                        # rules, empty bar cells
        "amber": _hex(amber),
        "amber_dim": _hex(amber * 0.62),
        "red": "#d0614f",                          # diff deletions, errors
        "green": "#8fb573",                        # diff additions, OK
    }
    with open(PALETTE, "w", newline="\n") as f:
        json.dump(pal, f, indent=2)
        f.write("\n")
    return pal


def palette():
    if not os.path.exists(PALETTE):
        return sample_palette()
    with open(PALETTE) as f:
        return json.load(f)


# ---------------------------------------------------------------- renderer

def mono(size, bold=False):
    return ImageFont.truetype(os.path.join(FONTS, "DejaVuSansMono-Bold.ttf" if bold
                                           else "DejaVuSansMono.ttf"), size)


class Glyphs:
    """Monospace glyph masks in fixed cells, pasted in a colour: fast enough
    for a 3360x2100 wallpaper (about 56k cells)."""

    def __init__(self, size, cell=None, bold=False):
        self.font = mono(size, bold)
        self.cw, self.ch = cell or (round(self.font.getlength("M")), round(size * 1.25))
        self.cache = {}

    def mask(self, ch):
        m = self.cache.get(ch)
        if m is None:
            m = Image.new("L", (self.cw, self.ch), 0)
            ImageDraw.Draw(m).text((self.cw / 2, self.ch / 2), ch, font=self.font, fill=255, anchor="mm")
            self.cache[ch] = m
        return m

    def put(self, im, col, row, ch, color, x0=0, y0=0):
        if ch != " ":
            im.paste(tuple(color), (x0 + col * self.cw, y0 + row * self.ch), self.mask(ch))


def lerp(c1, c2, t):
    return tuple(int(round(a + (b - a) * t)) for a, b in zip(c1, c2))


def render_field(field, g, pal, rng, amber_rate=0.02, amber_mask=None, floor=0.06, im=None,
                 x0=0, y0=0, lo=None, hi=None):
    """field: 2-D array in [0,1] (rows x cols). Each cell becomes a glyph from
    RAMP picked by its value, grey by its value; some glyphs are amber."""
    rows, cols = field.shape
    if im is None:
        im = Image.new("RGB", (cols * g.cw, rows * g.ch), _rgb(pal["black"]))
    lo = _rgb(lo or pal["grey"][0])
    hi = _rgb(hi or pal["fg"])
    amber = _rgb(pal["amber"])
    roll = rng.random(field.shape)
    # per-cell grain, so smooth noise still varies glyph to glyph like the wallpaper
    field = np.where(field >= floor, np.clip(field + rng.normal(0, 0.09, field.shape), floor, 1), field)
    for r in range(rows):
        for c in range(cols):
            v = float(field[r, c])
            if v < floor:
                continue
            ch = RAMP[min(len(RAMP) - 1, max(1, int(v * (len(RAMP) - 1) + 0.5)))]
            use_amber = roll[r, c] < (amber_mask[r, c] if amber_mask is not None else amber_rate)
            color = lerp((0, 0, 0), amber, 0.55 + 0.45 * v) if use_amber else lerp(lo, hi, v)
            g.put(im, c, r, ch, color, x0, y0)
    return im


def fbm(rows, cols, rng, octaves=5, base=3):
    """Smooth value noise in [0,1]: random grids, upsampled and summed."""
    out = np.zeros((rows, cols))
    amp = tot = 0.0
    amp = 1.0
    for o in range(octaves):
        gw = base * 2 ** o + 2
        gh = max(2, int(gw * rows / cols * 2) + 2)
        grid = (rng.random((gh, gw)) * 255).astype(np.uint8)
        up = Image.fromarray(grid).resize((cols, rows), Image.BICUBIC)
        out += amp * np.asarray(up, dtype=float) / 255
        tot += amp
        amp *= 0.5
    out /= tot
    return (out - out.min()) / (out.max() - out.min() + 1e-9)


def starfield(rows, cols, rng, density=0.006, clusters=4):
    f = np.zeros((rows, cols))
    stars = rng.random((rows, cols)) < density
    f[stars] = rng.uniform(0.15, 0.45, stars.sum())
    for _ in range(clusters):  # a few small dense "planets", like the wallpaper's sky
        r0, c0 = rng.integers(2, max(3, rows - 4)), rng.integers(2, max(3, cols - 8))
        h, w = rng.integers(2, 4), rng.integers(4, 8)
        for r in range(h + 1):
            for c in range(w + 1):
                d = ((r - h / 2) / (h / 2 + 0.5)) ** 2 + ((c - w / 2) / (w / 2 + 0.5)) ** 2
                if d < 1 and 0 <= r0 + r < rows and 0 <= c0 + c < cols:
                    f[r0 + r, c0 + c] = 1.0 - 0.45 * d
    return f


def terrain(rows, cols, rng, top_frac=0.55, density=1.0):
    """An ASCII landscape filling the lower part of a field, brighter in its ridges."""
    n = fbm(rows, cols, rng, octaves=6, base=4)
    ridge = fbm(1, cols, rng, octaves=5, base=3)[0]
    horizon = rows * (top_frac + 0.25 * (ridge - 0.5))
    r = np.arange(rows)[:, None]
    depth = np.clip((r - horizon[None, :]) / (rows * 0.30), 0, 1)
    f = (0.28 + 0.85 * n ** 1.1) * (0.55 + 0.45 * depth) * density
    ridge_k = np.clip((n - 0.62) / 0.3, 0, 1)                   # bright ridges, as in the wallpaper
    f = f + ridge_k * (0.95 - f) * 0.7
    f = np.where(r >= horizon[None, :], f, 0)
    holes = fbm(rows, cols, rng, octaves=4, base=5) < 0.33   # dark gaps, as in the wallpaper
    f[holes] *= 0.25
    return np.clip(f, 0, 1)


# ---------------------------------------------------------------- logo (text)

LETTERS = {
    "E": ["####", "#   ", "### ", "#   ", "####"],
    "S": [" ###", "#   ", " ## ", "   #", "### "],
    "C": [" ###", "#   ", "#   ", "#   ", " ###"],
    "R": ["### ", "#  #", "### ", "# # ", "#  #"],
    "O": [" ## ", "#  #", "#  #", "#  #", " ## "],
    "W": ["#   #", "#   #", "# # #", "# # #", " # # "],
    " ": ["  ", "  ", "  ", "  ", "  "],
}
AMBER, HI, MID, LO = "a", "h", "m", "l"


def emblem_cells():
    """24 x 12 cells of (char, tone): lower sheet, upper sheet, amber overlap."""
    W, H = 24, 12
    out = []
    for r in range(H):
        row = []
        for c in range(W):
            in_lo = 4 <= r <= 11 and 0 <= c <= 15
            in_up = 0 <= r <= 7 and 8 <= c <= 23
            up_edge = in_up and (r in (0, 7) or c in (8, 23))
            lo_edge = in_lo and (r in (4, 11) or c in (0, 15))
            if up_edge:
                ch = "." if (r == 0 and c in (8, 23)) else "'" if (r == 7 and c in (8, 23)) \
                    else "-" if r in (0, 7) else ":"
                row.append((ch, MID))
            elif in_lo and in_up:
                row.append(("+", AMBER))
            elif in_up and (r + c) % 4 == 0:   # the staged layer: a thin, see-through sheet
                row.append((".", LO))
            elif in_lo:
                k = (r * 7 + c * 5) % 9
                ch = "%" if lo_edge else "@" if k < 6 else "%" if k < 8 else "#"
                row.append((ch, HI))
            else:
                row.append((" ", None))
        out.append(row)
    return out


def word_cells(text, tone):
    """Block letters drawn with '@'."""
    rows = [[] for _ in range(5)]
    for i, ch in enumerate(text):
        glyph = LETTERS[ch]
        for r in range(5):
            rows[r] += list(glyph[r]) + ([" "] if i < len(text) - 1 else [])
    return [[("@", tone) if ch == "#" else (" ", None) for ch in row] for row in rows]


def banner_cells(tagline=True):
    em = emblem_cells()
    left, right = word_cells("ESCROW", HI), word_cells("OS", AMBER)
    word = [a + [(" ", None)] * 2 + b for a, b in zip(left, right)]
    gap = 4
    tag = "# AI agents run as reversible transactions"
    width = len(em[0]) + gap + max(len(word[0]), len(tag) if tagline else 0)
    grid = [[(" ", None)] * width for _ in range(len(em))]
    for r, row in enumerate(em):
        grid[r][:len(row)] = row
    top = 3
    for r, row in enumerate(word):
        for c, cell in enumerate(row):
            grid[top + r][len(em[0]) + gap + c] = cell
    if tagline:
        for c, ch in enumerate(tag):
            grid[top + 6][len(em[0]) + gap + c] = (ch, LO)
    return grid


def cells_text(grid):
    return "\n".join("".join(ch for ch, _ in row).rstrip() for row in grid) + "\n"


def cells_fastfetch(grid):
    """fastfetch logo: $1 grey, $2 amber, $3 dim colour switches."""
    key = {HI: "$1", MID: "$1", AMBER: "$2", LO: "$3"}
    lines = []
    for row in grid:
        cur, out = None, ""
        for ch, tone in row:
            k = key.get(tone, cur)
            if ch != " " and k != cur:
                out += k
                cur = k
            out += ch
        lines.append(out.rstrip())
    return "\n".join(lines) + "\n"


def render_cells(grid, g, pal, bg=None, pad=(0, 0)):
    tone = {HI: _rgb(pal["fg"]), MID: _rgb(pal["grey"][2]), LO: _rgb(pal["grey"][1]),
            AMBER: _rgb(pal["amber"])}
    rows, cols = len(grid), len(grid[0])
    im = Image.new("RGBA", (cols * g.cw + 2 * pad[0], rows * g.ch + 2 * pad[1]),
                   bg if bg is not None else (0, 0, 0, 0))
    for r, row in enumerate(grid):
        for c, (ch, t) in enumerate(row):
            if t:
                g.put(im, c, r, ch, tone[t] + (255,), pad[0], pad[1])
    return im


# ---------------------------------------------------------------- outputs

def write(im, *path, **kw):
    p = os.path.join(*path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    im.save(p, **kw)
    return p


def write_text(text, *path):
    p = os.path.join(*path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", newline="\n", encoding="utf-8") as f:
        f.write(text)
    return p


def make_logo(pal):
    write_text(cells_text(emblem_cells()), ART, "escrow-emblem.txt")
    write_text(cells_text(banner_cells()), ART, "escrow-banner.txt")
    write_text(cells_fastfetch(emblem_cells()), ART, "escrow-emblem.fastfetch.txt")
    g = Glyphs(20, cell=(12, 24), bold=True)
    write(render_cells(banner_cells(), g, pal, bg=(0, 0, 0, 255), pad=(24, 24)), ART, "escrow-banner.png")
    make_square_logo(pal, 256).save(os.path.join(ART, "escrow-os.png"))


def make_square_logo(pal, size, mosaic=False):
    """The emblem on a black square. Icons up to 64 px draw each cell as a
    block (glyphs are unreadable below ~10 px), larger ones as real glyphs."""
    em = emblem_cells()
    im = Image.new("RGBA", (size, size), (0, 0, 0, 255))
    cols, rows = len(em[0]), len(em)
    if size >= 128 and not mosaic:
        cw = size * 0.84 / cols
        g = Glyphs(max(8, int(cw * 1.6)), cell=(int(cw), int(cw * 2)), bold=True)
        art = render_cells(em, g, pal)
        im.alpha_composite(art, ((size - art.width) // 2, (size - art.height) // 2))
        return im
    if size < 256:
        return make_square_logo(pal, 256, mosaic=True).resize((size, size), Image.LANCZOS)
    weight = {c: (i + 1) / len(RAMP) for i, c in enumerate(RAMP[1:])}
    tone = {HI: _rgb(pal["fg"]), MID: _rgb(pal["grey"][3]), LO: _rgb(pal["grey"][1]),
            AMBER: _rgb(pal["amber"])}
    cw = size * 0.9 / cols
    chh = cw * 2
    x0, y0 = (size - cw * cols) / 2, (size - chh * rows) / 2
    d = ImageDraw.Draw(im)
    for r, row in enumerate(em):
        for c, (ch, t) in enumerate(row):
            if not t:
                continue
            k = 1.0 if t in (AMBER, MID) else 0.55 + 0.45 * weight.get(ch, 0.5)
            col = lerp((0, 0, 0), tone[t], k)
            inset = cw * 0.22 if t == MID else 0
            d.rectangle([x0 + c * cw + inset, y0 + r * chh + inset,
                         x0 + (c + 1) * cw - 1 - inset, y0 + (r + 1) * chh - 1 - inset], fill=col)
    return im


def make_icons(pal):
    for n in (16, 24, 32, 48, 64, 128, 256):
        write(make_square_logo(pal, n, mosaic=n <= 64), ART, "icons", f"{n}x{n}", "escrow-os.png")


def make_grub(pal):
    out = os.path.join(HERE, "grub", "escrow")
    rng = np.random.default_rng(26)
    W, H = 1920, 1080
    g = Glyphs(15, cell=(9, 14))
    cols, rows = W // g.cw, H // g.ch
    sky = starfield(rows, cols, rng, density=0.004, clusters=3)
    land = terrain(rows, cols, rng, top_frac=0.86, density=0.8)
    field = np.maximum(sky, land)
    im = render_field(field, g, pal, rng, amber_rate=0.012)
    im = im.resize((W, H)) if im.size != (W, H) else im
    big = Glyphs(19, cell=(12, 22), bold=True)
    ban = render_cells(banner_cells(), big, pal)
    canvas = Image.new("RGB", (W, H), (0, 0, 0))
    canvas.paste(im, (0, 0))
    # keep the banner and menu area clear of stars
    ImageDraw.Draw(canvas).rectangle([(W - ban.width) // 2 - 30, int(H * 0.13), (W + ban.width) // 2 + 30,
                                      int(H * 0.80)], fill=(0, 0, 0))
    canvas.paste(ban, ((W - ban.width) // 2, int(H * 0.16)), ban)
    write(canvas, out, "background.png", optimize=True)
    # selected menu item: an amber '>' left of the entry; the rest of the box is empty
    sel = Glyphs(18, cell=(14, 24), bold=True)
    w = Image.new("RGBA", (22, 24), (0, 0, 0, 0))
    sel.put(w, 0, 0, ">", _rgb(pal["amber"]) + (255,))
    write(w, out, "select_w.png")
    write(Image.new("RGBA", (1, 24), (0, 0, 0, 0)), out, "select_c.png")
    write(Image.new("RGBA", (1, 24), (0, 0, 0, 0)), out, "select_e.png")
    a, f, d, fg = pal["amber"], pal["faint"], pal["grey"][1], pal["fg"]
    theme = f"""# Escrow OS GRUB theme: black, monospace, amber accent (generated by branding/make-art.py)
title-text: ""
desktop-image: "background.png"
desktop-image-scale-method: "stretch"
desktop-color: "#000000"
terminal-font: "Unifont Regular 16"
terminal-left: "0"
terminal-top: "0"
terminal-width: "100%"
terminal-height: "100%"
terminal-border: "0"

+ boot_menu {{
    left = 33%
    top = 53%
    width = 40%
    height = 24%
    item_font = "Unifont Regular 16"
    selected_item_font = "Unifont Regular 16"
    item_color = "{d}"
    selected_item_color = "{a}"
    item_height = 24
    item_padding = 0
    item_spacing = 6
    icon_width = 0
    icon_height = 0
    item_icon_space = 0
    selected_item_pixmap_style = "select_*.png"
    scrollbar = false
}}

+ label {{
    left = 33%
    top = 80%
    width = 40%
    height = 20
    font = "Unifont Regular 16"
    color = "{d}"
    text = "# booting the highlighted entry in"
}}
+ label {{
    id = "__timeout__"
    left = 33%+352
    top = 80%
    width = 120
    height = 20
    font = "Unifont Regular 16"
    color = "{a}"
    text = "%ds"
}}
+ label {{
    left = 0
    top = 16
    width = 100%
    height = 20
    align = "center"
    font = "Unifont Regular 16"
    color = "{pal['grey'][0]}"
    text = "enter: boot    e: edit    c: command line    (based on Ubuntu; not affiliated with Canonical)"
}}
"""
    write_text(theme, out, "theme.txt")


PLY_CELLS = {"open": "[", "close": "]", "fill": "#", "empty": ".", "cursor": "_", "bullet": "*"}


def make_plymouth(pal):
    out = os.path.join(HERE, "plymouth", "escrow")
    g = Glyphs(17, cell=(11, 22), bold=True)
    grid = banner_cells()
    rng = np.random.default_rng(7)
    thresh = rng.random((len(grid), len(grid[0])))
    noise_pick = rng.integers(1, 6, (len(grid), len(grid[0])))
    for k in range(8):  # the logo "resolves" out of glyph noise
        p = (k + 1) / 8
        frame = []
        for r, row in enumerate(grid):
            new = []
            for c, (ch, t) in enumerate(row):
                if t is None:
                    new.append((" ", None))
                elif thresh[r, c] < p:
                    new.append((ch, t))
                elif thresh[r, c] < p + 0.4:
                    new.append((RAMP[noise_pick[r, c]], LO))
                else:
                    new.append((" ", None))
            frame.append(new)
        write(render_cells(frame, g, pal), out, f"logo-{k}.png")
    cell = Glyphs(17, cell=(11, 22), bold=True)
    tones = {"open": pal["grey"][2], "close": pal["grey"][2], "fill": pal["amber"],
             "empty": pal["grey"][0], "cursor": pal["amber"], "bullet": pal["amber"]}
    for name, ch in PLY_CELLS.items():
        im = Image.new("RGBA", (cell.cw, cell.ch), (0, 0, 0, 0))
        cell.put(im, 0, 0, ch, _rgb(tones[name]) + (255,))
        write(im, out, f"{name}.png")
    prompt = "passphrase:"
    im = Image.new("RGBA", (cell.cw * len(prompt), cell.ch), (0, 0, 0, 0))
    for i, ch in enumerate(prompt):
        cell.put(im, i, 0, ch, _rgb(pal["grey"][3]) + (255,))
    write(im, out, "prompt.png")


def make_wallpapers(pal):
    W, H = 3360, 2100
    g = Glyphs(15, cell=(9, 14))
    cols, rows = W // g.cw, H // g.ch
    outs = []

    # Layers: the overlay motif at desktop scale
    rng = np.random.default_rng(11)
    f = starfield(rows, cols, rng, density=0.003, clusters=2)
    n = fbm(rows, cols, rng, octaves=5, base=6)
    amber = np.zeros_like(f)
    lo = (slice(int(rows * .42), int(rows * .86)), slice(int(cols * .46), int(cols * .80)))
    up = (slice(int(rows * .18), int(rows * .62)), slice(int(cols * .58), int(cols * .92)))
    f[lo] = np.maximum(f[lo], 0.5 + 0.5 * n[lo] ** 0.8)
    up_edge = np.zeros_like(f, dtype=bool)
    up_edge[up] = True
    inner = (slice(up[0].start + 1, up[0].stop - 1), slice(up[1].start + 2, up[1].stop - 2))
    up_edge[inner] = False
    sparse = rng.random(f.shape) < 0.22
    f[up] = np.maximum(f[up], np.where(sparse[up], 0.18 + 0.25 * n[up], 0))
    f[up_edge] = 0.55
    both = np.zeros_like(f, dtype=bool)
    both[lo] = True
    ov = np.zeros_like(both)
    ov[up] = True
    both &= ov
    both &= ~up_edge
    f[both] = 0.62 + 0.38 * n[both]
    amber[both] = 0.65
    im = render_field(f, g, pal, rng, amber_rate=0.004, amber_mask=np.maximum(amber, 0.004))
    outs.append(write(im, ART, "wallpapers", "escrow-layers.jpg", quality=92, subsampling=0))

    # Starfield: only the sky
    rng = np.random.default_rng(12)
    f = starfield(rows, cols, rng, density=0.009, clusters=7)
    f = np.maximum(f, terrain(rows, cols, rng, top_frac=0.92, density=0.6))
    im = render_field(f, g, pal, rng, amber_rate=0.01)
    outs.append(write(im, ART, "wallpapers", "escrow-starfield.jpg", quality=92, subsampling=0))

    # Signal: columns of glyphs falling and fading, a few amber "committed" heads
    rng = np.random.default_rng(13)
    f = np.zeros((rows, cols))
    amber = np.full((rows, cols), 0.003)
    for c in range(cols):
        for _ in range(rng.integers(0, 4)):
            if rng.random() < 0.35:
                continue
            head = rng.integers(0, rows)
            length = rng.integers(8, 55)
            for k in range(length):
                r = head - k
                if 0 <= r < rows:
                    f[r, c] = max(f[r, c], (1 - k / length) ** 1.2 * rng.uniform(0.8, 1.0))
            if 0 <= head < rows and rng.random() < 0.2:
                amber[head, c] = 1.0
                f[head, c] = 1.0
    im = render_field(f, g, pal, rng, amber_mask=amber, floor=0.08)
    outs.append(write(im, ART, "wallpapers", "escrow-signal.jpg", quality=92, subsampling=0))
    return outs


def make_schemes(pal):
    """Terminal colour scheme (xfce4-terminal) and GTK colour names for the apps."""
    a, fg, d = pal["amber"], pal["fg"], pal["dim"]
    g = pal["grey"]
    ansi = ["#000000", pal["red"], pal["green"], a, g[2], "#a58a6a", g[3], fg,
            g[1], "#e07a66", "#a8cf8a", "#e8b878", g[3], "#c4a888", g[4], "#f2f2f2"]
    write_text(f"""[Scheme]
Name=Escrow OS
ColorForeground={fg}
ColorBackground=#000000
ColorCursor={a}
ColorCursorUseDefault=FALSE
ColorBold={a}
ColorBoldUseDefault=FALSE
ColorSelection={a}
ColorSelectionBackground={pal['amber_dim']}
ColorSelectionUseDefault=FALSE
ColorPalette={';'.join(ansi)}
""", HERE, "files", "usr", "share", "xfce4", "terminal", "colorschemes", "escrow.theme")
    write_text("/* Escrow OS colours, generated by branding/make-art.py from palette.json */\n" +
               "".join(f"@define-color escrow_{k} {v};\n" for k, v in
                       (("black", "#000000"), ("fg", fg), ("dim", d), ("faint", pal["faint"]),
                        ("amber", a), ("amber_dim", pal["amber_dim"]), ("red", pal["red"]),
                        ("green", pal["green"]), ("grey0", g[0]), ("grey2", g[2]), ("grey3", g[3]))),
               REPO, "desktop", "palette.css")


PARTS = ["palette", "logo", "icons", "grub", "plymouth", "wallpapers", "schemes"]

if __name__ == "__main__":
    want = [a for a in sys.argv[1:] if a in PARTS] or PARTS
    pal = sample_palette() if "palette" in want else palette()
    print("palette:", {k: v for k, v in pal.items() if k != "source"})
    for part in want[want.index("palette") + 1:] if "palette" in want else want:
        globals()[f"make_{part}"](pal)
        print("made", part)
