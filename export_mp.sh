#!/bin/bash
# 公众号清单导出 · 一键脚本（幂等，可反复运行）
#
#   ./export_mp.sh          一键完成：环境自检 -> 密钥（缺失/失效自动抓取）
#                           -> 解密导出 -> 生成清单 -> 自动清理 -> 重开微信
#   ./export_mp.sh --clean  恢复系统：删除全部临时产物（含密钥）并重开微信
#
# 原理：lldb 断点 CCKeyDerivationPBKDF 抓 passphrase -> 解密微信本地 contact.db
#       -> 精确导出「关注中」公众号 -> 结合黑名单/书架生成待确认池。
#
# 对系统的改动仅限 /private/tmp 临时文件与 WeChatA.app 副本；
# /Applications/WeChat.app 原件从不修改。钩子启动的微信副本强制中文界面。
# 每次运行结束自动清理全部临时产物（副本、解密库、日志），密钥持久保留。
#
# 产物（~/.wechat_crawler/wx/）：
#   keys.txt                    passphrase 候选（600 权限，敏感）
#   需要确认的公众号列表.txt     待处理池 = 关注中 - 黑名单 - 书架已有
#   （删除的/确认的公众号列表.txt 为你手工分流用；下次运行开头自动先处理再重导）
set -e
set -o pipefail
# macOS 自带 bash 3.2 在 C locale 下会把紧跟变量的全角字符首字节吞进变量名
# （$KEYS）→ 空值+乱码）；强制 UTF-8 locale + 全文用 ${VAR} 花括号定界双保险
export LC_ALL="${LC_ALL:-en_US.UTF-8}" LANG="${LANG:-en_US.UTF-8}"
# app 内调用会继承 WEREAD_LAUNCH=1，sitecustomize 曾据此劫持 python 脚本执行；
# 本脚本的子 python 一律以普通模式运行
unset WEREAD_LAUNCH
cd "$(dirname "$0")"
WXDIR="$HOME/.wechat_crawler/wx"
KEYS="$WXDIR/keys.txt"
CNAME=crawl-wechat-mysql

# 日志策略：
# - 被 app 调用（stdout 非 tty，floating.py 已把 stdout 指到 export_mp.log）：
#   不建管道不 fork tee，所有输出直接写日志文件，杜绝 fd 交错/缓冲丢失
# - 终端运行：tee 同时上屏和落日志
mkdir -p "$HOME/.wechat_crawler/logs"
LOGF="$HOME/.wechat_crawler/logs/export_mp.log"
echo "===== $(date '+%Y-%m-%d %H:%M:%S') export_mp 开始（$*）=====" >> "$LOGF"
if [ -t 1 ]; then
  exec > >(tee -a "$LOGF") 2>&1
fi
trap 'rc=$?; echo "===== $(date "+%Y-%m-%d %H:%M:%S") export_mp 结束 exit=$rc =====" >> "$LOGF"' EXIT

# docker CLI：app 内启动 PATH 很短，按常见安装位置探测（与 backup.find_docker 一致）
find_docker() {
  for c in /usr/local/bin/docker /opt/homebrew/bin/docker \
           /Applications/Docker.app/Contents/Resources/bin/docker; do
    [ -x "$c" ] && { echo "$c"; return; }
  done
  command -v docker 2>/dev/null || true
}

