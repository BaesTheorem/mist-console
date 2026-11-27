#!/usr/bin/env python3
"""Build the self-contained motion mockups from the Console's real files.

    python3 build.py            # writes ../Conduit.html, ../Field.html, ../Signal.html

Each page is the real index.html body and the real stylesheets (md-tokens.css,
fonts.css, style.css) with the app scripts removed, plus the shared stage
(stage.js: one scripted turn on one clock) and one motion layer. Fonts, icons
and the crystal drawing code (mist-anims) go in as inline data, so a page opens
from disk and in the Console's sandboxed preview.
"""
import base64
import pathlib
import re

HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE.parent
STATIC = HERE.parents[3] / "static"
ANIMS = pathlib.Path.home() / "Documents" / "mist-anims" / "src"

DIRECTIONS = {
    "conduit": ("Conduit", "A"),
    "field": ("Field", "B"),
    "signal": ("Signal", "C"),
}
FONT_FAMILIES = {"Raleway", "Josefin Sans", "Poiret One"}


def data_uri(path: pathlib.Path, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode()}"


def tokens_css() -> str:
    css = (STATIC / "md-tokens.css").read_text()
    icon = data_uri(STATIC / "vendor" / "MaterialSymbolsSharp.subset.woff", "font/woff")
    css = re.sub(r'url\("vendor/MaterialSymbolsSharp\.subset\.woff[^"]*"\)', f'url("{icon}")', css)
    # the fill cut is not used by the mockups: point it at the same file
    css = re.sub(r'url\("vendor/MaterialSymbolsSharp\.fill\.woff[^"]*"\)', f'url("{icon}")', css)
    return css


def fonts_css() -> str:
    """Only the latin cut of the families the mockups use, as data URIs."""
    src = (STATIC / "fonts" / "fonts.css").read_text()
    out = []
    for block in re.findall(r"@font-face\s*\{[^}]*\}", src):
        fam = re.search(r"font-family:\s*'([^']+)'", block)
        url = re.search(r"url\(([^)]+)\)", block)
        if not fam or not url or fam.group(1) not in FONT_FAMILIES:
            continue
        name = url.group(1).strip("'\"")
        if "latin-ext" in name:
            continue
        out.append(block.replace(url.group(0), f"url({data_uri(STATIC / 'fonts' / name, 'font/woff2')})"))
    return "\n".join(out)


def style_css() -> str:
    css = (STATIC / "style.css").read_text()
    # the stage draws the crystal wallpaper on a canvas
    return css.replace('url("mist-wall.png")', "none")


def body_html() -> str:
    html = (STATIC / "index.html").read_text()
    body = re.search(r"<body>(.*)</body>", html, re.S).group(1)
    body = re.sub(r"<script\b[^>]*>.*?</script>", "", body, flags=re.S)
    # the header crystal is drawn live from the same code that renders the clips
    body = re.sub(
        r'<img id="crystalImg"[^>]*>',
        '<span id="crystalSlot" class="crystal-slot"><canvas id="hdrCrystal" class="crystal-hdr"></canvas></span>',
        body,
    )
    body = re.sub(r'<img id="logoImg"[^>]*?>', "", body, flags=re.S)
    return body


def inline_js(path: pathlib.Path) -> str:
    return path.read_text().replace("</script", "<\\/script")


def build(key: str) -> pathlib.Path:
    label, letter = DIRECTIONS[key]
    font = "Raleway, 'Avenir Next', sans-serif"
    page = f"""<!DOCTYPE html>
<html lang="en" data-theme="terminal" data-font="raleway" data-dir="{key}"
      style="--mono: {font}; --head: {font}; --rail-w: 294px">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MIST Console · motion direction {letter}: {label}</title>
<style>{tokens_css()}</style>
<style>{fonts_css()}</style>
<style>{style_css()}</style>
<style>{(HERE / "stage.css").read_text()}</style>
<script type="module">{inline_js(STATIC / "vendor" / "md.js")}</script>
</head>
<body>
{body_html()}
<div id="mockCaption"><span class="mc-dir">direction {letter} · {label}</span><span class="mc-phase"></span><span class="mc-note">mockup · scripted turn on a copy of the Console</span></div>
<script>{inline_js(ANIMS / "crystal.js")}</script>
<script>{inline_js(ANIMS / "anims.js")}</script>
<script>{inline_js(HERE / "stage.js")}</script>
<script>{inline_js(HERE / (key + ".js"))}</script>
</body>
</html>
"""
    out = OUT / f"{label}.html"
    out.write_text(page)
    return out


if __name__ == "__main__":
    for k in DIRECTIONS:
        if (HERE / (k + ".js")).exists():
            p = build(k)
            print(f"wrote {p.name}  {p.stat().st_size / 1e6:.2f} MB")
