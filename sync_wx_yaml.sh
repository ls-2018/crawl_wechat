#!/bin/bash
# 将项目 .env 转换为扁平 YAML，生成随包配置模板 conf/wx.default.yaml
# （打包首次启动时由该模板生成 ~/.wechat_crawler/conf/wx.yaml；
#   已存在的 wx.yaml 不会被覆盖，本脚本也不直接改用户配置）
# 用法：./sync_wx_yaml.sh
# 规则：
#   - KEY=VALUE -> KEY: VALUE；注释行与空行原样保留
#   - 所有 *_API_KEY 一律置空占位（密钥不落盘，安装后手动填写）
set -e
ROOT="$(cd "$(dirname "$0")" && pwd)"
SRC="$ROOT/.env"
DST="$ROOT/conf/wx.default.yaml"
[ -f "$SRC" ] || { echo "找不到源文件：$SRC" >&2; exit 1; }
mkdir -p "$(dirname "$DST")"

awk '
/^[[:space:]]*$/ { print; next }
/^[[:space:]]*#/ { print; next }
/=/ {
  eq = index($0, "=")
  key = substr($0, 1, eq - 1)
  val = substr($0, eq + 1)
  gsub(/[[:space:]]+$/, "", key)
  # 所有 *_API_KEY 一律置空占位，明文密钥不落盘（安装后手动填写）
  if (key ~ /_API_KEY$/) val = ""
  print key ": " val
  next
}
{ print "# 无法解析，已跳过: " $0 }
' "$SRC" > "$DST.tmp"

cat > "$DST" <<'HEADER'
# 微信公众号爬虫配置（由 sync_wx_yaml.sh 从项目 .env 生成）
# 打包运行时 wx.yaml 是唯一配置源；开发调试时项目 .env 优先
# 修改后需重启应用生效；键名与环境变量一致
HEADER
cat "$DST.tmp" >> "$DST"
rm -f "$DST.tmp"

keys=$(grep -cE '^[A-Z][A-Z0-9_]*:' "$DST" || true)
echo "已生成 ${DST}（${keys} 个配置项；*_API_KEY 留空需手动填写）"
