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
    `read_source`   TINYINT         NOT NULL DEFAULT 0
        COMMENT '0=未读/默认 1=用户手动 2=AI 自动 3=历史未知',
    `favorite`      TINYINT         NOT NULL DEFAULT 0,
    `content_html`  LONGTEXT,
    `content_text`  LONGTEXT,
    `created_at`    DATETIME       DEFAULT NULL,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_aid` (`aid`),
    UNIQUE KEY `uk_link` (`link`(512)),
    KEY `idx_account` (`account_name`),
    KEY `idx_create_time` (`create_time`),
    KEY `idx_read_src` (`read_status`, `read_source`),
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

CREATE TABLE IF NOT EXISTS `app_meta` (
    `meta_key`   VARCHAR(64) NOT NULL,
    `meta_value` TEXT,
    `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`meta_key`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `label` (
    `id`             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `code`           VARCHAR(64) DEFAULT NULL,
    `name`           VARCHAR(64) NOT NULL,
    `color`          VARCHAR(16) NOT NULL DEFAULT '#1E9FFF',
    `description`    VARCHAR(512) NOT NULL DEFAULT '',
    `title_keywords` TEXT,
    `body_keywords`  TEXT,
    `regex_patterns` TEXT,
    `auto_read`      TINYINT NOT NULL DEFAULT 0,
    `is_system`      TINYINT NOT NULL DEFAULT 0,
    `sort_order`     INT NOT NULL DEFAULT 100,
    `created_at`     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_at`     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_label_code` (`code`),
    UNIQUE KEY `uk_label_name` (`name`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `article_label` (
    `id`          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `article_id`  BIGINT UNSIGNED NOT NULL,
    `label_id`    BIGINT UNSIGNED NOT NULL,
    `source`      ENUM('auto','manual','llm','rule_fallback') NOT NULL DEFAULT 'auto',
    `confidence`  DECIMAL(4,3) NOT NULL DEFAULT 0.500,
    `reason`      VARCHAR(1024) NOT NULL DEFAULT '',
    `batch_id`    VARCHAR(40) NOT NULL DEFAULT '',
    `created_at`  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_article_label` (`article_id`, `label_id`),
    KEY `idx_article_label_label` (`label_id`, `article_id`),
    KEY `idx_article_label_batch` (`batch_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `article_label_override` (
    `article_id` BIGINT UNSIGNED NOT NULL,
    `label_id`   BIGINT UNSIGNED NOT NULL,
    `action`     ENUM('added','removed') NOT NULL,
    `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`article_id`, `label_id`),
    KEY `idx_override_label` (`label_id`, `article_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `article_label_decision` (
    `id`               BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `article_id`       BIGINT UNSIGNED NOT NULL,
    `provider`         VARCHAR(32) NOT NULL DEFAULT '',
    `model`            VARCHAR(128) NOT NULL DEFAULT '',
    `prompt_version`   VARCHAR(32) NOT NULL DEFAULT '',
    `status`           VARCHAR(32) NOT NULL DEFAULT 'pending_llm',
    `rule_codes`       TEXT,
    `llm_codes`        TEXT,
    `final_codes`      TEXT,
    `llm_auto_read`    TINYINT NOT NULL DEFAULT 0,
    `final_auto_read`  TINYINT NOT NULL DEFAULT 0,
    `confidence`       DECIMAL(4,3) NOT NULL DEFAULT 0.000,
    `topic`            VARCHAR(512) NOT NULL DEFAULT '',
    `reason`           VARCHAR(1024) NOT NULL DEFAULT '',
    `error`            VARCHAR(512) NOT NULL DEFAULT '',
    `tokens_json`      TEXT,
    `latency_ms`       INT NOT NULL DEFAULT 0,
    `batch_id`         VARCHAR(40) NOT NULL DEFAULT '',
    `created_at`       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_at`       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_decision_article` (`article_id`),
    KEY `idx_decision_status` (`status`),
    KEY `idx_decision_batch` (`batch_id`),
    KEY `idx_decision_model` (`model`, `prompt_version`)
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
