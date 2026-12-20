#!/bin/bash
# 打包自包含 macOS .app：内嵌 Python 运行时 + 依赖 + 项目代码
# 双击即可运行，目标机器无需安装 Python/依赖
# （仍需：Docker 或本机 MySQL、首次扫码登录、辅助功能授权）
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
APP_NAME="微信公众号"
OUT="$SRC/dist"
CACHE_DIR="$SRC/.appbuild"
APP="$CACHE_DIR/app/$APP_NAME.app"   # app 只是中间产物，dist 只保留 DMG
RES="$APP/Contents/Resources"
APP_VERSION="${APP_VERSION:-1.1}"
APP_BUILD="${APP_BUILD:-4}"
DMG_PATH="${DMG_PATH:-$OUT/$APP_NAME.dmg}"

# python-build-standalone 镜像（npmmirror）
RUNTIME_VER="cpython-3.12.16+20261201"
RUNTIME_FILE="$RUNTIME_VER-aarch64-apple-darwin-install_only.tar.gz"
RUNTIME_URL="https://registry.npmmirror.com/-/binary/python-build-standalone/20261201/$RUNTIME_FILE"

ARCH="$(uname -m)"
if [ "$ARCH" != "arm64" ]; then
  echo "[build] 当前架构 $ARCH，脚本内置的是 arm64 运行时，请改 RUNTIME_FILE"; exit 1
fi
rm -rf ${OUT} || true
# ---------- 1. 下载/缓存独立 Python 运行时 ----------
mkdir -p "$CACHE_DIR"
if [ ! -f "$CACHE_DIR/$RUNTIME_FILE" ]; then
  echo "[build] 下载独立 Python 运行时（约 40MB，仅首次）"
  curl -L --fail --retry 2 -o "$CACHE_DIR/$RUNTIME_FILE" "$RUNTIME_URL"
fi

# ---------- 2. 组装 bundle ----------
# 上一版可能把 __pycache__ 设为只读，替换前先恢复写权限。
[ -d "$APP" ] && chmod -R u+w "$APP" 2>/dev/null || true
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$RES"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleName</key><string>$APP_NAME</string>
	<key>CFBundleDisplayName</key><string>$APP_NAME</string>
	<key>CFBundleIdentifier</key><string>org.pythonmac.unspecified.微信公众号</string>
	<key>CFBundleExecutable</key><string>$APP_NAME</string>
	<key>CFBundleIconFile</key><string>AppIcon</string>
	<key>CFBundlePackageType</key><string>APPL</string>
	<key>CFBundleShortVersionString</key><string>$APP_VERSION</string>
	<key>CFBundleVersion</key><string>$APP_BUILD</string>
	<key>LSUIElement</key><true/>
	<key>NSHighResolutionCapable</key><true/>
	<key>LSMinimumSystemVersion</key><string>12.0</string>
	<key>LSEnvironment</key>
	<dict>
		<key>WEREAD_LAUNCH</key><string>1</string>
		<key>PYTHONNOUSERSITE</key><string>1</string>
		<key>PYTHONDONTWRITEBYTECODE</key><string>1</string>
		<key>PYTHONPYCACHEPREFIX</key><string>$HOME/.wechat_crawler/run/pycache</string>
	</dict>
</dict>
</plist>
PLIST

echo "[build] 解压运行时 -> Contents/Resources/runtime"
mkdir -p "$RES/runtime"
tar -xzf "$CACHE_DIR/$RUNTIME_FILE" -C "$RES/runtime" --strip-components=1
PY="$RES/runtime/bin/python3.12"

echo "[build] 复制项目代码 -> Contents/Resources/app"
rsync -a \
  --exclude '.git' --exclude '__pycache__' --exclude '*.pyc' \
  --exclude '/data' --exclude 'venv' --exclude '.venv' --exclude '.env' --exclude 'dist' \
  --exclude 'wx.yaml' --exclude 'session.json' --exclude 'credentials.json' \
  --exclude '*.p12' --exclude '*.pem' --exclude '*.key' \
  --exclude '*.csv' --exclude '*.jsonl' --exclude '*.sql' --exclude '*.sqlite' --exclude '*.sqlite3' \
  --exclude '.appbuild' --exclude '.idea' --exclude 'assets' --exclude 'images' \
  "$SRC/" "$RES/app/"
# 悬浮头像素材是运行必需的
mkdir -p "$RES/app/assets"
cp "$SRC/assets/luo_xiaohei_sprite.png" "$RES/app/assets/" 2>/dev/null || true

