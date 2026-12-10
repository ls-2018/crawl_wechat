#!/bin/bash
# 一键：检查改动 -> commit -> 构建 DMG -> push -> 打 tag -> 发布 GitHub Release
#
# 用法：
#   ./release.sh
#   ./release.sh v1.2.0 "修复多选题验证码，优化同步逻辑"
#   ./release.sh -m "本次修改说明" --draft
#   ./release.sh --dry-run
#
# 参数：
#   第一个位置参数为版本号（可省略 v 前缀，必须是 x.y.z）
#   第二个位置参数为 commit / Release 摘要
#   -v, --version <tag>       指定版本
#   -m, --message <text>      指定提交说明和 Release 摘要
#       --draft               创建草稿 Release
#       --prerelease          标记为预发布
#       --dry-run             只检查并打印计划，不提交、构建或发布
#       --allow-data          允许提交 CSV/JSONL/SQL 等数据导出文件
#   -h, --help                显示帮助
#
# 说明：
#   - 会提交所有未被 .gitignore 忽略的改动；.env、wx.yaml、密钥、登录态会被拦截。
#   - 未指定版本时，在现有最新版本标签上自动递增 patch（例如 v1 -> v1.0.1）。
#   - Release Notes 自动包含提交记录、文件变更统计、安装说明和 DMG SHA-256。
#   - 只构建 dist 下的 DMG，不会部署或重启 /Applications 中正在运行的应用。

set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

info() { printf "${BLUE}[release]${NC} %s\n" "$*"; }
ok() { printf "${GREEN}[release]${NC} %s\n" "$*"; }
warn() { printf "${YELLOW}[release]${NC} %s\n" "$*"; }
die() { printf "${RED}[release] 错误：${NC}%s\n" "$*" >&2; exit 1; }

usage() {
    sed -n '2,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

TAG_INPUT=""
MESSAGE=""
DRAFT=0
PRERELEASE=0
DRY_RUN=0
ALLOW_DATA=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        -v|--version)
            [ "$#" -ge 2 ] || die "$1 需要版本号"
            TAG_INPUT="$2"
            shift 2
            ;;
        -m|--message)
            [ "$#" -ge 2 ] || die "$1 需要提交说明"
            MESSAGE="$2"
            shift 2
            ;;
        --draft)
            DRAFT=1
            shift
            ;;
        --prerelease)
            PRERELEASE=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --allow-data)
            ALLOW_DATA=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        -*)
            die "未知参数：$1（使用 --help 查看用法）"
            ;;
        *)
            if [ -z "$TAG_INPUT" ]; then
                TAG_INPUT="$1"
            elif [ -z "$MESSAGE" ]; then
                MESSAGE="$1"
            else
                die "多余参数：$1"
            fi
            shift
            ;;
    esac
done

command -v git >/dev/null 2>&1 || die "未找到 git"
command -v gh >/dev/null 2>&1 || die "未找到 GitHub CLI（gh），请先安装并执行 gh auth login"
command -v hdiutil >/dev/null 2>&1 || die "此脚本只能在 macOS 上运行"
command -v shasum >/dev/null 2>&1 || die "未找到 shasum"

git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "当前目录不是 Git 仓库"
git remote get-url origin >/dev/null 2>&1 || die "未配置 origin 远端"
gh auth status >/dev/null 2>&1 || die "GitHub CLI 未登录，请先执行 gh auth login"

BRANCH="$(git symbolic-ref --quiet --short HEAD)" || die "当前处于 detached HEAD，请先切换到发布分支"
UPSTREAM="$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)"

info "获取远端提交和标签"
git fetch origin --tags

COMPARE_REF="$UPSTREAM"
if [ -z "$COMPARE_REF" ] && git rev-parse -q --verify "origin/$BRANCH" >/dev/null 2>&1; then
    COMPARE_REF="origin/$BRANCH"
fi
if [ -n "$COMPARE_REF" ]; then
    BEHIND="$(git rev-list --count "HEAD..$COMPARE_REF")"
    if [ "$BEHIND" -gt 0 ]; then
        die "当前分支落后 $COMPARE_REF $BEHIND 个提交，请先执行 git pull --rebase 后再发布"
    fi
fi

UNMERGED="$(git diff --name-only --diff-filter=U)"
[ -z "$UNMERGED" ] || die "存在未解决的合并冲突：\n$UNMERGED"

