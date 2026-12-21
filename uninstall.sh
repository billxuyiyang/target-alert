#!/bin/bash
# 取消开机自启，并停止后台程序。
LABEL="com.target-alert"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
echo "已停止，并取消开机自启。"
