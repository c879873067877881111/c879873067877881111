#!/usr/bin/env python3
"""Builds README.md from profile.json plus the pull requests OWNER has opened
in repositories they do not own.

Every section is drawn as a panel, sliced into SVG tiles so that each project
row and PR pill can carry its own link (GitHub strips links inside SVG
images). Each tile comes in four variants (desktop/mobile x light/dark) that
GitHub picks between through <picture>; a mobile variant covers the same
share of the row but is drawn on a narrower canvas, so its text is larger.
Tiles are written to dist/ under content-hashed names, so GitHub's image cache
never serves a stale one. README.md is overwritten on every run; edit
profile.json instead.
"""
import base64
import functools
import hashlib
import html
import json
import math
import pathlib
import subprocess
import sys
import textwrap
import urllib.parse
import urllib.request

# Repositories to keep out of the list, as owner/name.
EXCLUDED_REPOS = {
    "five-million-SE-union/five-million-rbac-server",
}

# Shown instead of the org login; orgs missing here fall back to the login.
DISPLAY_NAMES = {
    "open-policy-agent": "Open Policy Agent",
    "ory": "Ory",
    "gin-gonic": "Gin",
    "gin-contrib": "Gin Contrib",
    "docker": "Docker",
    "kubernetes": "Kubernetes",
    "elastic": "Elastic",
}

OUT_DIR = pathlib.Path("dist")

# Tile boundaries are given in desktop units. Every Open Source row is INFO +
# SLOTS pills + MORE wide, which must add up to WIDTH so it fills exactly 100%.
WIDTH = 1000
INFO_W, PILL_W, MORE_W, SLOTS = 340, 130, 140, 4

MOBILE = "(max-width: 680px)"

# GitHub's own box colors, so each panel sits on the page like a native box.
THEMES = {
    "light": dict(bg="#F6F8FA", border="#D1D9E0", rule="#E1E6EB", text="#1F2328", muted="#59636E",
                  pill="#FFFFFF", merged="#8250DF", open="#1A7F37"),
    "dark": dict(bg="#151B23", border="#3D444D", rule="#262C36", text="#F0F6FC", muted="#9198A1",
                 pill="#212830", merged="#AB7DF8", open="#3FB950"),
}

STYLE = """.bg{{fill:{bg};stroke:{border}}}.r{{stroke:{rule}}}.t{{fill:{text}}}.m{{fill:{muted}}}\
.p{{fill:{pill};stroke:{border}}}.merged{{stroke:{merged}}}.open{{stroke:{open}}}"""

DEFS = """<clipPath id="panel"><rect width="{w}" height="{h}" rx="12"/></clipPath>\
<clipPath id="logo" clipPathUnits="objectBoundingBox"><rect width="1" height="1" rx="0.25"/></clipPath>"""

SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"

# Per-status pill icon and the search qualifier behind "+N more"; the icon
# color comes from the theme's .merged / .open rule.
STYLES = {
    "merged": ('<circle cx="4" cy="3" r="2"/><circle cx="4" cy="13" r="2"/><circle cx="12" cy="8" r="2"/><path d="M4 5V11M4 5C4 7.6 6.6 8 10 8"/>', "is:merged"),
    "open": ('<circle cx="4" cy="3" r="2"/><circle cx="4" cy="13" r="2"/><circle cx="12" cy="13" r="2"/><path d="M4 5V11M12 11V6.5C12 5.1 11.2 4.5 9.8 4.5H7M8.6 2.9L7 4.5L8.6 6.1"/>', "is:open"),
}


def search(owner, *flags):
    out = subprocess.run(
        ["gh", "search", "prs", "--author", owner, "--limit", "100", *flags,
         "--json", "repository,number,title,url,createdAt,closedAt"],
        check=True, capture_output=True, text=True,
    ).stdout
    return [
        pr for pr in json.loads(out)
        if not pr["repository"]["nameWithOwner"].startswith(owner + "/")
        and pr["repository"]["nameWithOwner"] not in EXCLUDED_REPOS
    ]


