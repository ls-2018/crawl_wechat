"""MySQL 容器初始化脚本的程序化生成（纯标准库，任何 python3 可直接调用）。

容器把 ~/.wechat_crawler/conf/init.sql 绑定挂载为
/docker-entrypoint-initdb.d/01-schema.sql。该文件一旦缺失，Docker 启动时
会把挂载源自动补建成空目录，导致容器起不来（mount 类型不匹配）。
因此启动/恢复容器前必须先调用 ensure_init_sql()。
"""
import os
from pathlib import Path

SCHEMA = """\
-- crawl-wechat-mysql 容器初始化脚本（挂载为 /docker-entrypoint-initdb.d/01-schema.sql）
-- 仅在全新数据目录首次启动时执行；与 weread_crawler/mysql_store.py 的 SCHEMA 保持一致
CREATE TABLE IF NOT EXISTS `article_info` (
    `id`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `aid`           VARCHAR(255)    DEFAULT NULL,
    `fakeid`        VARCHAR(255)    DEFAULT NULL,
    `account_name`  VARCHAR(255)    DEFAULT NULL,
    `author_name`   VARCHAR(255)    DEFAULT NULL,
    `title`         TEXT,
    `create_time`   DATETIME        DEFAULT NULL,
    `link`          VARCHAR(1024)   DEFAULT NULL,
    `cover`         TEXT,
    `digest`        TEXT,
    `read_status`   TINYINT         NOT NULL DEFAULT 0,
    `favorite`      TINYINT         NOT NULL DEFAULT 0,
    `content_html`  LONGTEXT,
    `content_text`  LONGTEXT,
    `created_at`    DATETIME       DEFAULT NULL,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_aid` (`aid`),
    UNIQUE KEY `uk_link` (`link`(512)),
    KEY `idx_account` (`account_name`),
    KEY `idx_create_time` (`create_time`),
    KEY `idx_read_fav` (`read_status`, `favorite`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `weread_accounts` (
    `book_id`         VARCHAR(255) NOT NULL,
    `title`           VARCHAR(255) NOT NULL,
    `cover`           TEXT,
    `article_count`   INT          NOT NULL DEFAULT 0,
    `last_review_id`  VARCHAR(255) DEFAULT NULL,
    `last_crawl_at`   BIGINT       DEFAULT NULL,
    `last_error`      TEXT,
    `backfilled`      TINYINT      NOT NULL DEFAULT 0,
    `backfill_offset` INT          NOT NULL DEFAULT 0,
    PRIMARY KEY (`book_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `weread_sync_state` (
    `id`               TINYINT NOT NULL,
    `round_started_at` BIGINT  NOT NULL DEFAULT 0,
    PRIMARY KEY (`id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_unicode_ci;
"""

INIT_SQL = Path(os.path.expanduser("~/.wechat_crawler/conf/init.sql"))


def ensure_init_sql():
    """确保 init.sql 是以文件形式存在；缺失自动生成，误建目录则修复。"""
    if INIT_SQL.is_dir():
        try:
            INIT_SQL.rmdir()  # 只删 Docker 补建的空目录，非空不动
        except OSError:
            print(f"[init] {INIT_SQL} 是非空目录，请人工处理", flush=True)
            return False
    if not INIT_SQL.exists():
        INIT_SQL.parent.mkdir(parents=True, exist_ok=True)
        INIT_SQL.write_text(SCHEMA, encoding="utf-8")
        print(f"[init] 已生成容器初始化脚本 {INIT_SQL}", flush=True)
    return INIT_SQL.is_file()
