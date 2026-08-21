#!/usr/bin/env python3
"""Render DESIGN.md into docs/design.html, the page published as an Artifact.

DESIGN.md is the single source of truth. This script exists because hand-mirroring
the two drifted twice; now the page cannot disagree with the document.

Requires pandoc. Run from the repo root:  python3 docs/build.py
"""
import html
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "DESIGN.md"
CSS = ROOT / "docs" / "style.css"
OUT = ROOT / "docs" / "design.html"

FONTS = ("https://fonts.googleapis.com/css2?family=Archivo:wght@500;600;700"
         "&family=Source+Serif+4:ital,opsz,wght@0,8..60,400;0,8..60,600;1,8..60,400"
         "&family=JetBrains+Mono:wght@400;500;700&display=swap")

VERDICTS = [("✅", "yes", "✓"), ("❌", "no", "✕"), ("⚠️", "open", "!"), ("⚠", "open", "!")]


def slug(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return text or "section"


def render_body(md: str) -> str:
    out = subprocess.run(
        ["pandoc", "-f", "gfm", "-t", "html5", "--no-highlight"],
        input=md, capture_output=True, text=True, check=True)
    return out.stdout


def decorate(body: str):
    """Apply the design system to pandoc's plain HTML."""
    # Verdict glyphs in tables become typed, coloured marks.
    for glyph, cls, mark in VERDICTS:
        body = body.replace(glyph, f'<span class="v {cls}">{mark}</span>')

    # Every table scrolls inside its own container.
    body = re.sub(r"<table>", '<div class="tw"><table>', body)
    body = re.sub(r"</table>", "</table></div>", body)

    # Numbered headings: "## 3. Decisions" -> a section with a typographic number.
    sections, toc = [], []
    parts = re.split(r"(?=<h2\b)", body)
    preamble = parts[0] if not parts[0].lstrip().startswith("<h2") else ""
    for part in parts[1:] if preamble else parts:
        m = re.match(r"<h2[^>]*>(.*?)</h2>(.*)", part, re.S)
        if not m:
            sections.append(part)
            continue
        title, rest = m.group(1), m.group(2)
        num = ""
        nm = re.match(r"\s*(\d+)\.\s+(.*)", title, re.S)
        if nm:
            num, title = nm.group(1), nm.group(2)
        sid = slug(title)
        label = f'<span class="num">{int(num):02d}</span>' if num else ""
        sections.append(
            f'<section id="{sid}">\n<h2>{label}{title}</h2>{rest}</section>\n')
        toc.append((num, title, sid))

    joined = preamble + "".join(sections)

    # Sub-headings: "### 3.4 Title" -> a small mono number plus the title.
    def h3(m):
        inner = m.group(1)
        nm = re.match(r"\s*(\d+\.\d+)\s+(.*)", inner, re.S)
        if nm:
            return f'<h3><span class="num">{nm.group(1)}</span>{nm.group(2)}</h3>'
        return f"<h3>{inner}</h3>"
    joined = re.sub(r"<h3[^>]*>(.*?)</h3>", h3, joined, flags=re.S)

    # Blockquotes become callouts; a leading **Lead-in** supplies the label.
    def callout(m):
        inner = m.group(1)
        lm = re.match(r"\s*<p><strong>(.*?)</strong>\s*(.*)", inner, re.S)
        if lm:
            inner = f"<p>{lm.group(2)}"
            return f'<div class="call key"><p class="t">{lm.group(1)}</p>{inner}</div>'
        return f'<div class="call key">{inner}</div>'
    joined = re.sub(r"<blockquote>(.*?)</blockquote>", callout, joined, flags=re.S)

    joined = joined.replace("<hr />", "")
    return joined, toc


def build() -> None:
    if not SRC.exists():
        sys.exit(f"missing {SRC}")
    md = SRC.read_text()

    draft = "draft"
    dm = re.search(r"^Draft (\d+)\.", md, re.M)
    if dm:
        draft = f"draft {dm.group(1)}"

    # The tagline is the one-line summary under the title in DESIGN.md.
    tag = "Parallel, isolated agentic workspaces backed by btrfs snapshots."
    tm = re.search(r"^# agent_box.*?\n\n(.+?)\n", md, re.S)
    if tm:
        tag = tm.group(1).strip()

    # Strip the H1 and the draft paragraph; the masthead carries both.
    md_body = re.sub(r"\A# .*?\n", "", md, count=1, flags=re.S)
    md_body = re.sub(r"^Draft \d+\..*?(?=\n---)", "", md_body, count=1, flags=re.S | re.M)

    body, toc = decorate(render_body(md_body))

    counts = {
        "measured": len(re.findall(r"✅|❌", md)),
    }

    toc_html = "\n".join(
        f'    <li><a href="#{sid}"><span class="n">{num or "·"}</span>'
        f"<span>{html.escape(re.sub(r'<[^>]+>', '', title))}</span></a></li>"
        for num, title, sid in toc)

    page = f"""<title>agent_box Design</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="{FONTS}">

<style>
{CSS.read_text().strip()}
</style>

<div class="wrap">
<nav class="toc" aria-label="Contents">
  <h2>Contents</h2>
  <ol>
{toc_html}
  </ol>
</nav>

<main>
<header class="mast">
  <div class="eyebrow">Design document · {draft}</div>
  <h1>agent_box</h1>
  <p class="tagline">{html.escape(tag)}</p>
  <div class="mast-meta">
    <span class="chip">branch <b>&nbsp;design/initial</b></span>
    <span class="chip yes">{counts['measured']} facts measured, not assumed</span>
    <span class="chip">generated from DESIGN.md</span>
  </div>
</header>

{body}

<footer>
  <span>agent_box · design document {draft}</span>
  <span>generated by docs/build.py</span>
  <span>canonical source: DESIGN.md</span>
</footer>
</main>
</div>
"""
    OUT.write_text(page)
    print(f"wrote {OUT} ({len(page)} bytes, {len(toc)} sections, {counts['measured']} verdicts)")


if __name__ == "__main__":
    build()
