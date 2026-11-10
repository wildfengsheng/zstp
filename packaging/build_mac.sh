#!/usr/bin/env bash
# Mac 打包：PyInstaller → dist/zstp.app → dist/zstp.dmg（拖动安装）
set -euo pipefail
cd "$(dirname "$0")/.."

python3 -m pip install -q pyinstaller
python3 -m PyInstaller packaging/zstp.spec --clean --noconfirm

# DMG（拖动安装盘）
DMG_TMP=dist/dmg_root
rm -rf "$DMG_TMP"
mkdir -p "$DMG_TMP"
cp -R "dist/zstp.app" "$DMG_TMP/"
ln -s /Applications "$DMG_TMP/Applications"
hdiutil create -volname "zstp 报告工作台" -srcfolder "$DMG_TMP" -ov -format UDZO dist/zstp.dmg
rm -rf "$DMG_TMP"

echo "== 产物 =="
ls -lh dist/zstp.app dist/zstp.dmg | awk '{print $5, $9}'
echo "提示：未签名应用首次打开需 右键 → 打开"