echo "[build] 安装依赖进内嵌运行时"
# 终端代理（如 7890）可能导致 pip 连不上镜像报 "from versions: none"，
# PyPI/清华镜像国内直连更快，这里绕过代理；失败再回退官方源重试。
PIP_ENV=(env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy -u ALL_PROXY -u all_proxy)
"${PIP_ENV[@]}" "$PY" -m pip install --no-cache-dir --quiet -r "$SRC/requirements.txt" \
    || "${PIP_ENV[@]}" "$PY" -m pip install --no-cache-dir --quiet \
        --index-url https://pypi.org/simple -r "$SRC/requirements.txt" \
    || { echo "[build] 依赖安装失败（镜像与官方源均不可达），请检查网络后重试"; exit 1; }
"$PY" -m pip install --no-cache-dir --quiet --upgrade pip >/dev/null 2>&1 || true

# ---------- 2.5 生成应用图标（罗小黑奔跑帧 + 浅色圆角底） ----------
echo "[build] 生成应用图标（罗小黑）"
SYSTEM_PY="$(command -v python3 || true)"
[ -z "$SYSTEM_PY" ] && SYSTEM_PY="/opt/miniconda3/bin/python3"
WEREAD_SRC="$SRC" "$SYSTEM_PY" - <<'ICON'
from PIL import Image, ImageDraw
import os

S = 1024
sprite = Image.open(
    os.path.join(os.environ["WEREAD_SRC"], "assets", "luo_xiaohei_sprite.png")
).convert("RGBA")
frame_w = sprite.width // 12
# 选第 4 帧（奔跑姿态较舒展）
frame = sprite.crop((3 * frame_w, 0, 4 * frame_w, sprite.height))
frame = frame.crop(frame.getbbox())

img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle([0, 0, S, S], radius=180, fill=(235, 242, 248, 255))