# 读取工作区、暂存区和未跟踪文件；-d '' 可正确处理空格和中文文件名。
CHANGED_FILES=()
while IFS= read -r -d '' file; do
    CHANGED_FILES+=("$file")
done < <(
    {
        git diff --name-only -z --diff-filter=ACMRD
        git diff --cached --name-only -z --diff-filter=ACMRD
        git ls-files --others --exclude-standard -z
    }
)

HAS_CHANGES=0
if [ "${#CHANGED_FILES[@]}" -gt 0 ]; then
    HAS_CHANGES=1
fi

# 防止把本地配置、登录态和签名材料提交到公开仓库。
for file in ${CHANGED_FILES[@]+"${CHANGED_FILES[@]}"}; do
    base="$(basename "$file")"
    case "$base" in
        .env.example|.env.template|.env.default)
            continue
            ;;
        .env|.env.*|wx.yaml|session.json|credentials.json|*.p12|*.pem|*.key)
            die "检测到敏感文件或本地配置：$file\n请先移出本次提交，或加入 .gitignore（模板请使用 wx.default.yaml / .env.example）"
            ;;
        *.csv|*.jsonl|*.sql|*.sqlite|*.sqlite3)
            if [ "$ALLOW_DATA" -eq 0 ]; then
                die "检测到数据导出文件：$file\n默认不提交文章/数据库导出；确认要公开时请显式添加 --allow-data"
            fi
            ;;
    esac
done

# 选择版本排序最高的正式标签，兼容 v1 这种省略 minor/patch 的旧标签。
PREV_TAG=""
while IFS= read -r candidate; do
    core="${candidate#v}"
    IFS=. read -r major minor patch extra <<< "$core"
    major="${major:-}"
    minor="${minor:-0}"
    patch="${patch:-0}"
    if [[ "$major" =~ ^[0-9]+$ && "$minor" =~ ^[0-9]+$ && "$patch" =~ ^[0-9]+$ && -z "${extra:-}" ]]; then
        PREV_TAG="$candidate"
        break
    fi
done < <(git tag --list 'v[0-9]*' --sort=-v:refname)

