import argparse
import sys
import time

from . import __version__, config
from .api import WeReadClient
from .crawler import Crawler
from .errors import AuthExpired, RiskControl, WeReadError
from .export import export
from .session import WeReadSession
from .store import open_store
from .watcher import install_agent, uninstall_agent, watch


def build_parser():
    parser = argparse.ArgumentParser(
        prog="weread_crawler",
        description="基于微信读书接口的公众号文章增量采集工具",
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    login = sub.add_parser("login", help="扫码登录微信读书并保存登录态")
    login.add_argument("--timeout", type=int, default=240, help="扫码等待秒数")

    accounts_cmd = sub.add_parser("accounts", help="列出微信读书书架里订阅的公众号")
    accounts_cmd.add_argument("--no-resolve", action="store_true", help="不请求接口补全公众号名称（更快）")

    crawl = sub.add_parser("crawl", help="增量抓取公众号文章")
    crawl.add_argument("--account", help="只抓某个公众号（按名称或 bookId 匹配）")
    crawl.add_argument("--max-pages", type=int, default=config.DEFAULT_MAX_PAGES,
                       help="每个号最多翻页数，0 为一直翻到最后一页")
    crawl.add_argument("--no-content", action="store_true", help="只存标题和链接，不抓正文")
    crawl.add_argument("--full", action="store_true", help="遇到已入库文章也继续翻页（补历史）")
    crawl.add_argument("--page-interval", type=float, default=config.DEFAULT_PAGE_INTERVAL)
    crawl.add_argument("--content-interval", type=float, default=config.DEFAULT_CONTENT_INTERVAL)

    export_cmd = sub.add_parser("export", help="导出已抓取文章")
    export_cmd.add_argument("--format", default="json,csv,md", help="json,csv,md 的组合")
    export_cmd.add_argument("--out", help="导出目录")
    export_cmd.add_argument("--account", help="只导出某个公众号")
    export_cmd.add_argument("--no-content", action="store_true", help="不导出正文")

    def add_crawl_options(parser):
        parser.add_argument("--cooldown", type=float, default=5, help="两次自动同步的最小间隔（分钟）")
        parser.add_argument("--max-pages", type=int, default=1,
                            help="每个公众号每次最多翻页数，0 为一直翻到最后一页")
        parser.add_argument("--max-new", type=int, default=config.DEFAULT_MAX_NEW_ARTICLES,
                            help="单次自动同步最多新增多少篇，0 为不限")
        parser.add_argument("--no-content", action="store_true", help="自动同步时不抓正文")
        parser.add_argument("--account", help="只自动同步指定公众号（名称或 bookId）")
        parser.add_argument("--full", action="store_true", help="已有文章也继续翻页（补历史）")

    watcher = sub.add_parser("watch", help="监听微信读书 App 启动并自动抓取")
    watcher.add_argument("--interval", type=float, default=2.0, help="检测间隔秒数")
    watcher.add_argument("--run-on-start", action="store_true", help="启动时若 App 已在运行也立即抓取")
    add_crawl_options(watcher)

    agent = sub.add_parser("install-agent", help="安装 LaunchAgent，开机自启并常驻监听")
    agent.add_argument("--interval", type=float, default=2.0)
    add_crawl_options(agent)

    sub.add_parser("uninstall-agent", help="卸载 LaunchAgent")
    sub.add_parser("status", help="查看登录态与本地数据统计")

    repair = sub.add_parser("repair-links", help="修复历史文章中无效的公众号链接")
    repair.add_argument("--limit", type=int, default=200, help="最多修复多少篇")
    repair.add_argument("--interval", type=float, default=1.0, help="每篇之间的间隔秒数")
    return parser


def cmd_login(args):
    session = WeReadSession()
    session.login(timeout=args.timeout)
    print("登录完成，可以执行 crawl 抓取。")


def cmd_accounts(args):
    session = WeReadSession()
    session.ensure(interactive=False)
    store = open_store()
    try:
        known = {row["book_id"]: row["title"] for row in store.accounts() if row.get("title")}
        accounts = WeReadClient(session).subscriptions(
            titles=known, resolve=not args.no_resolve
        )
        if not accounts:
            print("书架「公众号」分组为空。请先在微信读书里订阅公众号。")
            return
        print(f"共 {len(accounts)} 个公众号：")
        for account in accounts:
            print(f"  {account['book_id']}  {account['title']}")
    finally:
        store.close()


def cmd_crawl(args):
    session = WeReadSession()
    store = open_store()
    crawler = Crawler(
        session,
        store=store,
        page_interval=args.page_interval,
        content_interval=args.content_interval,
    )
    try:
        crawler.sync(
            account_filter=args.account,
            max_pages=args.max_pages,
            with_content=not args.no_content,
            full=args.full,
            interactive=False,
        )
    finally:
        store.close()


def cmd_export(args):
    store = open_store()
    try:
        formats = tuple(f.strip() for f in args.format.split(",") if f.strip())
        written = export(
            store,
            formats=formats,
            out_dir=args.out,
            with_content=not args.no_content,
            account_id=None,
        )
        for path in written:
            print(f"已导出：{path}")
    finally:
        store.close()


def cmd_status(args):
    session = WeReadSession()
    valid = bool(session.cookies) and session.verify() is not None
    store = open_store()
    try:
        print(f"登录态文件：{session.session_path}")
        print(f"登录态有效：{'是' if valid else '否'}")
        if session.vid:
            print(f"账号 vid：{session.vid}")
        print(f"数据库：{store.path}")
        print(f"公众号数量：{len(store.accounts())}")
        print(f"文章总数：{store.article_count()}")
        for account in store.accounts():
            print(f"  {account['book_id']}  {account['title']}  {account['article_count']} 篇")
    finally:
        store.close()


def cmd_watch(args):
    watch(
        interval=args.interval,
        run_on_start=args.run_on_start,
        cooldown_minutes=args.cooldown,
        max_pages=args.max_pages,
        with_content=not args.no_content,
        account=args.account,
        max_new_articles=args.max_new,
        full=args.full,
    )


def cmd_install_agent(args):
    path = install_agent(
        interval=args.interval,
        cooldown_minutes=args.cooldown,
        max_pages=args.max_pages,
        with_content=not args.no_content,
        account=args.account,
        max_new_articles=args.max_new,
        full=args.full,
    )
    print(f"已安装并启动 LaunchAgent：{path}")
    print(f"日志：{config.LOG_PATH}")
    print("之后每次打开微信读书都会自动同步；如未登录，会自动弹出二维码。")


def cmd_uninstall_agent(args):
    removed = uninstall_agent()
    print("已卸载 LaunchAgent" if removed else "未安装 LaunchAgent")


def cmd_repair_links(args):
    session = WeReadSession()
    session.ensure(interactive=False)
    client = WeReadClient(session)
    store = open_store()
    ids = store.bad_link_articles(args.limit)
    print(f"待修复链接：{len(ids)} 篇")
    fixed = 0
    try:
        for index, aid in enumerate(ids, 1):
            link = client.article_link(aid)
            if link:
                store.set_article_link(aid, link)
                fixed += 1
            if index % 20 == 0 or index == len(ids):
                print(f"[{index}/{len(ids)}] 已修复 {fixed} 篇", flush=True)
            if index < len(ids):
                time.sleep(args.interval)
    finally:
        store.close()
    print(f"完成，修复 {fixed}/{len(ids)} 篇")


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "login": cmd_login,
        "accounts": cmd_accounts,
        "crawl": cmd_crawl,
        "export": cmd_export,
        "watch": cmd_watch,
        "install-agent": cmd_install_agent,
        "uninstall-agent": cmd_uninstall_agent,
        "status": cmd_status,
        "repair-links": cmd_repair_links,
    }
    try:
        handlers[args.command](args)
    except RiskControl as exc:
        print(f"微信读书风控：{exc}", file=sys.stderr)
        return 3
    except AuthExpired as exc:
        print(f"登录态不可用：{exc}", file=sys.stderr)
        return 2
    except WeReadError as exc:
        print(f"微信读书接口错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
