#!/usr/bin/env python3
"""Contact sheet: python3 sheet.py OUT.png COLS FRAME.png [FRAME.png ...]"""
import sys
from PIL import Image
out, cols, files = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
ims = [Image.open(f).convert("RGB") for f in files]
w, h = ims[0].size
rows = -(-len(ims) // cols)
sheet = Image.new("RGB", (cols * w, rows * h), "#000")
for i, im in enumerate(ims):
    sheet.paste(im, ((i % cols) * w, (i // cols) * h))
sheet.save(out)
print("wrote", out, sheet.size)
