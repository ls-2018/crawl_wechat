import os
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 打包运行（微信公众号.app 内）与开发调试（项目源码目录）两种模式
PACKAGED = ".app/Contents/Resources" in str(PROJECT_ROOT)

WX_YAML = Path.home() / ".wechat_crawler" / "conf" / "wx.yaml"
WX_YAML_TEMPLATE = PROJECT_ROOT / "conf" / "wx.default.yaml"


def _ensure_yaml_conf():
    """首次安装从模板生成 wx.yaml；已存在绝不覆盖（多次安装不丢用户改动）。"""
    if WX_YAML.exists():
        return False
    try:
        WX_YAML.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(WX_YAML_TEMPLATE, WX_YAML)
        return True
    except OSError:
        return False


def _load_yaml_conf(path):
    """以 ~/.wechat_crawler/conf/wx.yaml 为配置源，注入环境变量。

    不依赖 PyYAML：配置只有顶层 KEY: value 与 # 注释，手工解析即可。
    用 setdefault 语义——真实环境变量（如启动器显式设置）优先。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        # 去掉行尾注释与包裹引号，支持 ~ 展开
        value = os.path.expanduser(value.split(" #", 1)[0].strip().strip("'\""))
        if key and value:
            os.environ.setdefault(key, value)


if PACKAGED:
    # 程序运行时：只读取 wx.yaml，唯一配置源（缺失则从模板生成，存在则不覆盖）
    _ensure_yaml_conf()
    _load_yaml_conf(WX_YAML)
else:
    # 开发调试（python3 main.py）：项目 .env 优先，wx.yaml 仅补缺
    try:
        from dotenv import load_dotenv

        load_dotenv(PROJECT_ROOT / ".env")
    except ImportError:
        pass
    _load_yaml_conf(WX_YAML)

# 存储后端：mysql（默认，配合 docker compose）或 sqlite（旧的本地单文件库）
STORE_BACKEND = os.getenv("WEREAD_STORE", "mysql")
MYSQL_HOST = os.getenv("DB_HOST", "127.0.0.1")
MYSQL_PORT = int(os.getenv("DB_PORT", "13306"))
MYSQL_USER = os.getenv("DB_USER", "root")
MYSQL_PASSWORD = os.getenv("DB_PASSWORD", "wechat123")
MYSQL_DB = os.getenv("QUERY_DB", "wechat_query")

CONFIG_DIR = Path(os.environ.get("WEREAD_CRAWLER_CONFIG_DIR", Path.home() / ".config" / "weread-crawler"))
# 打包版必须写包外目录：往 .app 内写运行期文件会破坏代码签名封条
DATA_DIR = Path(os.environ.get("WEREAD_CRAWLER_DATA_DIR")
                or (Path.home() / ".wechat_crawler" / "data" if PACKAGED
                    else PROJECT_ROOT / "data"))
DB_PATH = Path(os.environ.get("WEREAD_CRAWLER_DB", DATA_DIR / "weread.db"))
SESSION_PATH = CONFIG_DIR / "session.json"
QR_PATH = CONFIG_DIR / "login_qr.svg"
LOCK_PATH = CONFIG_DIR / "crawler.lock"
EXPORT_DIR = DATA_DIR / "export"

LOG_PATH = Path.home() / "Library" / "Logs" / "weread-crawler.log"
LAUNCH_AGENT_LABEL = "com.local.weread-crawler"
LAUNCH_AGENT_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"

# 文章详情落盘开关：1 = 爬正文时同步把文章详情写入 CONTEXT_DIR（按账号分子目录）
SAVE_CONTEXT = os.environ.get("WEREAD_SAVE_CONTEXT", "0") == "1"
CONTEXT_DIR = Path(os.path.expanduser(
    os.environ.get("WEREAD_CONTEXT_DIR") or (Path.home() / ".wechat_crawler" / "context")))

# 数据库定时备份（打包部署时由 wx.yaml 指定到 ~/.wechat_crawler/data）
BACKUP_DIR = Path(os.path.expanduser(os.environ.get("WEREAD_BACKUP_DIR") or (DATA_DIR / "backup")))
BACKUP_INTERVAL = int(os.environ.get("WEREAD_BACKUP_INTERVAL", "3600"))
BACKUP_MAX_KEEP = int(os.environ.get("WEREAD_BACKUP_MAX_KEEP", "10"))

WEREAD_WEB_BASE = "https://weread.qq.com"
WEREAD_API_BASE = "https://i.weread.qq.com"

WEREAD_APP_NAME = "WeRead"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_PAGE_INTERVAL = 8.0
DEFAULT_CONTENT_INTERVAL = float(os.environ.get("WEREAD_CONTENT_INTERVAL") or 3.5)
DEFAULT_ACCOUNT_INTERVAL = 2.0
DEFAULT_MAX_PAGES = 20
DEFAULT_MAX_NEW_ARTICLES = 0
