#!/bin/zsh
# 把「解读常驻服务」注册为 macOS 登录自启（launchd LaunchAgent）。
#
# 为什么要有它（2026-12-12 事故）：
#   原先解读只有两个触发点——服务内 _run_pipeline（串在抓取之后，抓取卡死就
#   永远轮不到）和会话里手动起的守护脚本（会话一结束就没了）。结果 12-08 之后
#   连续四天无人解读，积压 4778 篇。这个守护进程把解读从抓取和会话中彻底解耦：
#   常驻、互斥、遇 402/429 自动退避，消化完就休眠等新稿。
#
# KeepAlive=true：进程意外退出后由系统自动拉起，保证"永远有人在解读"。
set -u
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/com.jt.gov-news-interpret.plist"
LABEL="com.jt.gov-news-interpret"
DOMAIN="gui/$(id -u)"
LOG="$APP_DIR/data/interpret-install.log"
mkdir -p "$APP_DIR/data"

{
  echo "=== $(date '+%Y-%m-%d %H:%M:%S') 注册解读常驻服务 ==="

  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$APP_DIR/.venv/bin/python</string>
    <string>$APP_DIR/scripts/interpret_daemon.py</string>
  </array>
  <key>WorkingDirectory</key><string>$APP_DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$APP_DIR/data/interpret_daemon.out.log</string>
  <key>StandardErrorPath</key><string>$APP_DIR/data/interpret_daemon.err.log</string>
</dict>
</plist>
EOF

  echo "1) 写入 plist: $PLIST"
  plutil -lint "$PLIST" || { echo "   plist 格式错误，注册中止"; exit 1; }

  echo "2) 注册（先停旧实例，避免失败留空窗）"
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  if launchctl bootstrap "$DOMAIN" "$PLIST"; then
    echo "   注册成功"
    launchctl enable "$DOMAIN/$LABEL" 2>/dev/null || true
    launchctl kickstart -k "$DOMAIN/$LABEL" 2>/dev/null || true
  else
    echo "   注册失败（当前会话无 GUI launchd 写入权限）"
    echo "   plist 已就位且 enabled，下次登录/重启由 macOS 自动加载"
  fi

  echo "3) 注册状态"
  launchctl list 2>/dev/null | grep "$LABEL" || echo "   当前会话未注册"

  sleep 2
  echo "4) 进程状态"
  pgrep -fl "interpret_daemon.py" 2>/dev/null || echo "   未发现进程"

  echo "   守护日志: $APP_DIR/data/interpret_daemon.log"
  echo "=== 结束 ==="
} 2>&1 | tee "$LOG"
