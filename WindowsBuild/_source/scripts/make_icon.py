"""
make_icon.py — 把用户给的 PNG 处理成 macOS .icns

1. 把所有近白像素 alpha 设 0 → 透明
2. 自动 trim 到非透明包围盒
3. 居中铺到 1024x1024 透明画布上（保留 ~6% 呼吸边）
4. 生成 16/32/64/128/256/512/1024 + @2x 的 iconset
5. iconutil 转 .icns

输出：
- assets/app_icon_1024.png  （主版 PNG，可用于其他用途）
- assets/app_icon.icns      （macOS 用）
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image

SRC = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
    "assets/app_icon_src.png"
)
OUT_DIR = Path("assets")
OUT_DIR.mkdir(exist_ok=True)
ICON_1024 = OUT_DIR / "app_icon_1024.png"
ICNS = OUT_DIR / "app_icon.icns"

# ====== Step 1: 读图 & 透明化白色 ======
im = Image.open(SRC).convert("RGBA")
print(f"原图: {im.size}")

px = im.load()
W, H = im.size
# 阈值：R+G+B > 720 视为接近白色（即所有通道大致 >240）
WHITE_THRESHOLD = 720
trans_count = 0
for y in range(H):
    for x in range(W):
        r, g, b, a = px[x, y]
        if r + g + b > WHITE_THRESHOLD and r > 235 and g > 235 and b > 235:
            px[x, y] = (r, g, b, 0)
            trans_count += 1
print(f"透明化像素: {trans_count} / {W*H}")

# ====== Step 2: 自动 trim 到非透明包围盒 ======
bbox = im.getbbox()
print(f"非透明包围盒: {bbox}")
trimmed = im.crop(bbox)
print(f"trim 后尺寸: {trimmed.size}")

# ====== Step 3: 居中放到 1024x1024 透明画布 ======
target = 1024
# 保留约 6% 边距（避免 macOS dock 把图标贴边）
# 钉钉/常见 app 大概是 5-8% 内边距，看起来不挤
margin_pct = 0.04
inner = int(target * (1 - margin_pct * 2))

# 强制正方形：把 trim 后的 image 居中放进 max(w,h) 的正方形里
tw, th = trimmed.size
side = max(tw, th)
square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
square.paste(trimmed, ((side - tw) // 2, (side - th) // 2), trimmed)
square = square.resize((inner, inner), Image.LANCZOS)

canvas = Image.new("RGBA", (target, target), (0, 0, 0, 0))
canvas.paste(square, ((target - inner) // 2, (target - inner) // 2), square)

canvas.save(ICON_1024, "PNG", optimize=True)
print(f"✓ 写出 1024 PNG: {ICON_1024}")

# ====== Step 4: 生成 iconset ======
iconset = OUT_DIR / "app_icon.iconset"
if iconset.exists():
    shutil.rmtree(iconset)
iconset.mkdir()

# Apple iconset 规格：每尺寸需 1x + @2x
SIZES = [
    (16, "16x16"),
    (32, "16x16@2x"),
    (32, "32x32"),
    (64, "32x32@2x"),
    (128, "128x128"),
    (256, "128x128@2x"),
    (256, "256x256"),
    (512, "256x256@2x"),
    (512, "512x512"),
    (1024, "512x512@2x"),
]

for size, name in SIZES:
    img = canvas.resize((size, size), Image.LANCZOS)
    img.save(iconset / f"icon_{name}.png", "PNG", optimize=True)
print(f"✓ 写出 iconset: {iconset}")

# ====== Step 5: iconutil 合成 .icns ======
result = subprocess.run(
    ["iconutil", "-c", "icns", str(iconset), "-o", str(ICNS)],
    capture_output=True, text=True,
)
if result.returncode != 0:
    print("❌ iconutil 失败:", result.stderr)
    sys.exit(1)
print(f"✓ 写出 .icns: {ICNS}  ({ICNS.stat().st_size // 1024} KB)")