# ---------- 环境自检（幂等：已就绪的项自动跳过） ----------
setup() {
  command -v xcrun >/dev/null || {
    echo "缺少 Xcode Command Line Tools：xcode-select --install"; exit 1; }
  [ -d /Applications/WeChat.app ] || echo "!! 未装 /Applications/WeChat.app（导出环节需要）"

  # 运行配置（先建，存储后端类型以配置为准）
  mkdir -p "$HOME/.wechat_crawler/conf" "$WXDIR"
  CONF="$HOME/.wechat_crawler/conf/wx.yaml"
  [ -f "$CONF" ] || { cp conf/wx.default.yaml "$CONF" 2>/dev/null || touch "$CONF"; \
    echo "!! 已生成 ${CONF}，请填写 DB/微信读书参数"; }
  STORE=$(grep -E '^ *WEREAD_STORE:' "$CONF" 2>/dev/null | tail -1 | sed 's/[^:]*://;s/[\"'\'']//g;s/ //g')
  STORE=${STORE:-mysql}

  # Python 环境：打包运行（app 内只读）用内嵌 runtime；开发环境建 .venv 装依赖
  RT="$(cd "$(dirname "$0")/../runtime/bin" 2>/dev/null && pwd || true)/python3.12"
  if [ -x "$RT" ]; then
    echo "使用内嵌运行时：$RT"
  else
    [ -d .venv ] || python3 -m venv .venv
    .venv/bin/pip install -q --upgrade pip
    .venv/bin/pip install -q -r requirements.txt
  fi

  # MySQL 容器仅在 WEREAD_STORE=mysql 时管理；sqlite 后端无需 docker
  if [ "$STORE" = "mysql" ]; then
    DOCKER="$(find_docker)"
    [ -n "$DOCKER" ] || { echo "WEREAD_STORE=mysql 但缺少 docker"; exit 1; }
    # init.sql 是容器绑定挂载源：缺失/被 Docker 误补成目录都会让容器起不来，
    # 启动前先按程序内置的表结构修复（按文件路径加载，避开包依赖）
    PYP="$([ -x .venv/bin/python ] && echo .venv/bin/python || echo python3)"
    "$PYP" -c "
import importlib.util as iu
spec = iu.spec_from_file_location('init_sql', 'weread_crawler/init_sql.py')
m = iu.module_from_spec(spec); spec.loader.exec_module(m); m.ensure_init_sql()" 2>/dev/null || true
    if ! "$DOCKER" ps --format '{{.Names}}' | grep -q "^${CNAME}$"; then
      if "$DOCKER" ps -a --format '{{.Names}}' | grep -q "^${CNAME}$"; then
        "$DOCKER" start "$CNAME" >/dev/null
      else
        mkdir -p "$HOME/.wechat_crawler/mysql"
        "$DOCKER" run -d --name "$CNAME" --restart unless-stopped -p 37189:3306 \
          -e MYSQL_ROOT_PASSWORD=wechat123 \
          -e MYSQL_DATABASE=wechat_query \
          -v "$HOME/.wechat_crawler/conf/init.sql:/docker-entrypoint-initdb.d/01-schema.sql:ro" \
          -v "$HOME/.wechat_crawler/mysql:/var/lib/mysql" \
          mysql:8 --default-authentication-plugin=mysql_native_password >/dev/null
      fi
      for _ in $(seq 1 30); do
        "$DOCKER" exec "$CNAME" mysqladmin ping -pwechat123 >/dev/null 2>&1 && break
        sleep 2
      done
    fi
    echo "环境就绪（.venv / 存储 mysql: 127.0.0.1:37189/wechat_query）"
  else
    echo "环境就绪（.venv / 存储 ${STORE}，跳过 MySQL）"
  fi
}

# ---------- --clean：恢复系统 ----------
if [ "$1" = "--clean" ]; then
  echo ">> 恢复系统修改（/private/tmp 临时产物 + 密钥文件）"
  pkill -f "WeChatA.app" 2>/dev/null || true
  rm -rf /private/tmp/wx_decrypt /private/tmp/WeChatA.app \
         /private/tmp/WeChat_signed.app /private/tmp/gta.plist \
         /private/tmp/pbkdf2.log /private/tmp/pbkdf2.log.lldb \
         /private/tmp/pbkdf2.log.lldb2 /private/tmp/mem_probe.txt \
         /private/tmp/wx_mp_shot.png 2>/dev/null || true
  rm -f /private/tmp/wx_*.png "$KEYS" 2>/dev/null || true
  # 旧版遗留的持久中间清单（已不再产出）
  rm -f "$WXDIR/mp_exact.tsv" "$WXDIR/mp_exact_full.tsv" 2>/dev/null || true
  # root 属主残留（早期 sudo 产物）需 sudo 才能删，检测到就提示
  [ -e /private/tmp/mem_ctx.txt ] && echo "提示：sudo rm -f /private/tmp/mem_ctx.txt（root 属主残留）"
  echo ">> 完成：解密库/副本/密钥已清，清单产物保留；下次运行会自动重抓密钥"
  if ! pgrep -f "/Applications/WeChat.app/Contents/MacOS/WeChat$" >/dev/null; then
    ( env LANG=zh_CN.UTF-8 LC_ALL=zh_CN.UTF-8 \
        /Applications/WeChat.app/Contents/MacOS/WeChat >/dev/null 2>&1 & )
  fi
  exit 0
fi

echo "===[0/3] 环境自检=="
setup
PY=.venv/bin/python
RT="$(cd "$(dirname "$0")/../runtime/bin" 2>/dev/null && pwd || true)/python3.12"
[ -x "$RT" ] && PY="$RT"
[ -x "$PY" ] || PY=python3
# 诊断：python 输出不缓冲、UTF-8，任何启动失败都会现形于日志
export PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8
echo ">> 运行时：$PY"
"$PY" -c "import sys; print('>> 解释器自检 OK:', sys.executable)" \
  || { echo "!! 解释器无法启动：$PY"; exit 1; }

# ---------- 执行前：先处理上一轮分流（删除->黑名单入库，确认->微信读书订阅） ----------
# apply_lists 处理完会清空这两个分流文件，随后重新从微信导出全新待确认池
DEL_F="$WXDIR/删除的公众号列表.txt"
CFM_F="$WXDIR/确认的公众号列表.txt"
if [ -s "$DEL_F" ] || [ -s "$CFM_F" ]; then
  echo ">> 检测到分流清单待处理，先执行 apply_lists"
  # 不能只看退出码：历史上 sitecustomize 曾把 python 脚本替换成 main.py，
  # 撞单实例锁后静默 exit 0，导致订阅完全没执行、清单还被后续流程覆盖。
  APPLY_OUT="$WXDIR/.apply_lists.last.log"
  if $PY wx_mp/apply_lists.py >"$APPLY_OUT" 2>&1; then
    APPLY_RC=0
  else
    APPLY_RC=$?
  fi
  # 回放子步骤输出到本脚本日志（不使用管道/tee，兼容 app 的文件描述符重定向）
  cat "$APPLY_OUT"
  if [ "$APPLY_RC" -ne 0 ]; then
    echo "!! apply_lists 执行失败（rc=${APPLY_RC}），已中止导出；分流清单未被覆盖"
    exit 1
  fi
  if ! grep -qE '处理：删除|均无数据' "$APPLY_OUT"; then
    echo "!! apply_lists 未真正执行（缺少处理摘要），已中止导出；请检查运行环境"
    exit 1
  fi
  rm -f "$APPLY_OUT"
