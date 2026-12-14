#!/bin/bash
# 分支 B：lldb 断点 CCKeyDerivationPBKDF 抓 passphrase
# 无需 sudo：lldb 以普通用户启动并调试自己的子进程（目标已带 get-task-allow）
# 日志 -> /private/tmp/pbkdf2.log
set -e
cd "$(dirname "$0")"
BIN=/private/tmp/WeChatA.app/Contents/MacOS/WeChat
LOG=/private/tmp/pbkdf2.log
# 密钥属敏感数据，不落在项目目录
KEYS="$HOME/.wechat_crawler/wx/keys.txt"
mkdir -p "$(dirname "$KEYS")"

# 新机器自动建副本并带 get-task-allow 重签（macOS 的 /Applications 受 App
# 管理保护不能原地签，拷到 /private/tmp 即可无 sudo 操作）
# 校验主程序确实带 get-task-allow，否则删除重建（半截副本会签不上）
if [ ! -x "$BIN" ] || ! codesign -d --entitlements - "$BIN" 2>/dev/null | grep -q get-task-allow; then
  echo "== 首次运行：拷贝微信到 /private/tmp 并重签名（约 1-2GB，稍候）=="
  pkill -f "WeChatA.app" 2>/dev/null || true
  sleep 2
  rm -rf /private/tmp/WeChatA.app
  cp -R /Applications/WeChat.app /private/tmp/WeChatA.app
  xattr -cr /private/tmp/WeChatA.app 2>/dev/null || true
  cat > /private/tmp/gta.plist <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "https://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>com.apple.security.cs.get-task-allow</key><true/>
  <key>com.apple.security.cs.disable-library-validation</key><true/>
</dict></plist>
PLIST
  for sub in "$BIN" /private/tmp/WeChatA.app/Contents/MacOS/WeChatAppEx.app \
             /private/tmp/WeChatA.app/Contents/MacOS/WeChatHelper.app \
             /private/tmp/WeChatA.app/Contents/MacOS/XPlayer.app \
             /private/tmp/WeChatA.app; do
    [ -e "$sub" ] || continue
    codesign --force --timestamp=none --sign - \
      --entitlements /private/tmp/gta.plist "$sub" >/dev/null 2>&1 || true
  done
  if ! codesign -d --entitlements - "$BIN" 2>/dev/null | grep -q get-task-allow; then
    echo "!! 重签失败（主程序无 get-task-allow），lldb 将无法附加"; exit 1
  fi
  echo "副本就绪：${BIN}（get-task-allow 已确认）"
fi

# 强制微信界面中文：钩子内所有启动点显式传 LANG/LC_ALL=zh_CN.UTF-8，
# 不改任何系统或原版微信的持久设置（副本与原版共用容器）。

pkill -f "WeChatA.app" 2>/dev/null || true
# 关键：原版微信必须完全退出——同 bundle id 下 LaunchServices 会把副本的
# 启动请求转交给原版，副本进程随即 255 退出，断点自然不命中
osascript -e 'tell application id "com.tencent.xinWeChat" to quit' 2>/dev/null || true
for _ in 1 2 3 4 5 6 7 8 9 10; do
  pgrep -f "/Applications/WeChat.app/Contents/MacOS/WeChat$" >/dev/null || break
  sleep 2
done
pkill -f "/Applications/WeChat.app/Contents/MacOS/WeChat" 2>/dev/null || true
sleep 2
: > "$LOG"

lldb_common() {
  # 注意：Apple lldb 无 follow-child-process 设置项（会报错），勿加
  /usr/bin/lldb \
    -o "settings set target.process.stop-on-exec false" \
    -o "settings set target.env-vars LANG=zh_CN.UTF-8 LC_ALL=zh_CN.UTF-8" \
    -o "command script import $PWD/pbkdf_hook.py" \
    -o "breakpoint set --name CCKeyDerivationPBKDF" \
    -o "breakpoint command add -F pbkdf_hook.cb 1" \
    -o "process handle SIGPIPE -s false" \
    -o "target create $BIN" \
    "$@"
}

echo "== 启动 lldb 挂微信（直启），等待 75 秒 =="
LANG=zh_CN.UTF-8 LC_ALL=zh_CN.UTF-8 \
  lldb_common -o "process launch" -o "continue" >"$LOG.lldb" 2>&1 &
LLDB_PID=$!
sleep 15
# 直启的启动器进程若存活，说明微信在 lldb 下正常运行；等它打开库触发断点
if ! pgrep -f "WeChatA.app/Contents/MacOS/WeChat$" >/dev/null; then
  echo ">> 直启未存活，改用附加模式"
  kill "$LLDB_PID" 2>/dev/null || true
  MODE="post"
else
  MODE="ok"
  sleep 60
fi
kill "$LLDB_PID" 2>/dev/null || true
pkill -f "WeChatA.app" 2>/dev/null || true
sleep 1

# 未命中则重试：attach --wait 与微信启动同步进行（附加早于库打开是关键）
if [ ! -s "$LOG" ]; then
  echo "== 重试：attach --wait 模式（90 秒内完成登录并点进几个会话）=="
  pkill -f "WeChatA.app" 2>/dev/null || true
  sleep 2
  LANG=zh_CN.UTF-8 LC_ALL=zh_CN.UTF-8 \
    lldb_common -o "process attach --wait --name WeChat" -o "continue" \
    >"$LOG.lldb2" 2>&1 &
  LLDB_PID=$!
  sleep 4
  LANG=zh_CN.UTF-8 LC_ALL=zh_CN.UTF-8 "$BIN" >/dev/null 2>&1 &
  sleep 90
  kill "$LLDB_PID" 2>/dev/null || true
  pkill -f "WeChatA.app" 2>/dev/null || true
  sleep 1
fi

echo "== 抓取结果 =="
grep -c "rounds=256000" "$LOG" || echo "0 次主派生"
grep "rounds=256000" "$LOG" | head -3 | cut -c1-100 || true
grep -oE "pw=[0-9a-f]+" "$LOG" | sort -u | sed 's/pw=/PASS /' > "$KEYS"
echo "keys: $(wc -l < "$KEYS") 条 passphrase 候选 -> $KEYS"
[ -s "$LOG" ] || echo "!! 日志为空：断点未命中"

# 运行后清理：关闭微信A（含子进程）并删除全部钩子临时产物；
# 下次运行会自动重建副本
echo "== 清理生成资源 =="
pkill -f "WeChatA.app" 2>/dev/null || true
sleep 2
pkill -9 -f "WeChatA.app" 2>/dev/null || true
rm -rf /private/tmp/WeChatA.app /private/tmp/gta.plist \
       "$LOG" "$LOG.lldb" "$LOG.lldb2"
echo "已清理：微信A 已关闭，副本/日志已删除（密钥保留于 ${KEYS}）"