@functools.cache
def avatar(login):
    # avatars.githubusercontent.com/<login> serves the default identicon for
    # some orgs, so the real URL comes from the API.
    url = subprocess.run(
        ["gh", "api", f"users/{login}", "--jq", ".avatar_url"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    with urllib.request.urlopen(f"{url}&s=144" if "?" in url else f"{url}?s=144") as resp:
        mime = resp.headers.get_content_type()
        return f"data:{mime};base64,{base64.b64encode(resp.read()).decode()}"


def esc(text):
    return html.escape(text, quote=True)


def text(x, y, cls, size, content, weight=None, family=SANS, anchor=None):
    attrs = f' font-weight="{weight}"' if weight else ""
    attrs += f' text-anchor="{anchor}"' if anchor else ""
    return f'<text x="{x:g}" y="{y:g}" class="{cls}" font-size="{size}" font-family="{family}"{attrs}>{esc(content)}</text>'


def text_width(content, size):
    """Rough width of sans text: capitals run wide, spaces narrow."""
    return size * sum(0.68 if c.isupper() else 0.3 if c == " " else 0.53 for c in content)


def clip(content, width, size):
    """Truncates monospace text to fit width, marking the cut with an ellipsis."""
    fits = int(width / (0.6 * size))
    return content if len(content) <= fits else content[:fits - 1] + "…"


class Layout:
    """The desktop or the mobile canvas."""

    def __init__(self, mobile):
        self.mobile = mobile
        self.W = 600 if mobile else WIDTH
        self.k = self.W / WIDTH
        self.pad = 20 if mobile else 32

    def pick(self, desktop, mobile):
        return mobile if self.mobile else desktop

    def rule(self, y):
        return f'<line x1="{self.pad}" y1="{y:g}" x2="{self.W - self.pad}" y2="{y:g}" class="r"/>'


class Panel:
    """Collects tiles; each one is the whole panel seen through a window.

    Tile x and w are desktop units; y, h and the body are in the layout's own
    units. A photo tile is a plain image placed between SVG tiles.
    """

    def __init__(self, L, prefix, height):
        self.L, self.prefix, self.height = L, prefix, height
        self.tiles = []

    def tile(self, slug, x, w, y, h, body="", label="", href=None):
        self.tiles.append(dict(slug=slug, x=x, w=w, y=y, h=h, body=body, label=label, href=href))

    def photo(self, slug, x, w, src):
        self.tiles.append(dict(slug=slug, x=x, w=w, src=src, label="", href=None))

    def svg(self, t, colors):
        L = self.L
        x, w = t["x"] * L.k, t["w"] * L.k
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{w:g}" height="{t["h"]:g}" '
            f'viewBox="0 0 {w:g} {t["h"]:g}" role="img" aria-label="{esc(t["label"])}">'
            f"<defs><style>{STYLE.format(**colors)}</style>{DEFS.format(w=L.W, h=f'{self.height:g}')}</defs>"
            f'<g transform="translate({-x:g} {-t["y"]:g})"><g clip-path="url(#panel)">'
            f'<rect x="0.5" y="0.5" width="{L.W - 1}" height="{self.height - 1:g}" rx="12" class="bg"/>'
            f'{t["body"]}</g></g></svg>\n'
        )


def emit(desktop, mobile, files):
    """Pairs the desktop and mobile tiles into <picture> elements."""
    out = []
    for d, m in zip(desktop.tiles, mobile.tiles, strict=True):
        assert (d["slug"], d["x"], d["w"]) == (m["slug"], m["x"], m["w"]), d["slug"]
        # Truncated, so a row's widths never add up to more than 100%.
        width = f'{math.floor(d["w"] * 1e5 / WIDTH) / 1e3:g}%'
        if "src" in d:
            img = f'<img src="{esc(d["src"])}" width="{width}" alt="" align="top">'
        else:
            srcs = {}
            for mode, panel, t in (("desktop", desktop, d), ("mobile", mobile, m)):
                for theme, colors in THEMES.items():
                    svg = panel.svg(t, colors)
                    name = f'{desktop.prefix}-{d["slug"]}-{mode}-{theme}-{hashlib.sha256(svg.encode()).hexdigest()[:10]}.svg'
                    files[name] = svg
                    srcs[mode, theme] = f"{OUT_DIR}/{name}"
            img = (
                f'<picture><source media="{MOBILE} and (prefers-color-scheme: dark)" srcset="{srcs["mobile", "dark"]}">'
                f'<source media="{MOBILE}" srcset="{srcs["mobile", "light"]}">'
                f'<source media="(prefers-color-scheme: dark)" srcset="{srcs["desktop", "dark"]}">'
                f'<img src="{srcs["desktop", "light"]}" width="{width}" alt="{esc(d["label"])}" align="top"></picture>'
            )
        out.append(f'<a href="{esc(d["href"])}">{img}</a>' if d["href"] else img)
    return "".join(out)


def header(panel, title, note=""):
    L = panel.L
    h = L.pick(76, 80)
    panel.tile(
        "head", 0, WIDTH, 0, h,
        text(L.pad, L.pick(47, 50), "t", L.pick(22, 26), title, 700)
        + (text(L.W - L.pad, L.pick(47, 50), "m", L.pick(15, 17), note, anchor="end") if note else ""),
        f"{title}: {note}" if note else title,
    )
    return h


def footer(panel, h):
    panel.tile("foot", 0, WIDTH, panel.height - h, h)


def hero(L, owner, profile):
    photos = profile.get("photos", [])
    top_h, size = L.pick(120, 112), L.pick(72, 64)
    # Photos share one height and fill the row between 32-unit side pads and
    # 16-unit gaps; the pads are SVG tiles, so their aspect ratio sets the row.
    pad, gap = 32, 16
    ratios = [p["width"] / p["height"] for p in photos]
    row_h = (WIDTH - 2 * pad - gap * (len(photos) - 1)) / sum(ratios) if photos else 0
    foot_h = L.pad if photos else 0

    panel = Panel(L, "hero", top_h + row_h * L.k + foot_h)
    tagline = profile["tagline"]
    panel.tile(
        "main", 0, WIDTH, 0, top_h,
        f'<image href="{avatar(owner)}" x="{L.pad}" y="{(top_h - size) / 2:g}" width="{size}" height="{size}" clip-path="url(#logo)"/>'
        + text(L.pad + size + 24, top_h / 2 - 2, "t", L.pick(28, 30), owner, 700)
        + text(L.pad + size + 24, top_h / 2 + 28, "m", L.pick(17, 20), tagline),
        f"{owner}: {tagline}", f"https://github.com/{owner}",
    )
    if photos:
        x = 0
        panel.tile("pad", x, pad, top_h, row_h * L.k)
        x += pad
        for i, (photo, ratio) in enumerate(zip(photos, ratios)):
            if i:
                panel.tile(f"gap{i}", x, gap, top_h, row_h * L.k)
                x += gap
            panel.photo(f"photo{i}", x, ratio * row_h, photo["src"])
            x += ratio * row_h
        # The last pad takes whatever is left, so rounding never wraps the row.
        panel.tile("pad-end", x, WIDTH - x, top_h, row_h * L.k)
        footer(panel, foot_h)
    return panel


def projects(L, items):
    # Descriptions are wrapped by character count; SVG text has no layout.
    wrapped = [textwrap.wrap(item["description"], L.pick(140, 58)) for item in items]
    first, line_h = L.pick(56, 64), L.pick(20, 24)
    heights = [first + line_h * len(lines) for lines in wrapped]
    foot_h = L.pick(20, 14)
    panel = Panel(L, "projects", L.pick(76, 80) + sum(heights) + foot_h)
    y = header(panel, "Featured Projects")
    for item, lines, h in zip(items, wrapped, heights):
        panel.tile(
            item["repo"].split("/")[1], 0, WIDTH, y, h,
            L.rule(y)
            + text(L.pad, y + L.pick(32, 36), "t", L.pick(17, 20), item["name"], 600)
            + "".join(text(L.pad, y + first + line_h * i, "m", L.pick(14, 17), line) for i, line in enumerate(lines)),
            f"{item['name']}: {item['description']}", f"https://github.com/{item['repo']}",
        )
        y += h
    footer(panel, foot_h)
    return panel


def stack(L, categories):
    # Pills flow left to right and wrap at the panel edge. On desktop they sit
    # beside the label; on mobile, below it.
    label_w, top = L.pick(168, 0), L.pick(14, 44)
    pill_h, gap, size = L.pick(30, 36), 8, L.pick(13.5, 16)
    rows = []
    for label, items in categories.items():
        x, line, pills = L.pad + label_w, 0, []
        for item in items:
            w = 26 + text_width(item, size)
            if x + w > L.W - L.pad:
                x, line = L.pad + label_w, line + 1
            pills.append((x, line, w, item))
            x += w + gap
        rows.append((label, pills, top + (line + 1) * (pill_h + gap) + L.pick(6, 10)))

    foot_h = L.pick(20, 14)
    panel = Panel(L, "stack", L.pick(76, 80) + sum(h for *_, h in rows) + foot_h)
    y = header(panel, "Tech Stack")
    for label, pills, h in rows:
        body = L.rule(y) + text(L.pad, y + L.pick(34, 30), "m", L.pick(14, 17), label, 600)
        for x, line, w, item in pills:
            py = y + top + line * (pill_h + gap)
            body += (
                f'<rect x="{x:g}" y="{py:g}" width="{w:g}" height="{pill_h}" rx="{pill_h / 2:g}" class="p"/>'
                + text(x + 13, py + pill_h / 2 + size * 0.36, "t", size, item)
            )
        panel.tile(label.lower(), 0, WIDTH, y, h, body, f"{label}: {', '.join(p[3] for p in pills)}")
        y += h
    footer(panel, foot_h)
    return panel


def group(prs, key):
    """Groups PRs by org, newest first; orgs with the most PRs come first."""
    by_org = {}
    for pr in sorted(prs, key=lambda pr: pr[key], reverse=True):
        by_org.setdefault(pr["repository"]["nameWithOwner"].split("/")[0], []).append(pr)
    # The stable sort leaves ties in most-recent-first order.
    return sorted(by_org.items(), key=lambda g: len(g[1]), reverse=True)


def rows(L, owner, panel, y, status, groups):
    """Desktop rows put logo, name and pills side by side. Mobile rows are two
    tiers: logo and name across the whole row, then repos and pills below."""
    icon, qualifier = STYLES[status]
    row_h = L.pick(64, 100)
    for org, prs in groups:
        name = DISPLAY_NAMES.get(org, org)
        repos = list(dict.fromkeys(pr["repository"]["name"] for pr in prs))
        slug = f"{status}-{org}"
        logo_size = L.pick(40, 34)
        logo = f'<image href="{avatar(org)}" x="{L.pad}" y="{y + 12}" width="{logo_size}" height="{logo_size}" clip-path="url(#logo)"/>'
        title = text(L.pad + logo_size + L.pick(16, 12), y + L.pick(30, 36), "t", L.pick(18, 20), name, 600)
        repo_x, repo_size = L.pick(88, L.pad), L.pick(12, 14)
        repo_line = text(repo_x, y + L.pick(50, 78), "m", repo_size, clip(" · ".join(repos), INFO_W * L.k - repo_x - 10, repo_size), family=MONO)
        # On mobile the name runs across tile boundaries, so every tile of the
        # row draws it; desktop keeps it inside the info tile.
        shared = L.rule(y) + (title if L.mobile else "")

        panel.tile(
            f"{slug}-info", 0, INFO_W, y, row_h,
            shared + logo + ("" if L.mobile else title) + repo_line,
            f"{name} ({', '.join(repos)})", f"https://github.com/{org}",
        )

        for i in range(SLOTS):
            x = (INFO_W + i * PILL_W) * L.k
            if i >= len(prs):
                panel.tile(f"{slug}-pad{i}", INFO_W + i * PILL_W, PILL_W, y, row_h, shared)
                continue
            pr = prs[i]
            if L.mobile:
                pill = (
                    f'<rect x="{x + 4:g}" y="{y + 56}" width="{PILL_W * L.k - 8:g}" height="34" rx="17" class="p {status}"/>'
                    + text(x + PILL_W * L.k / 2, y + 78, "t", 16, f"#{pr['number']}", 500, MONO, "middle")
                )
            else:
                pill = (
                    f'<rect x="{x + 6:g}" y="{y + 14}" width="{PILL_W - 12}" height="36" rx="18" class="p"/>'
                    f'<g transform="translate({x + 20:g} {y + 24})" fill="none" class="{status}" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">{icon}</g>'
                    + text(x + 42, y + 37, "t", 14, f"#{pr['number']}", 500, MONO)
                )
            panel.tile(
                f"{slug}-pr{i}", INFO_W + i * PILL_W, PILL_W, y, row_h, shared + pill,
                f"{name} {status} pull request #{pr['number']}: {pr['title']}", pr["url"],
            )

        x = (INFO_W + SLOTS * PILL_W) * L.k
        rest = len(prs) - SLOTS
        if rest <= 0:
            panel.tile(f"{slug}-more", INFO_W + SLOTS * PILL_W, MORE_W, y, row_h, shared)
        else:
            query = f"is:pr {qualifier} author:{owner} org:{org}"
            panel.tile(
                f"{slug}-more", INFO_W + SLOTS * PILL_W, MORE_W, y, row_h,
                shared + text(x + L.pick(20, 12), y + L.pick(37, 78), "m", L.pick(14, 16), f"+{rest} more" if L.mobile else f"+{rest} more →"),
                f"{name}: {rest} more {status} pull requests",
                "https://github.com/search?type=pullrequests&q=" + urllib.parse.quote(query),
            )
        y += row_h
    return y


def open_source(L, owner, merged, in_review):
    merged_groups, review_groups = group(merged, "closedAt"), group(in_review, "createdAt")
    row_h, sub_h, foot_h = L.pick(64, 100), 56, L.pick(20, 14)
    height = L.pick(76, 80) + row_h * len(merged_groups) + foot_h
    if review_groups:
        height += sub_h + row_h * len(review_groups)
    panel = Panel(L, "oss", height)

    y = header(panel, "Open Source", f"{len(merged)} merged PRs · {len(merged_groups)} projects")
    y = rows(L, owner, panel, y, "merged", merged_groups)
    if review_groups:
        panel.tile(
            "sub", 0, WIDTH, y, sub_h,
            L.rule(y) + text(L.pad, y + 38, "m", L.pick(13, 15), f"IN REVIEW · {len(in_review)}", 600),
            f"In review: {len(in_review)} open pull requests",
        )
        rows(L, owner, panel, y + sub_h, "open", review_groups)
    footer(panel, foot_h)
    return panel


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: build-readme.py <owner> [readme]")
    owner = sys.argv[1]
    readme = pathlib.Path(sys.argv[2] if len(sys.argv) > 2 else "README.md")
    profile = json.loads(pathlib.Path("profile.json").read_text())

    merged = search(owner, "--merged")
    in_review = search(owner, "--state", "open")
    if not merged and not in_review:
        sys.exit(f"no contributions found for {owner} — refusing to empty the section")

    files, blocks = {}, []
    for build in [
        lambda L: hero(L, owner, profile),
        lambda L: projects(L, profile["projects"]),
        lambda L: stack(L, profile["stack"]),
        lambda L: open_source(L, owner, merged, in_review),
    ]:
        blocks.append(f'<p align="center">{emit(build(Layout(False)), build(Layout(True)), files)}</p>')

    OUT_DIR.mkdir(exist_ok=True)
    for old in OUT_DIR.glob("*.svg"):
        if old.name not in files:
            old.unlink()
    for name, svg in files.items():
        (OUT_DIR / name).write_text(svg)

    readme.write_text(
        "<!-- Generated by scripts/build-readme.py from profile.json; edit those, not this file. -->\n"
        + "\n\n".join(blocks) + "\n"
    )


if __name__ == "__main__":
    main()