fi

# ---------- 密钥：缺失即自动抓取 ----------
grab_keys() {
  echo ">> 抓取本机密钥（lldb 断点，微信会被重启，请在弹出的中文窗口完成登录）"
  bash wx_mp/run_hook.sh
}
if [ ! -s "$KEYS" ]; then
  grab_keys
fi

echo "===[1/3] 解密微信本地库 -> 临时清单=="
# 微信运行中时 WAL 未合并，先安全退出再读（若已退出则跳过）
quit_wechat() {
  if pgrep -f "WeChat.app/Contents/MacOS/WeChat$" >/dev/null; then
    echo ">> 退出微信以合并数据库写入（结束后自动重开）"
    osascript -e 'tell application id "com.tencent.xinWeChat" to quit' 2>/dev/null || true
    sleep 6
  fi
}
quit_wechat
if ! $PY wx_mp/wx_decrypt_export.py "$KEYS"; then
  rc=$?
  echo "!! 解密步骤失败（rc=${rc}），自动重抓密钥再试"
  grab_keys
  quit_wechat
  $PY wx_mp/wx_decrypt_export.py "$KEYS" || { echo "!! 重抓后解密仍失败"; exit 1; }
fi

echo "===[2/3] 读数据库(黑名单/书架) + 生成待确认清单==="
$PY wx_mp/mp_blacklist_sync.py

echo "===[3/3] 汇总==="
TMP_TSV=/private/tmp/wx_decrypt/mp_exact_full.tsv
if [ -s "$TMP_TSV" ]; then
  EXACT_N=$(wc -l < "$TMP_TSV" | tr -d ' ')
else
  EXACT_N="?"
fi
PENDING_N=$(grep -c . "$WXDIR/需要确认的公众号列表.txt" 2>/dev/null || true)
[ -n "$PENDING_N" ] || PENDING_N=0
echo "关注中公众号: ${EXACT_N} 个"
echo "待确认清单:   ${PENDING_N} 条 -> $WXDIR/需要确认的公众号列表.txt"
echo "分流方法:     把行剪切到 删除的/确认的公众号列表.txt，下次运行本脚本自动先处理再重导"

# ---------- 可选：把书架中的公众号整理到指定分组 ----------
# 失败不阻断导出；详细结果同时写入 logs/group_mp.log
GROUP_LOG="$HOME/.wechat_crawler/logs/group_mp.log"
GROUP_OUT="$WXDIR/.group_mp.last.log"
mkdir -p "$(dirname "$GROUP_LOG")"
echo "" >>"$GROUP_LOG"
echo "===== $(date '+%F %T') 导出后自动整理 =====" >>"$GROUP_LOG"
if $PY wx_mp/group_mp.py --auto >"$GROUP_OUT" 2>&1; then
  GROUP_RC=0
else
  GROUP_RC=$?
fi
cat "$GROUP_OUT"
cat "$GROUP_OUT" >>"$GROUP_LOG"
rm -f "$GROUP_OUT"
if [ "$GROUP_RC" -ne 0 ]; then
  echo "!! 公众号分组整理未完全成功（rc=${GROUP_RC}），详见 logs/group_mp.log；可稍后点「整理公众号分组」重试"
fi

# ---------- 运行后清理全部生成资源 ----------
pkill -f "WeChatA.app" 2>/dev/null || true
rm -rf /private/tmp/wx_decrypt /private/tmp/WeChatA.app /private/tmp/gta.plist \
       /private/tmp/pbkdf2.log /private/tmp/pbkdf2.log.lldb /private/tmp/pbkdf2.log.lldb2 \
       2>/dev/null || true
rm -f "$WXDIR/mp_exact.tsv" "$WXDIR/mp_exact_full.tsv" 2>/dev/null || true
echo ">> 已清理临时产物（密钥保留于 ${KEYS}）"
# 重开原版微信：直接启动并传中文环境变量（open 会起英文界面）；
# 子 shell 脱离进程组，脚本退出后微信不被回收
if ! pgrep -f "/Applications/WeChat.app/Contents/MacOS/WeChat$" >/dev/null; then
  ( env LANG=zh_CN.UTF-8 LC_ALL=zh_CN.UTF-8 \
      /Applications/WeChat.app/Contents/MacOS/WeChat >/dev/null 2>&1 & )
fi
