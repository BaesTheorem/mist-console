#!/usr/bin/env python3
"""Render a mockup page to stills or a looping GIF, frame by frame.

    python3 render.py still PAGE.html OUT.png T [T ...]     one PNG per time (OUT-<t>.png)
    python3 render.py gif   PAGE.html OUT.gif [--fps 20] [--w 1120] [--h 728] [--scale 1]

The page exposes STAGE.seek(t) and STAGE.LOOP, so each frame is drawn for an
exact time and the loop closes. Headless Chromium through Playwright: no window.
"""
import argparse
import pathlib
import subprocess
import sys
import tempfile

from playwright.sync_api import sync_playwright

ap = argparse.ArgumentParser()
ap.add_argument("mode", choices=["still", "gif"])
ap.add_argument("page")
ap.add_argument("out")
ap.add_argument("times", nargs="*", type=float)
ap.add_argument("--fps", type=int, default=20)
ap.add_argument("--w", type=int, default=1120)
ap.add_argument("--h", type=int, default=728)
ap.add_argument("--scale", type=float, default=1.0)
ap.add_argument("--colors", type=int, default=256)
a = ap.parse_args()

url = pathlib.Path(a.page).resolve().as_uri()
with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width": a.w, "height": a.h}, device_scale_factor=a.scale)
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
    pg.goto(url)
    try:
        pg.wait_for_function("typeof STAGE !== 'undefined' && STAGE.ready === true", timeout=20000)
    except Exception:
        print("PAGE ERRORS:", *errs[:8], sep="\n  ", file=sys.stderr)
        raise
    loop = pg.evaluate("STAGE.LOOP")
    if a.mode == "still":
        for t in a.times:
            pg.evaluate("t => STAGE.seek(t)", t)
            out = a.out.replace(".png", f"-{t:05.2f}.png")
            pg.screenshot(path=out)
            print("wrote", out)
    else:
        n = round(loop * a.fps)
        with tempfile.TemporaryDirectory() as d:
            for i in range(n):
                pg.evaluate("t => STAGE.seek(t)", i / a.fps)
                pg.screenshot(path=f"{d}/f{i:04d}.png")
                if i % 8 == 0:
                    print(f"{100 * i // n}%  frame {i}/{n}", flush=True)
            vf = (f"split[a][b];[a]palettegen=max_colors={a.colors}:stats_mode=full[p];"
                  "[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle")
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(a.fps), "-i", f"{d}/f%04d.png",
                            "-vf", vf, "-loop", "0", a.out], check=True)
        print("wrote", a.out, f"{pathlib.Path(a.out).stat().st_size / 1e6:.1f} MB")
    b.close()
    if errs:
        print("PAGE ERRORS:", *errs[:8], sep="\n  ", file=sys.stderr)