if [ -n "$TAG_INPUT" ]; then
    VERSION="${TAG_INPUT#v}"
    if [[ ! "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        die "版本号格式错误：${TAG_INPUT}（应为 v1.2.3 或 1.2.3）"
    fi
    TAG="v$VERSION"
else
    if [ -n "$PREV_TAG" ]; then
        core="${PREV_TAG#v}"
        IFS=. read -r major minor patch extra <<< "$core"
        minor="${minor:-0}"
        patch="${patch:-0}"
        TAG="v${major}.${minor}.$((patch + 1))"
    else
        TAG="v0.1.0"
    fi
    VERSION="${TAG#v}"
fi

# 干净工作区且 HEAD 正好是最新版本标签：已发布则无需再递增一个空版本；
# 只有标签、没有 Release（例如上次在上传前中断）则续发该标签。
if [ -z "$TAG_INPUT" ] && [ "$HAS_CHANGES" -eq 0 ] && [ -n "$PREV_TAG" ]; then
    PREV_COMMIT="$(git rev-parse "$PREV_TAG^{commit}")"
    if [ "$PREV_COMMIT" = "$(git rev-parse HEAD)" ]; then
        if gh release view "$PREV_TAG" >/dev/null 2>&1; then
            ok "当前提交已发布为 ${PREV_TAG}，且没有新改动；如需重新构建请显式指定该版本"
            exit 0
        fi
        info "最新标签 $PREV_TAG 尚无 Release，将继续完成发布"
        TAG="$PREV_TAG"
        VERSION="${TAG#v}"
    fi
fi

# 拉取远端可能已有但本地缺失的同名标签，便于断点重发。
REMOTE_TAG_EXISTS=0
if [ -n "$(git ls-remote --tags origin "refs/tags/$TAG")" ]; then
    REMOTE_TAG_EXISTS=1
    if ! git rev-parse -q --verify "refs/tags/$TAG" >/dev/null 2>&1; then
        git fetch origin "refs/tags/$TAG:refs/tags/$TAG"
    fi
fi

TAG_EXISTS=0
if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null 2>&1; then
    TAG_EXISTS=1
    TAG_COMMIT="$(git rev-parse "$TAG^{commit}")"
    HEAD_COMMIT="$(git rev-parse HEAD)"
    if [ "$TAG_COMMIT" != "$HEAD_COMMIT" ] || [ "$HAS_CHANGES" -eq 1 ]; then
        die "标签 $TAG 已存在且对应其他提交或仍有未提交改动。\n请使用新版本号；只有同一提交的失败重发才能复用 $TAG"
    fi
    info "标签 $TAG 已存在且指向当前提交，将续跑构建/发布"
    # Release Notes 的比较基准应跳过正在重发的标签。
    if [ "$PREV_TAG" = "$TAG" ]; then
        TAG_PARENT="$TAG_COMMIT^"
        PREV_TAG="$(git describe --tags --abbrev=0 --match 'v[0-9]*' "$TAG_PARENT" 2>/dev/null || true)"
    fi
fi

# 只对本次改动的 Python 文件做 AST 语法检查。
PY_FILES=()
for file in ${CHANGED_FILES[@]+"${CHANGED_FILES[@]}"}; do
    [[ "$file" == *.py ]] && [ -f "$file" ] && PY_FILES+=("$file")
done

PYTHON_BIN="/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"
[ -x "$PYTHON_BIN" ] || PYTHON_BIN="$(command -v python3 || true)"

if [ "${#PY_FILES[@]}" -gt 0 ]; then
    [ -n "$PYTHON_BIN" ] || die "未找到用于语法检查的 python3"
    "$PYTHON_BIN" - "${PY_FILES[@]}" <<'PY'
import ast
import sys

failed = False
for path in sys.argv[1:]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            ast.parse(handle.read(), filename=path)
        print(f"[release] 语法正常：{path}")
    except (SyntaxError, UnicodeDecodeError, OSError) as exc:
        failed = True
        print(f"[release] 语法检查失败：{path}: {exc}", file=sys.stderr)
if failed:
    raise SystemExit(1)
PY
fi

bash -n "$ROOT/build_app.sh"
bash -n "$ROOT/release.sh"

if [ "$DRY_RUN" -eq 1 ]; then
    echo
    info "Dry run，不会提交、构建、推送或发布"
    printf '  分支：%s\n' "$BRANCH"
    printf '  上一标签：%s\n' "${PREV_TAG:-无}"
    printf '  新版本：%s\n' "$TAG"
    printf '  Release 摘要：%s\n' "${MESSAGE:-release: $TAG}"
    printf '  待提交文件数：%s\n' "${#CHANGED_FILES[@]}"
    for file in ${CHANGED_FILES[@]+"${CHANGED_FILES[@]}"}; do
        printf '    - %s\n' "$file"
    done
    printf '  DMG 输出：dist/微信公众号-%s-arm64.dmg\n' "$TAG"
    exit 0
fi

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/wechat-release.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

# 1. 提交全部未忽略改动。
if [ "$HAS_CHANGES" -eq 1 ]; then
    info "暂存并提交改动"
    git add -A

    if git diff --cached --quiet; then
        warn "没有可提交的内容"
    else
        if [ -z "$MESSAGE" ]; then
            COMMIT_SUBJECT="release: $TAG"
            {
                printf '%s\n\n' "$COMMIT_SUBJECT"
                printf '变更文件：\n'
                git diff --cached --name-status
            } > "$TMP_DIR/commit-message.txt"
            git commit -F "$TMP_DIR/commit-message.txt"
        else
            git commit -m "$MESSAGE"
        fi
        ok "已提交：$(git log -1 --pretty=%h)"
    fi
else
    info "工作区没有待提交改动，将直接发布当前 HEAD"
fi

# 2. 构建带版本号的 DMG。先构建成功再推送，避免构建失败却已经推送。
BUILD_NUMBER="$(git rev-list --count HEAD)"
DMG="$ROOT/dist/微信公众号-$TAG-arm64.dmg"

info "开始构建 ${TAG}（构建号 ${BUILD_NUMBER}）"
mkdir -p "$ROOT/dist"
APP_VERSION="$VERSION" \
APP_BUILD="$BUILD_NUMBER" \
DMG_PATH="$DMG" \
    "$ROOT/build_app.sh"

[ -s "$DMG" ] || die "构建结束但未找到非空 DMG：$DMG"
info "校验 DMG 镜像"
hdiutil verify "$DMG" >/dev/null
SHA_OUTPUT="$(shasum -a 256 "$DMG")"
SHA256="${SHA_OUTPUT%% *}"
DMG_SIZE="$(du -h "$DMG" | cut -f1)"
ok "DMG 构建并校验通过：$DMG"

# 3. 推送分支和标签。
info "推送 $BRANCH 到 origin"
if [ -n "$UPSTREAM" ]; then
    git push origin "$BRANCH"
else
    git push -u origin "$BRANCH"
fi

if [ "$TAG_EXISTS" -eq 0 ]; then
    info "创建 annotated tag $TAG"
    git tag -a "$TAG" -m "Release $TAG" HEAD
fi
if [ "$REMOTE_TAG_EXISTS" -eq 0 ]; then
    info "推送标签 $TAG"
    git push origin "$TAG"
else
    info "远端标签 $TAG 已存在，跳过推送"
fi

# 4. 生成包含实际提交和文件变更的 Release Notes。
NOTES="$TMP_DIR/release-notes.md"
REPO_URL="$(gh repo view --json url --jq .url)"

{
    printf '# 微信公众号 %s\n\n' "$TAG"
    if [ -n "$MESSAGE" ]; then
        printf '## 发布说明\n\n%s\n\n' "$MESSAGE"
    fi

    printf '## 修改内容\n\n'
    if [ -n "$PREV_TAG" ]; then
        if ! git log --no-merges --pretty=format:'- %s（`%h`）' "$PREV_TAG..HEAD"; then
            printf -- '- 无法读取 %s 之后的提交记录。\n' "$PREV_TAG"
        fi
    else
        git log -50 --no-merges --pretty=format:'- %s（`%h`）' HEAD
    fi
    printf '\n\n'

    printf '## 文件变更\n\n'
    if [ -n "$PREV_TAG" ]; then
        printf '```text\n'
        git diff --stat "$PREV_TAG..HEAD" || true
        printf '```\n\n'
        printf '<details>\n<summary>查看完整文件列表</summary>\n\n```text\n'
        git diff --name-status "$PREV_TAG..HEAD" || true
        printf '```\n\n</details>\n\n'
    else
        printf '```text\n'
        git show --stat --oneline --summary HEAD || true
        printf '```\n\n'
    fi

    printf '## 下载与安装\n\n'
    printf -- '- 安装包：`微信公众号-%s-arm64.dmg`（Apple Silicon，macOS 12+）\n' "$TAG"
    printf -- '- 大小：%s\n' "$DMG_SIZE"
    printf -- '- 将「微信公众号.app」拖入「应用程序」；首次运行请右键选择「打开」。\n'
    printf -- '- 按提示授予「辅助功能」和「屏幕录制」权限；运行需要 Docker/MySQL。\n\n'

    printf '## SHA-256\n\n```text\n%s  %s\n```\n\n' "$SHA256" "$(basename "$DMG")"

    if [ -n "$PREV_TAG" ]; then
        printf '完整对比：[%s...%s](%s/compare/%s...%s)\n' \
            "$PREV_TAG" "$TAG" "$REPO_URL" "$PREV_TAG" "$TAG"
    fi
} > "$NOTES"

# 5. 创建或更新 Release，并覆盖上传同名 DMG，支持网络失败后重跑。
if gh release view "$TAG" >/dev/null 2>&1; then
    info "更新已有 GitHub Release $TAG 并替换 DMG"
    EDIT_ARGS=(
        edit "$TAG"
        --title "微信公众号 $TAG"
        --notes-file "$NOTES"
    )
    if [ "$DRAFT" -eq 1 ]; then
        EDIT_ARGS+=(--draft)
    else
        EDIT_ARGS+=(--draft=false)
    fi
    if [ "$PRERELEASE" -eq 1 ]; then
        EDIT_ARGS+=(--prerelease --latest=false)
    else
        EDIT_ARGS+=(--prerelease=false --latest)
    fi
    gh release "${EDIT_ARGS[@]}"
    gh release upload "$TAG" "$DMG" --clobber
else
    info "创建 GitHub Release $TAG 并上传 DMG"
    RELEASE_ARGS=(
        create "$TAG" "$DMG"
        --verify-tag
        --title "微信公众号 $TAG"
        --notes-file "$NOTES"
    )
    if [ "$DRAFT" -eq 1 ]; then
        RELEASE_ARGS+=(--draft)
    elif [ "$PRERELEASE" -eq 1 ]; then
        RELEASE_ARGS+=(--prerelease --latest=false)
    else
        RELEASE_ARGS+=(--latest)
    fi
    gh release "${RELEASE_ARGS[@]}"
fi

RELEASE_URL="$(gh release view "$TAG" --json url --jq .url)"
ok "发布完成：$RELEASE_URL"
ok "DMG：$DMG"
