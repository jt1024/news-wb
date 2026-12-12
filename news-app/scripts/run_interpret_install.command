#!/bin/zsh
# 双击/Terminal 打开即可执行：在真正的 Aqua GUI 会话中注册「解读常驻服务」。
#
# 为什么需要手动双击一次：
#   IDE / WorkBuddy 内嵌会话没有 GUI launchd 写入权限，launchctl bootstrap 会报
#   "Bootstrap failed: 5: Input/output error"。plist 已写入 ~/Library/LaunchAgents，
#   但要在当前会话真正生效，需要在 Finder 双击本文件（走 Aqua 会话）。
#   之后 macOS 每次登录都会自动加载该 plist。
cd /Users/jt/Desktop/CC/news/news-app || exit 1
echo "=== 正在注册「解读常驻服务」（持续消化待解读新闻）==="
zsh scripts/install_interpret_daemon.sh
RC=$?
echo
echo "=== 安装脚本结束（退出码 $RC）==="
echo "安装日志：/Users/jt/Desktop/CC/news/news-app/data/interpret-install.log"
echo "守护日志：/Users/jt/Desktop/CC/news/news-app/data/interpret_daemon.log"
echo "窗口可关闭（守护由 launchd 独立托管，退出本窗口不影响运行）。"