size = 1024
ratio = min(size / frame.width, size / frame.height)
nf = frame.resize(
    (int(frame.width * ratio), int(frame.height * ratio)), Image.LANCZOS
)
layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
layer.alpha_composite(nf, ((S - nf.width) // 2, (S - nf.height) // 2))
img = Image.alpha_composite(img, layer)

os.makedirs("/tmp/wxicon.iconset", exist_ok=True)
for s in (16, 32, 64, 128, 256, 512, 1024):
    img.resize((s, s), Image.LANCZOS).save(f"/tmp/wxicon.iconset/icon_{s}x{s}.png")
ICON
iconutil -c icns /tmp/wxicon.iconset -o "$RES/AppIcon.icns" 2>/dev/null \
  && echo "[build] 图标生成成功" || echo "[build] 图标生成失败（不影响打包）"

# ---------- 3. python 作为 bundle 主程序（无脚本中转，TCC 直接归属 app） ----------
# sitecustomize：由 LSEnvironment 的 WEREAD_LAUNCH 触发，引导运行 main.py 并重定向日志
cat > "$RES/runtime/lib/python3.12/site-packages/sitecustomize.py" <<'SITESITE'
import sys
import os

# ---- P0 防御：修正 PyInstaller bootloader fallback 的 sys.prefix ----
# PyInstaller 旧版在某些情况下会把 sys.prefix/sys.base_prefix 硬设成
# 编译时的 /install 占位符（launchd 守护进程启动时最容易触发，
# 因为 argv[0] 是 "-c" 且 cwd 不是 bundle 内），导致 encodings 模块找不到。
# 这里根据 sys.executable 的真实路径反推正确的 prefix，覆盖掉错值。
def _fix_prefix():
    exe = sys.executable
    # 预期布局：.../Contents/MacOS/<APP_NAME>  （我们 cp python3.12 到这）
    # prefix 应该就是 exe 所在的 MacOS 目录
    if exe.endswith(("/Contents/MacOS/微信公众号",
                      "/Contents/MacOS/WeReadCrawler")):
        correct = os.path.dirname(exe)
        for attr in ("prefix", "base_prefix", "exec_prefix", "base_exec_prefix"):
            cur = getattr(sys, attr, "")
            if cur and cur != correct:
                setattr(sys, attr, correct)
        # 同步修正 sys.path 里的 /install 条目
        bad = "/install/lib/python3.12"
        stdlib_dir = os.path.join(correct, "lib", "python3.12")
        new_path = []
        inserted = False
        for p in sys.path:
            if p.startswith(bad):
                if not inserted:
                    new_path.append(stdlib_dir + ".zip")
                    new_path.append(stdlib_dir)
                    new_path.append(os.path.join(stdlib_dir, "lib-dynload"))
                    inserted = True
                continue
            new_path.append(p)
        sys.path[:] = new_path

_fix_prefix()

# 必须在任何业务模块导入前关闭字节码写入；否则首次启动生成 __pycache__
# 会改变 bundle 密封资源，导致 codesign 校验失败和 TCC 授权失配。
sys.dont_write_bytecode = True

# multiprocessing spawn 的子进程（web/爬虫/资源跟踪器）也继承 WEREAD_LAUNCH，
# 但它们以 python -c 启动（argv[0] == '-c'）；登录态失效时的独立登录子进程
# 以 python -m weread_crawler login 启动（argv[0] == '-m'）——这两类都绝不能
# 在这里再执行 main.py，否则子进程会撞单实例锁直接退出，
# 导致 Web/爬虫静默死亡、独立登录永远无法完成。
if os.getenv("WEREAD_LAUNCH") == "1":
    base = sys.prefix                       # Contents/MacOS（lib 符号链接所在层）
    # 布局 A：runtime/bin 启动 -> prefix=runtime -> app 在 Resources/app
    # 布局 B：MacOS 下的 python 副本启动 -> prefix=MacOS -> app 在 Contents/Resources/app
    app_dir = os.path.join(os.path.dirname(base), "app")
    if not os.path.isdir(app_dir):
        app_dir = os.path.join(os.path.dirname(base), "Resources", "app")
    sys.path.insert(0, app_dir)
    if sys.argv[0] in ("-c", "-m"):
        # spawn/-m 子进程：日志 fd 已继承，只装时间戳包装，
        # 绝不执行 main.py（会撞单实例锁导致 Web/爬虫静默死亡）
        try:
            from weread_crawler.logstamp import install
            install()
        except Exception:
            pass
    elif sys.argv[0] == "" or os.path.abspath(sys.argv[0]) == os.path.abspath(sys.executable):
        # launcher 直启才引导 main.py：无脚本参数时 CPython 把 argv[0]
        # 置为空串（open 启动即此情形），shell 全路径直启则等于
        # sys.executable，两种都要认。否则一律视为普通脚本运行
        # （如 export_mp.sh 调 python xxx.py），绝不能 dup2/exec——
        # 不然脚本被 main.py 顶掉、撞单实例锁静默退出。
        log_dir = os.path.expanduser("~/.wechat_crawler/logs")
        os.makedirs(log_dir, exist_ok=True)
        try:
            from weread_crawler.log_setup import rotate_file
            rotate_file(os.path.join(log_dir, "app.log"))
        except Exception:
            pass
        log = open(os.path.join(log_dir, "app.log"), "ab", buffering=0)
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
        main = os.path.join(app_dir, "main.py")
        with open(main, encoding="utf-8") as f:
            code = f.read()
        gl = {"__name__": "__main__", "__file__": main}
        try:
            exec(compile(code, main, "exec"), gl)
        except SystemExit:
            pass
        # site 阶段抛 SystemExit 会被判为 Fatal Python error 并刷栈，用 os._exit 干净退出
        sys.stdout.flush()
        os._exit(0)
SITESITE

cp "$RES/runtime/bin/python3.12" "$APP/Contents/MacOS/$APP_NAME"
chmod +x "$APP/Contents/MacOS/$APP_NAME"
# python 沿"二进制所在目录/lib/python3.12"找标准库；相对链接保证 app 移动后仍有效
ln -sfn "../Resources/runtime/lib" "$APP/Contents/MacOS/lib"

# 解压会改变 .py 的 mtime；若没有匹配的 pyc，首次启动会现场编译并写入
# bundle，破坏签名和 TCC。签名前统一预编译，运行时全部命中有效缓存。
echo "[build] 预编译 Python 模块（避免首次运行改写签名资源）"
"$RES/runtime/bin/python3.12" -m compileall -q -f \
    "$RES/runtime/lib/python3.12" "$RES/app" 2>/dev/null || true
# GUI 早期启动可能无视缓存目录环境变量；直接移除缓存目录写权限，
# 保证任何遗漏的 pyc 重编译都无法改动已签名资源。
/usr/bin/find "$RES" -type d -name __pycache__ -exec chmod 555 {} + 2>/dev/null || true
/usr/bin/find "$RES" -type f -name '*.pyc' -exec chmod 444 {} + 2>/dev/null || true

# ---------- 3. 代码签名：优先自签证书（TCC 身份稳定，权限只授一次），失败退回 ad-hoc ----------
IDENTITY="WeChatMP-Crawler"
if ! security find-identity -v -p codesigning 2>/dev/null | grep -q "$IDENTITY"; then
  echo "[build] 首次运行：创建自签名代码签名证书（信任设置可能弹一次密码确认）"
  CERT_DIR="$CACHE_DIR/cert"
  mkdir -p "$CERT_DIR"
  openssl req -newkey rsa:2048 -x509 -days 3650 -nodes \
    -keyout "$CERT_DIR/key.pem" -out "$CERT_DIR/cert.pem" \
    -subj "/CN=$IDENTITY" \
    -addext "keyUsage=digitalSignature" \
    -addext "extendedKeyUsage=codeSigning" 2>/dev/null
  openssl pkcs12 -export -out "$CERT_DIR/identity.p12" \
    -inkey "$CERT_DIR/key.pem" -in "$CERT_DIR/cert.pem" \
    -certpbe PBE-SHA1-3DES -keypbe PBE-SHA1-3DES -macalg sha1 \
    -passout pass:import 2>/dev/null
  security import "$CERT_DIR/identity.p12" -k "$HOME/Library/Keychains/login.keychain-db" \
    -P import -T /usr/bin/codesign
  # 自签证书必须显式信任才能用于代码签名（用户域信任）
  security add-trusted-cert -p codeSign -k "$HOME/Library/Keychains/login.keychain-db" \
    "$CERT_DIR/cert.pem" 2>/dev/null || true
  rm -f "$CERT_DIR/identity.p12"
fi
if ! SIGN_ERR=$(codesign --force --deep --sign "$IDENTITY" "$APP" 2>&1); then
  echo "[build] 固定证书签名失败：$SIGN_ERR"
  echo "[build] 为避免每次重打包后 TCC 权限失效，已停止打包。"
  echo "[build] 请确认钥匙串中存在并允许 codesign 使用 $IDENTITY 后重试。"
  exit 1
fi
# 注意：-dv 对自签证书不显示 Authority，必须 -dvvv 才能确认签名身份
echo "[build] 签名: $(codesign -dvvv "$APP" 2>&1 | grep -m1 Authority || echo ad-hoc)"

SIZE=$(du -sh "$APP" | cut -f1)
echo "[build] app 构建完成 ($SIZE, 中间产物在 .appbuild/app/, 不进 dist)"

# ---------- 4. 打包 DMG（拖拽安装盘）；dist 只保留 DMG ----------
echo "[build] 打包 DMG"
[ -d "$OUT/$APP_NAME.app" ] && chmod -R u+w "$OUT/$APP_NAME.app" 2>/dev/null || true
rm -rf "$OUT/$APP_NAME.app"   # 清理历史遗留的 dist 内 app
DMG_STAGE="$CACHE_DIR/dmg-stage"
[ -d "$DMG_STAGE" ] && chmod -R u+w "$DMG_STAGE" 2>/dev/null || true
rm -rf "$DMG_STAGE"
mkdir -p "$DMG_STAGE"
cp -R "$APP" "$DMG_STAGE/"
ln -s /Applications "$DMG_STAGE/Applications"
cat > "$DMG_STAGE/使用说明.txt" <<'README_DMG'
【微信公众号爬虫 安装说明】

1. 将「微信公众号.app」拖入右侧 Applications 文件夹
2. 打开「应用程序 → 微信公众号」（首次运行需右键 → 打开，绕过 Gatekeeper）
3. 首次启动会自动弹出授权引导：
   - 系统设置 → 隐私与安全性 → 辅助功能（勾选本应用）
   - 系统设置 → 隐私与安全性 → 屏幕录制（勾选本应用）
4. 微信读书首次使用需扫码登录
5. 前置要求：本机安装并启动 Docker（MySQL 容器会自动拉起）
6. 数据与备份位置：~/.wechat_crawler（MySQL 数据 / 每小时备份 / conf / 日志）
README_DMG
mkdir -p "$(dirname "$DMG_PATH")"
if hdiutil create -volname "微信公众号" -srcfolder "$DMG_STAGE" \
  -ov -format UDZO "$DMG_PATH" >/dev/null 2>&1; then
  echo "[build] DMG 已生成: $DMG_PATH"
else
  echo "[build] DMG 打包失败: $DMG_PATH" >&2
  exit 1
fi
