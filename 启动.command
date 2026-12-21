#!/bin/bash
# 双击运行：重新启动后台的止盈提醒（比如在菜单栏点了“退出程序”之后，或者更新了代码之后）
LABEL="com.target-alert"
if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  launchctl kickstart -k "gui/$(id -u)/$LABEL"
  echo "✅ 已重新启动，看屏幕顶部菜单栏的 🎯 图标。这个窗口可以关掉了。"
else
  echo "还没安装开机自启。请在终端里运行：cd ~/Documents/target-alert && bash install.sh"
fi
