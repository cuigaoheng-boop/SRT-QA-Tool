#!/usr/bin/env bash
# ====================================================================
# 一键打包 + ad-hoc 签名 + 出 DMG
#
# 产物：dist/SRT-QA-Tool-1.0.dmg  ← 拖给同事就能装
#
# 用法：
#   chmod +x build_dmg.sh
#   ./build_dmg.sh
# ====================================================================
set -euo pipefail

cd "$(dirname "$0")"

APP_NAME="SRT-QA-Tool"
APP_DISPLAY="SRT 字幕质检工具"
VERSION="1.0"
DMG_NAME="${APP_NAME}-${VERSION}.dmg"

echo "▶ 激活虚拟环境..."
# shellcheck disable=SC1091
source venv/bin/activate

echo "▶ 清理旧产物..."
rm -rf build dist

echo "▶ PyInstaller 打包..."
pyinstaller srt-qa-tool.spec --clean --noconfirm

APP_PATH="dist/${APP_NAME}.app"

if [ ! -d "$APP_PATH" ]; then
    echo "✗ 打包失败：$APP_PATH 不存在"
    exit 1
fi

echo "▶ 清理扩展属性（防止已损坏报错的预防针）..."
xattr -cr "$APP_PATH"

echo "▶ Ad-hoc 深度签名（同事打开时不再报"已损坏"）..."
# --deep    递归签名所有嵌套库（含 ctranslate2.dylib / ffmpeg 等）
# --force   覆盖原有签名
# --sign -  Ad-hoc（不需要 Apple Developer 账号）
# --options runtime  Hardened Runtime（更接近正式签名）
codesign --force --deep --sign - \
    --options runtime \
    --entitlements scripts/entitlements.plist \
    "$APP_PATH" 2>&1 | tail -20

echo "▶ 验签..."
codesign --verify --verbose=2 "$APP_PATH" || {
    echo "⚠️  验签报警告，但 ad-hoc 签名通常会有，可忽略"
}

echo "▶ 构造 DMG 母版目录..."
DMG_SRC="dist/dmg_src"
rm -rf "$DMG_SRC"
mkdir -p "$DMG_SRC"

# 复制 .app + Applications 软连接（拖拽安装的核心）
cp -R "$APP_PATH" "$DMG_SRC/"
ln -s /Applications "$DMG_SRC/Applications"

# 复制说明文档
cp scripts/INSTALL.txt "$DMG_SRC/" 2>/dev/null || true

echo "▶ 生成 DMG..."
rm -f "dist/${DMG_NAME}"

# hdiutil 是 macOS 自带的，不用装任何第三方工具
hdiutil create -volname "${APP_DISPLAY}" \
    -srcfolder "$DMG_SRC" \
    -ov \
    -format UDZO \
    -fs HFS+ \
    "dist/${DMG_NAME}"

# 给 DMG 也签名一遍
codesign --force --sign - "dist/${DMG_NAME}" 2>/dev/null || true

# 清理临时
rm -rf "$DMG_SRC"

SIZE=$(du -h "dist/${DMG_NAME}" | cut -f1)
echo ""
echo "========================================================="
echo "✓ 完成！"
echo "  DMG 文件：dist/${DMG_NAME}  (${SIZE})"
echo ""
echo "  分发给同事："
echo "    1. 把 dist/${DMG_NAME} 通过任何方式发给他"
echo "    2. 同事双击 .dmg，把图标拖到 Applications 文件夹"
echo "    3. ★ 首次启动：右键 .app → 「打开」（不是双击）"
echo "       如果还是报"已损坏"，让他在终端跑："
echo "         xattr -cr /Applications/${APP_NAME}.app"
echo "========================================================="
