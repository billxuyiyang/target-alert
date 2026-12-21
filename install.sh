#!/bin/bash
# 安装开机自启：登录 Mac 后自动在后台运行止盈提醒，意外退出会自动重启。
# 用法：在终端里运行  bash install.sh
set -e
cd "$(dirname "$0")"
DIR="$(pwd)"
PY="$(command -v python3)"
LABEL="com.target-alert"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

echo "使用的 Python：$PY（$("$PY" --version)）"
if ! "$PY" -c "import mcp, rumps" 2>/dev/null; then
  echo "正在安装需要的库……"
  "$PY" -m pip install --quiet mcp rumps
fi
if [ ! -f "$DIR/config.json" ]; then
  cp "$DIR/config.example.json" "$DIR/config.json"
  echo "已根据 config.example.json 生成 config.json（想要手机推送，记得填 bark_url）"
fi
if [ ! -f "$DIR/data/robinhood_auth.json" ]; then
  echo "⚠️ 还没登录过 Robinhood。请先运行一次：python3 rh.py SNDK  完成授权，再运行本脚本。"
  exit 1
fi

mkdir -p "$HOME/Library/LaunchAgents" "$DIR/data"
# 不让 macOS 把后台的 Python 程序“打盹”（App Nap）
defaults write org.python.python NSAppSleepDisabled -bool YES 2>/dev/null || true
cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PY</string>
    <string>$DIR/target_alert.py</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key>
  <dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>15</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>EnvironmentVariables</key>
  <dict><key>PYTHONUNBUFFERED</key><string>1</string></dict>
  <key>StandardOutPath</key><string>$DIR/data/log.txt</string>
  <key>StandardErrorPath</key><string>$DIR/data/log.txt</string>
</dict>
</plist>
PLISTEOF

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
sleep 1
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo ""
echo "✅ 安装完成！程序已经在后台运行，屏幕顶部菜单栏会出现 🎯 图标。"
echo "   以后开机会自动启动，这个终端窗口可以关掉了。"
