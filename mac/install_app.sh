#!/usr/bin/env bash
# 打包成原生 语音输入.app（PyInstaller），装进「应用程序」，并设置登录后自动启动。
# 原生 App 只有一个身份，麦克风 / 辅助功能 / 输入监控权限才能稳定生效。
# 改了 voice_typer_mac.py 之后重新运行本脚本即可更新；更新后若热键或粘贴失灵，
# 到「系统设置 → 隐私与安全性」把旧的「语音输入」删掉（−）再重新打开开关。
#
# 用法：
#   bash mac/install_app.sh              打包并安装 / 更新
#   bash mac/install_app.sh --uninstall  卸载（删除 App 和开机启动）
set -euo pipefail

MAC_DIR="$(cd "$(dirname "$0")" && pwd)"
APP="/Applications/语音输入.app"
BUNDLE_ID="io.github.miloyiyangsun.voicetyper"            # 和 voice_typer_mac.spec 一致
LABEL="local.voicetyper"                                  # 开机启动项的名字
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

stop_running() {
    pkill -f "语音输入.app/Contents/MacOS/" 2>/dev/null || true
    pkill -f "mac/voice_typer_mac.py" 2>/dev/null || true
}

if [[ "${1:-}" == "--uninstall" ]]; then
    stop_running
    rm -rf "$APP" "$PLIST"
    echo "已卸载：$APP 和开机启动项"
    exit 0
fi

# 1) 打包（仓库自带脚本：mac/.venv + PyInstaller -> mac/dist/语音输入.app）
bash "$MAC_DIR/build_mac.sh"
BUILT="$MAC_DIR/dist/语音输入.app"
PY="$MAC_DIR/.venv/bin/python"

# 2) 换掉旧 App
stop_running
sleep 1
rm -rf "$APP"
ditto "$BUILT" "$APP"
# 删掉打包目录里的原件：两份同 ID 不同签名的 App 会让系统权限列表认错人
rm -rf "$MAC_DIR/dist" "$MAC_DIR/build"

# 3) 画一个话筒图标（深色圆角底 + 绿色话筒），转成 .icns 放进 App
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
"$PY" -I - "$TMP/icon.png" <<'PYEOF'
import sys
from PIL import Image, ImageDraw
S = 1024
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((80, 80, S - 80, S - 80), radius=200, fill=(31, 32, 38, 255))
g = (74, 222, 128, 255)
d.rounded_rectangle((392, 220, 632, 600), radius=120, fill=g)          # 话筒头
d.arc((300, 380, 724, 720), start=0, end=180, fill=g, width=44)        # 支架弧线
d.line((512, 720, 512, 820), fill=g, width=44)                         # 支杆
d.line((400, 820, 624, 820), fill=g, width=44)                         # 底座
img.save(sys.argv[1])
PYEOF
ICONSET="$TMP/AppIcon.iconset"
mkdir -p "$ICONSET"
for s in 16 32 128 256 512; do
    sips -z $s $s "$TMP/icon.png" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
    sips -z $((s * 2)) $((s * 2)) "$TMP/icon.png" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/AppIcon.icns"
/usr/libexec/PlistBuddy -c "Delete :CFBundleIconFile" "$APP/Contents/Info.plist" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :CFBundleIconFile string AppIcon" "$APP/Contents/Info.plist"

# 4) 重新签名。优先用钥匙串里的自签名证书：身份固定，系统权限才认得、重新打包也不丢；
#    没有证书就退回临时签名（ad-hoc），新版 macOS 可能不让它进权限列表。
SIGN_IDENTITY="${VOICE_TYPER_SIGN_IDENTITY:-VoiceTyper Local Signing}"
if security find-identity -v -p codesigning | grep -q "\"$SIGN_IDENTITY\""; then
    codesign --force --deep --sign "$SIGN_IDENTITY" "$APP"
    echo "签名：$SIGN_IDENTITY"
else
    codesign --force --deep --sign - "$APP"
    echo "提示：没找到证书「$SIGN_IDENTITY」，用了临时签名，权限可能加不上"
fi
xattr -dr com.apple.quarantine "$APP" 2>/dev/null || true
touch "$APP"     # 让访达刷新图标

# 5) 开机启动：登录时用 open 打开 App（-g 不抢前台）
mkdir -p "$(dirname "$PLIST")"
cat > "$PLIST" <<AGENTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/open</string>
        <string>-g</string>
        <string>-a</string>
        <string>$APP</string>
    </array>
    <key>RunAtLoad</key><true/>
    <key>LimitLoadToSessionType</key><string>Aqua</string>
</dict>
</plist>
AGENTEOF

echo "已安装：$APP（$BUNDLE_ID）"
echo "开机启动：$PLIST（下次登录生效）"
echo "现在打开：open \"$APP\""
