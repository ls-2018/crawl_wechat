# -*- coding: utf-8 -*-
"""文章标签、本地自动分类、存量回填与回滚辅助。

该模块同时服务于 Flask Web 和采集入库链路：
- Web：标签 CRUD、文章标签查询/修改、按标签筛选；
- 采集：新文章入库后自动分类并按标签设置自动已读；
- CLI：存量文章 dry-run、全量回填、审计 CSV/JSON 和回滚。
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import random
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from sub.db import mysql
from weread_crawler.config import DATA_DIR

ROOT = Path(__file__).resolve().parent.parent
OUT_ROOT = DATA_DIR / "auto_read"

# ---------------------------------------------------------------------------
# 数据库结构与种子标签
# ---------------------------------------------------------------------------

LABEL_SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS `app_meta` (
        `meta_key`   VARCHAR(64) NOT NULL,
        `meta_value` TEXT,
        `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                     ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (`meta_key`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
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
        `updated_at`     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                         ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (`id`),
        UNIQUE KEY `uk_label_code` (`code`),
        UNIQUE KEY `uk_label_name` (`name`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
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
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS `article_label_override` (
        `article_id` BIGINT UNSIGNED NOT NULL,
        `label_id`   BIGINT UNSIGNED NOT NULL,
        `action`     ENUM('added','removed') NOT NULL,
        `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                     ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (`article_id`, `label_id`),
        KEY `idx_override_label` (`label_id`, `article_id`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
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
        `updated_at`       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                           ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (`id`),
        UNIQUE KEY `uk_decision_article` (`article_id`),
        KEY `idx_decision_status` (`status`),
        KEY `idx_decision_batch` (`batch_id`),
        KEY `idx_decision_model` (`model`, `prompt_version`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
]

SEED_LABELS = [
    ("uncategorized", "未分类", "#9AA5B1", "未命中技术相关分类（新闻、影视、时事、生活等技术无关内容），统一标记已读", 1, 10),
    ("java", "Java", "#E76F00", "Java/JVM/Spring/MyBatis/Netty 等 Java 生态内容", 1, 20),
    ("cpp", "C++", "#00599C", "C++/STL/Qt/CMake 等内容，不把普通 C 语言计入", 1, 30),
    ("ruby", "Ruby", "#CC342D", "Ruby/Rails/Sinatra/Bundler/RSpec 等内容", 1, 40),
    ("postgresql", "PostgreSQL", "#336791", "PostgreSQL/Postgres/psql/pgvector 等内容", 1, 50),
    ("photo_video", "摄影摄像", "#7B61FF", "摄影、摄像、相机镜头、随拍、照片、Vlog 等", 1, 60),
    ("travel_outdoor", "旅游户外", "#2A9D8F", "旅游、旅行、徒步、登山、自驾、露营、古镇民宿等", 1, 70),
    ("life_emotion", "生活情绪段子", "#F45B69", "个人生活、情绪、随拍、段子、情感、萌宠美食等", 1, 80),
    ("recruit_event", "招聘活动", "#F4A261", "招聘、内推、校招、宣讲、直播、报名、活动推广等", 1, 90),
    ("career_talk", "技术职业讨论", "#8D99AE", "程序员职场、面试、简历、薪资、裁员、跳槽、加班等", 1, 100),
    ("course_selling", "卖课", "#D62828", "课程售卖、训练营、付费专栏、知识星球、报名优惠等", 1, 110),
    ("ad_promo", "广告推广", "#B5179E", "商业广告、软文、带货、优惠促销、商务合作等", 1, 120),
    ("algorithm_principle", "算法原理", "#264653", "数据结构、复杂度、排序/图论/动态规划等原理讲解", 1, 130),
]

SEED_VERSION = "label_seed_v1"

# ---------------------------------------------------------------------------
# 文本清洗与高精度规则
# ---------------------------------------------------------------------------

_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def clean_text(value: Any, limit: int | None = None) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value
    else:
        text = str(value)
    text = _SCRIPT_STYLE_RE.sub(" ", text)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text).strip()
    if limit and len(text) > limit:
        text = text[:limit]
    return text


def _matched_terms(pattern: re.Pattern[str], text: str) -> set[str]:
    return {m.group(0).lower() for m in pattern.finditer(text)}


JAVA_TITLE_RE = re.compile(
    r"(?<![a-z0-9])(?:java|jdk|jre|jvm|spring\s?boot|spring|mybatis|hibernate|"
    r"tomcat|netty|dubbo|maven|gradle)(?![a-z0-9])",
    re.I,
)
JAVA_BODY_RE = JAVA_TITLE_RE

CPP_TITLE_RE = re.compile(
    r"(?<![a-z0-9])(?:c\+\+|cpp|\.cpp|\.cc|std::|qt|cmake)(?![a-z0-9])",
    re.I,
)
CPP_BODY_RE = CPP_TITLE_RE

RUBY_TITLE_RE = re.compile(
    r"(?<![a-z0-9])(?:ruby(?:\s+on\s+rails)?|rails|sinatra|rubygems|bundler|"
    r"gemfile|rspec)(?![a-z0-9])",
    re.I,
)
RUBY_BODY_RE = RUBY_TITLE_RE

POSTGRES_RE = re.compile(
    r"(?<![a-z0-9])(?:postgresql|postgres|psql|pgvector|pgsql)(?![a-z0-9])",
    re.I,
)

K8S_TITLE_RE = re.compile(
    r"(?<![a-z0-9])(?:kubernetes|k8s|kubelet|kubectl|kubeadm|kube-proxy|"
    r"kube-scheduler|kube-apiserver|kube-controller|kubeconfig|kubesphere|"
    r"k3s|minikube|coredns)(?![a-z0-9])|"
    r"(?:Kubernetes|K8s|k8s)\s*(?:集群|调度|网络|存储|容器|部署|实战|指南|排错|安装)",
    re.I,
)
K8S_BODY_RE = K8S_TITLE_RE


PHOTO_STRONG_TITLE_RE = re.compile(
    r"(摄影|摄影师|摄影作品|摄像(?!头)|摄像机|相机|快门|光圈|感光度|"
    r"随手拍|航拍|vlog|写真(?!香)|影集)",
    re.I,
)
PHOTO_WEAK_TITLE_RE = re.compile(r"(照片|拍照|图集|影像|(?<!架)构图|镜头|拍摄|录像)", re.I)
PHOTO_PERSONAL_CONTEXT_RE = re.compile(
    r"(摄影|摄像(?!头)|相机|快门|光圈|随手拍|摄影师|vlog|航拍|镜头下|镜头里)", re.I
)
PHOTO_REAL_CREATION_RE = re.compile(
    r"(摄影作品|摄影构图|摄影技巧|摄影教程|快门|光圈|感光度|对焦|焦段|镜头下|"
    r"随手拍|航拍|vlog|相册|照片墙|写真)",
    re.I,
)
PHOTO_TECH_METAPHOR_RE = re.compile(
    r"(AI|人工智能|开发者|程序员|代码|大模型|模型|智能体|agent).{0,36}"
    r"(相机|摄影师|镜头)|(?:相机|摄影师|镜头).{0,36}"
    r"(AI|人工智能|开发者|程序员|代码|大模型|模型|智能体|agent)",
    re.I,
)
PHOTO_PRODUCT_VLOG_RE = re.compile(
    r"(?:低代码|大屏|可视化|数据看板|拖拉拽|拖拽).{0,24}vlog|"
    r"vlog.{0,24}(?:低代码|大屏|可视化|数据看板|拖拉拽|拖拽)",
    re.I,
)
PHOTO_DIGEST_RE = re.compile(
    r"(#\s*摄影|#\s*摄像|#\s*随手拍|#\s*风景|#\s*生活美学|手机摄影|摄影作品|"
    r"摄影构图|镜头下|快门|随手一拍|捕捉到了今天的光|每一帧都是生活)",
    re.I,
)

TRAVEL_STRONG_TITLE_RE = re.compile(
    r"(旅游|旅行|(?<!西)游记|徒步|登山|爬山|自驾|露营|景点|景区|风景区|古城|古镇|"
    r"古村|民宿|出游|游玩|环游|自驾游|海边度假|草原旅行|雪山徒步)",
)
TRAVEL_FALSE_TITLE_RE = re.compile(r"(西游记|数字游民)", re.I)
TRAVEL_TITLE_FALSE_CONTEXT_RE = re.compile(
    r"(听力|频道|法语|英语|日语|外语|礼盒|包装|穿越(?:三国|古代|小说|剧))",
    re.I,
)
TRAVEL_JOURNEY_TITLE_RE = re.compile(r"之旅")
TRAVEL_REAL_JOURNEY_RE = re.compile(
    r"(旅游|旅行|游记|徒步|登山|爬山|自驾|露营|景点|景区|古城|古镇|民宿|出游|游玩|"
    r"环游|海边|草原|雪山|湿地|公园|公交|漫步|逛吃|美食|city\s*walk)",
    re.I,
)
TRAVEL_WEAK_TITLE_RE = re.compile(r"(旅途|旅程|穿越|户外|公园|寺庙|博物馆|菜市场|花市)")
TRAVEL_BODY_CUE_RE = re.compile(
    r"(旅游|旅行|(?<!西)游记|徒步|登山|爬山|自驾|露营|景点|景区|风景区|古城|古镇|"
    r"古村|民宿|出游|游玩|环游|自驾游|机票|酒店|攻略|海边|草原|雪山|湖泊|"
    r"湿地|森林公园|度假村|路线|朝圣)"
)
TRAVEL_OUTDOOR_ACTIVITY_RE = re.compile(
    r"(徒步|登山|爬山|自驾|露营|景点|景区|风景区|古城|古镇|古村|出游|游玩|"
    r"环游|自驾游|海边度假|草原旅行|雪山徒步)"
)
TRAVEL_RECRUIT_CONTEXT_RE = re.compile(r"(实习|招聘|校招|社招|岗位|内推|offer|简历)")
TRAVEL_NONHUMAN_CONTEXT_RE = re.compile(r"(机器狗|机器人|无人机(?:配送|送货)|自动驾驶汽车)")
TRAVEL_BODY_FALSE_CONTEXT_RE = re.compile(
    r"(听力|频道|日语|法语|英语|外语|PPT|文案|营销|礼盒|广告|推广|优惠券|"
    r"AI\s*生成|大模型|搜索引擎|数据污染)",
    re.I,
)

TECH_GUARD_TITLE_RE = re.compile(
    r"(api|k8s|kubernetes|docker|linux|python|java|javascript|typescript|c\+\+|"
    r"ruby|rust|golang|go\s*语言|postgres|mysql|redis|mongo|数据库|架构|算法|代码|"
    r"程序|系统|后端|前端|运维|编译|部署|缓存|并发|线程|进程|服务器|github|git|"
    r"sql|http|tcp|(?<![a-z0-9])ai(?![a-z0-9])|人工智能|大模型|机器学习|模型|agent|llm|"
    r"chatgpt|gpt|claude|anthropic|openai|微服务|分布式|"
    r"源码|性能优化|容器|云原生|中间件|网络协议|漏洞|芯片|显卡|内核|编程|开发|"
    r"测试|自动化|存储|调度器|openkruise|cronjob|controller|operator|低代码|大屏|"
    r"token|数据传输|凹语言|deepseek|obsidian|微服务|云开发|grafana|"
    r"opentelemetry|protobuf|cmake|xdp|bcc|multus|finops|agi|可视化|3d\s*打印|"
    r"硬件|转型|上云|云支出)",
    re.I,
)

LIFE_SPECIFIC_TITLE_RE = re.compile(
    r"(感同身受|情绪价值|精神内耗|内耗|\bemo\b|治愈|焦虑|悲伤|难过|心碎|笑死|哈哈|"
    r"搞笑|段子|梗图|表情包|情感|感情|恋爱|爱情|婚姻|老公|老婆|情侣|失恋|"
    r"相亲|婆媳|育儿|母婴|家庭|父母|妈妈|爸爸|无效社交|独居|朋友圈|人生感悟|"
    r"鸡汤|松弛感|萌宠|猫咪|狗狗|宠物|美食|冷知识|随拍|碎碎念|小确幸|"
    r"今日份|晚安|早安|每日一笑)",
    re.I,
)
LIFE_TECH_GUARDED_RE = re.compile(
    r"(焦虑|治愈|情感|家庭|父母|妈妈|爸爸|老公|老婆|萌宠|猫咪|狗狗|宠物|"
    r"朋友圈|表情包|生活|日常|随笔|日记|小记|记录|杂谈|笑死|哈哈|搞笑|段子|"
    r"相亲|恋爱|爱情)",
    re.I,
)
LIFE_GENERIC_TITLE_RE = re.compile(r"(生活|日常|随笔|日记|小记|杂谈)")
LIFE_DIGEST_RE = re.compile(
    r"(#\s*生活|#\s*日常|#\s*随拍|#\s*段子|#\s*情感|#\s*治愈|#\s*萌宠|"
    r"#\s*美食|感同身受|精神内耗|情绪价值|笑死我了|哈哈哈哈|家人们谁懂啊|"
    r"今日份(?:开心|快乐|治愈)|捕捉到了今天的光)",
    re.I,
)
LIFE_FAMILY_RE = re.compile(r"(家庭|父母|妈妈|爸爸|老公|老婆|双亲|育儿|母婴|婚姻)")
LIFE_FIRST_PERSON_RE = re.compile(r"(我|本人|自家|老家|童年|妻子|丈夫|孩子)")
LIFE_PUBLIC_TOPIC_GUARD_RE = re.compile(
    r"(黄金|投资|理财|股票|基金|商业|创业|书单|读书|书评|库克|苹果|apple|ceo|"
    r"创始人|融资|财报|发布会|全模态|多模态|omni|大模型|人工智能|(?<![a-z])ai(?![a-z])|"
    r"模型发布|云服务|私有照片|一款|产品|系统|平台)",
    re.I,
)
LIFE_NEWS_QUOTE_GUARD_RE = re.compile(
    r"(库克|苹果|apple|ceo|创始人|回应|传闻|发布会|财报|融资|股价|市值)",
    re.I,
)
LIFE_NEWS_DIGEST_GUARD_RE = re.compile(
    r"(一周热点|热点精选|一周回顾|周报|早报|晚报|资讯合集|新闻精选)",
    re.I,
)
LIFE_PUBLIC_CAMPAIGN_GUARD_RE = re.compile(
    r"(校招|社招|招聘|内推|报名|大赛|活动|发布会|交流会|峰会|大会|品牌|营销|赞助)",
    re.I,
)

CAREER_STRONG_TITLE_RE = re.compile(
    r"(职业规划|职场|技术职业|面试|简历|offer|薪资|薪酬|月薪|年薪|裁员|失业|"
    r"跳槽|转行|裸辞|加班|996|007|晋升|绩效|年终奖|校招|社招|"
    r"招聘|内推|\bHR\b|35\s*岁|码农(?:日常|生活|成长|困境|危机|工资|薪资|失业|面试))",
    re.I,
)
CAREER_JOB_CHANGE_RE = re.compile(r"(离职|辞职)")
CAREER_WORK_CONTEXT_RE = re.compile(
    r"(我|程序员|码农|开发者|工程师|互联网|it|技术|职场|工作|转正|裸辞|大厂|"
    r"华为|阿里|腾讯|字节|美团|京东|百度|小米|网易|员工|打工人|kpi|绩效|"
    r"面试|简历|薪资|裁员|跳槽|职业)",
    re.I,
)
CAREER_EXEC_NEWS_GUARD_RE = re.compile(r"(CEO|总裁|马斯克|篮网|高管|创始人|社区|审核团队|董事会)")
CAREER_PAY_RE = re.compile(r"(薪资|薪酬|月薪|年薪|工资|年终奖)")
CAREER_PAY_CONTEXT_RE = re.compile(
    r"(程序员|码农|工程师|技术|开发|互联网|大厂|职场|面试|简历|offer|996|"
    r"加班|裁员|跳槽|转行|职业|腾讯|阿里|字节|华为|美团|京东|百度|小米|网易|"
    r"员工|打工人|KPI|SQL|Java|C\+\+|Python|Rust|Go|前端|后端|运维|算法)",
    re.I,
)
CAREER_PROGRAMMER_RE = re.compile(r"(程序员|码农|开发者|工程师|互联网人|it人)", re.I)
CAREER_GENERIC_TITLE_RE = re.compile(r"(上班|下班|打工|实习|工资|职场|工作|打工人)")
CAREER_GUARD_RE = re.compile(r"(支付流程|支付系统|发工资的流程|薪资系统|工资系统|商城系统)")
CAREER_RECRUIT_NEWS_GUARD_RE = re.compile(
    r"(一周热点|热点精选|一周回顾|周报|资讯合集|招聘助手|招聘系统|招聘平台|"
    r"招聘.{0,24}(?:并发|架构|如何|实践|源码|服务器|AI|人工智能|大模型))",
    re.I,
)
CAREER_CORE_TOPIC_RE = re.compile(
    r"(面试|简历|offer|薪资|薪酬|月薪|年薪|工资|裁员|失业|跳槽|转行|裸辞|加班|"
    r"996|007|晋升|绩效|年终奖|职业规划|职场|打工人|码农(?:日常|生活|成长|困境|危机|工资|薪资|失业|面试))",
    re.I,
)

RECRUIT_RE = re.compile(r"(招聘|内推|校招|社招|招新|高薪诚聘|急招|人才招聘|招聘启事|岗位推荐|实习生招聘)")
EVENT_TITLE_RE = re.compile(
    r"(沙龙|峰会|大会|发布会|meetup|workshop|讲座|宣讲会|见面会|博览会|展会|线下活动|线上活动|直播预告|直播)",
    re.I,
)
EVENT_CONVERSION_RE = re.compile(
    r"(报名中|立即报名|扫码报名|免费报名|活动报名|预约直播|预约观看|邀请函|"
    r"名额有限|限量名额|购票|门票|报名入口|扫码参会|扫码参加|招聘|内推|校招|"
    r"社招|招新|投递简历|课程优惠|训练营|付费专栏|知识星球|优惠券|福利领取|"
    r"抽奖|海报扫码|加微信)",
    re.I,
)
RECRUIT_DIRECT_RE = re.compile(
    r"(急招|高薪诚聘|招聘启事|校招|社招|内推|实习生招聘|岗位推荐|投递简历|"
    r"简历投递|\bHC\b|招新|招聘会|宣讲会|双选会)",
    re.I,
)
RECRUIT_INDUSTRY_NEWS_GUARD_RE = re.compile(
    r"(现状|调查|报告|秘籍|难题|融资|创始人|cto|ceo|对话|内幕|转投|增长|"
    r"盘点|趋势|观察|为什么|为何|如何|回应|一周热点|热点精选|一周回顾|周报|"
    r"资讯合集|招聘助手|招聘系统|招聘平台|并发|架构|源码|服务器)",
    re.I,
)
RECRUIT_EVENT_SIGNAL_RE = re.compile(
    r"(招聘会|宣讲会|双选会|招聘|内推|校招|社招|招新|投递简历|简历投递|岗位|HC|职位)",
    re.I,
)

COURSE_EXCLUDE_RE = re.compile(r"课程表")
COURSE_CONFERENCE_GUARD_RE = re.compile(r"(QCon|InfoQ|大会|出品人|明星讲师|讲师揭晓|优秀讲师|峰会)")
COURSE_FREE_SUMMARY_RE = re.compile(r"(总结报告|复盘|回顾|Q\s*&\s*A|FAQ|第[一二三四五六七八九十\d]+阶段)")
COURSE_STRONG_TITLE_RE = re.compile(
    r"(卖课|售课|课程优惠|课程报名|课程年卡|课程特惠|课程秒杀|抢课|私教|"
    r"付费课|付费专栏|知识星球|实战课|就业课|求职课|"
    r"训练营.{0,24}(?:报名|优惠|价格|￥|\d+\s*元|扫码|限时|福利|开营|招募)|"
    r"(?:课程|教程|专栏).{0,18}(?:报名|优惠|限时|扫码购买|咨询购买|抢购|折扣|福利)|"
    r"零基础.{0,12}(?:付费课|训练营|入门到精通))",
    re.I,
)
COURSE_WEAK_TITLE_RE = re.compile(r"(课程|直播课|系列课|教程|训练营|公开课|讲座)")
COMMERCIAL_CUE_RE = re.compile(
    r"(报名|优惠|课程价格|课程特惠|￥\s*\d|扫码购买|扫码报名|咨询购买|"
    r"限时折扣|课程折扣|原价.{0,12}(?:课程|课|专栏)|付费课|付费专栏|知识星球|"
    r"私教|抢课|课程年卡|加微信.{0,20}(?:课|报名|咨询)|"
    r"免费领取.{0,12}(?:课程|资料|图谱|面试题))",
    re.I,
)
COURSE_PAID_CUE_RE = re.compile(
    r"(优惠|折扣|￥\s*\d|\d+\s*元|付费|价格|年卡|私教|抢购|限时|扫码购买|"
    r"返现|骨折价|抄底价|大促|特惠|秒杀)",
    re.I,
)
COURSE_FREE_CONTENT_GUARD_RE = re.compile(
    r"(开源|免费|公益|公开课|技术公开课|目录放出|开播|讲座报名|课程完结|"
    r"第[一二三四五六七八九十\d]+季完结|更新\s*\d+\s*集|完结|"
    r"训练营.{0,16}(?:回顾|总结|复盘)|特训营.{0,16}(?:回顾|总结|复盘))",
    re.I,
)
COURSE_LEAD_MAGNET_RE = re.compile(
    r"(免费领取|扫码领取|加微信|知识星球|优惠券|￥\s*\d|\d+\s*元|"
    r"限时(?:优惠|折扣|抢购)|私教|课程年卡)",
    re.I,
)
COURSE_PLANET_PROJECT_GUARD_RE = re.compile(
    r"知识星球(?:项目|系统|小程序|源码|开发|实战|商城|书城)|"
    r"(?:项目|系统|小程序|源码|开发|实战|商城|书城)[^。\n]{0,12}知识星球",
    re.I,
)
COURSE_REAL_SALES_INTENT_RE = re.compile(
    r"(欢迎(?:加入|咨询)|扫码|优惠|折扣|付费|￥\s*\d|\d+\s*元|限时|抢购|"
    r"开通|加入我们|课程|专栏|私教)",
    re.I,
)
COURSE_DIGEST_SALES_RE = re.compile(
    r"(?:付费专栏|课程年卡|课程报名|直播课|实战课|训练营|课程|专栏)"
    r".{0,80}(?:优惠|折扣|￥\s*\d|\d+\s*元|扫码|报名|限时|抢购|领取|开通|加入|欢迎咨询)|"
    r"(?:优惠|折扣|￥\s*\d|\d+\s*元|限时|抢购).{0,40}(?:课程|专栏|训练营|知识星球)|"
    r"知识星球[^。\n]{0,80}(?:欢迎(?:加入|咨询)|加入|开通|推出|咨询|扫码|优惠|限时|￥\s*\d|\d+\s*元)|"
    r"(?:欢迎加入|加入|推出).{0,40}知识星球",
    re.I,
)

AD_TECH_TITLE_RE = re.compile(
    r"(广告系统|广告引擎|广告算法|推荐系统|信息流推荐|ctr|cvr|cpc|cpa|roas)",
    re.I,
)
AD_PROMO_TITLE_RE = re.compile(
    r"(广告合作|商务合作|广告推广|品牌合作|品牌赞助|软文推广|带货视频|带货短剧|"
    r"电商带货|直播带货|短视频带货|优惠券?分享|扫码购买|立即购买|立即下单|"
    r"限时折扣|限时优惠|立减\s*\d|代购|代充|充值优惠|促销活动|"
    r"原价[^。\n]{0,16}现价|加微信.{0,20}(?:购买|咨询|优惠|下单))",
    re.I,
)
AD_PROMO_DIGEST_RE = re.compile(
    r"(广告合作|商务合作|品牌合作|品牌赞助|软文推广|电商带货|直播带货|带货视频|"
    r"带货短剧|扫码(?:购买|下单|领券|领取)|优惠券|代金券|领券|"
    r"优惠(?:券|活动|折扣|码|价格|限时)|限时(?:优惠|折扣|特价|秒杀)|"
    r"立减\s*\d|原价[^。\n]{0,20}现价|\d+\s*元(?:秒杀|优惠券|代金券)|"
    r"加微信.{0,20}(?:购买|咨询|优惠|下单))",
    re.I,
)
AD_GENERIC_TITLE_RE = re.compile(r"(广告|促销|优惠[券卷]?|折扣|团购|种草|福利)")
AD_TECH_IMPLEMENTATION_GUARD_RE = re.compile(
    r"(系统|架构|设计|并发|库存|订单|请求|模型|算法|数据库|中间件|引擎|源码|"
    r"超卖|退款|支付|serverless|tke|kubernetes|k8s|容器|云服务|云服务器|"
    r"营销会场|直通车|电商营销|gmv|uv|技术实践|工程实践|落地实践)",
    re.I,
)
AD_CONTENT_METAPHOR_GUARD_RE = re.compile(
    r"(红楼梦|三国|水浒|西游记|历史|小说|名著|古人|影视剧情)",
    re.I,
)
AD_TOOL_TUTORIAL_GUARD_RE = re.compile(
    r"(skill|skills|工作流|流水线|教程|实战|实操|指南|AI|人工智能|大模型|模型|"
    r"生成|自动化|agent|智能体)",
    re.I,
)
AD_REAL_PURCHASE_CUE_RE = re.compile(
    r"(扫码购买|立即购买|立即下单|优惠券|￥\s*\d|\d+\s*元|限时折扣|限时优惠|"
    r"立减\s*\d|现价|返现|代购|代充)",
    re.I,
)

ALGO_EXCLUDE_RE = re.compile(r"(leetcode|力扣|算法题|每日一题|题解)", re.I)
ALGO_PRINCIPLE_CUE_RE = re.compile(r"(原理|详解|深入浅出|导论|数据结构|复杂度|图解|动画|入门|精讲)")
ALGO_STRONG_TITLE_RE = re.compile(
    r"(算法原理|算法详解|算法导论|数据结构|时间复杂度|空间复杂度|排序算法|"
    r"冒泡排序|快速排序|归并排序|堆排序|选择排序|插入排序|计数排序|基数排序|"
    r"动态规划(?:原理|详解|入门|精讲)?|图论|二叉树|红黑树|B\+?树|哈希表原理|"
    r"一致性哈希原理|共识算法原理|加密算法原理|搜索算法原理)",
    re.I,
)


def _rule_java(t: str, h: str, b: str) -> tuple[float, str] | None:
    if JAVA_TITLE_RE.search(t):
        return 0.95, "标题命中 Java/JVM/Spring 等强关键词"
    terms = _matched_terms(JAVA_BODY_RE, b)
    if len(terms) >= 2:
        return 0.78, "摘要/正文多次出现 Java 生态关键词：" + ",".join(sorted(terms)[:5])
    return None


def _rule_cpp(t: str, h: str, b: str) -> tuple[float, str] | None:
    if CPP_TITLE_RE.search(t):
        return 0.95, "标题命中 C++/STL/Qt/CMake 等强关键词"
    terms = _matched_terms(CPP_BODY_RE, b)
    if len(terms) >= 2:
        return 0.78, "摘要/正文多次出现 C++ 生态关键词：" + ",".join(sorted(terms)[:5])
    return None


def _rule_ruby(t: str, h: str, b: str) -> tuple[float, str] | None:
    if RUBY_TITLE_RE.search(t):
        return 0.95, "标题命中 Ruby/Rails 等强关键词"
    terms = _matched_terms(RUBY_BODY_RE, b)
    if len(terms) >= 2:
        return 0.78, "摘要/正文多次出现 Ruby 生态关键词：" + ",".join(sorted(terms)[:5])
    return None


def _rule_postgresql(t: str, h: str, b: str) -> tuple[float, str] | None:
    if POSTGRES_RE.search(t):
        return 0.95, "标题命中 PostgreSQL/Postgres/psql/pgvector"
    if POSTGRES_RE.search(h):
        return 0.82, "摘要前部明确出现 PostgreSQL 生态关键词"
    return None


def _rule_k8s(t: str, h: str, b: str) -> tuple[float, str] | None:
    if K8S_TITLE_RE.search(t):
        return 0.95, "标题命中 Kubernetes/K8s 等强关键词"
    terms = _matched_terms(K8S_BODY_RE, b)
    if len(terms) >= 2:
        return 0.78, "摘要/正文多次出现 Kubernetes 生态关键词：" + ",".join(sorted(terms)[:5])
    return None


def _rule_photo(t: str, h: str, b: str) -> tuple[float, str] | None:
    if PHOTO_PRODUCT_VLOG_RE.search(t):
        return None
    if PHOTO_TECH_METAPHOR_RE.search(t) and not PHOTO_REAL_CREATION_RE.search(t):
        return None
    if PHOTO_STRONG_TITLE_RE.search(t):
        if TECH_GUARD_TITLE_RE.search(t) and not PHOTO_REAL_CREATION_RE.search(t):
            return None
        return 0.9, "标题命中摄影/摄像/相机/随拍等强创作信号"
    weak_title = PHOTO_WEAK_TITLE_RE.search(t)
    personal_context = PHOTO_PERSONAL_CONTEXT_RE.search(t) or PHOTO_DIGEST_RE.search(h)
    if weak_title and personal_context:
        if TECH_GUARD_TITLE_RE.search(t) and not PHOTO_PERSONAL_CONTEXT_RE.search(t):
            return None
        return 0.78, "标题含照片/镜头/拍摄等弱信号，且有明确摄影创作语境"
    if PHOTO_DIGEST_RE.search(h) and not TECH_GUARD_TITLE_RE.search(t):
        return 0.8, "摘要包含明确摄影/随拍标签或描述"
    return None


def _rule_travel(t: str, h: str, b: str) -> tuple[float, str] | None:
    if TRAVEL_NONHUMAN_CONTEXT_RE.search(t) or TRAVEL_FALSE_TITLE_RE.search(t):
        return None
    if TRAVEL_TITLE_FALSE_CONTEXT_RE.search(t):
        return None
    if TRAVEL_JOURNEY_TITLE_RE.search(t):
        if TECH_GUARD_TITLE_RE.search(t) and not TRAVEL_REAL_JOURNEY_RE.search(t):
            return None
        if TRAVEL_REAL_JOURNEY_RE.search(t):
            return 0.82, "标题以“之旅”描述真实旅行、城市漫步或户外出行"
    if TRAVEL_STRONG_TITLE_RE.search(t):
        if TRAVEL_RECRUIT_CONTEXT_RE.search(t):
            return None
        if TECH_GUARD_TITLE_RE.search(t) and not TRAVEL_OUTDOOR_ACTIVITY_RE.search(t):
            return None
        return 0.92, "标题命中旅游/徒步/自驾/露营/古镇民宿等强关键词"
    if TRAVEL_WEAK_TITLE_RE.search(t) and TRAVEL_BODY_CUE_RE.search(h):
        if TECH_GUARD_TITLE_RE.search(t) and not TRAVEL_OUTDOOR_ACTIVITY_RE.search(t):
            return None
        return 0.76, "标题出现户外/旅途等弱信号，摘要有明确旅行线索"
    cues = set(TRAVEL_BODY_CUE_RE.findall(h))
    if (
        len(cues) >= 2
        and not TECH_GUARD_TITLE_RE.search(t)
        and not TRAVEL_BODY_FALSE_CONTEXT_RE.search(t + "\n" + h[:300])
    ):
        return 0.72, "摘要出现多个旅游/户外线索：" + ",".join(sorted(cues)[:5])
    return None


def _rule_life(t: str, h: str, b: str) -> tuple[float, str] | None:
    public_topic_guard = bool(LIFE_PUBLIC_TOPIC_GUARD_RE.search(t))
    news_quote_guard = bool(LIFE_NEWS_QUOTE_GUARD_RE.search(t))
    news_digest_guard = bool(LIFE_NEWS_DIGEST_GUARD_RE.search(t))
    personal_story = bool(LIFE_FIRST_PERSON_RE.search(t))
    if news_digest_guard and not personal_story:
        return None
    if LIFE_PUBLIC_CAMPAIGN_GUARD_RE.search(t) and not personal_story:
        return None
    if LIFE_SPECIFIC_TITLE_RE.search(t):
        # “焦虑/宠物/家庭/生活”等词可能出现在 AI、职场和技术新闻标题中；
        # 有强技术主线且没有第一人称生活叙事时降级，交由职业/活动等规则判断。
        if TECH_GUARD_TITLE_RE.search(t) and LIFE_TECH_GUARDED_RE.search(t):
            return None
        if LIFE_FAMILY_RE.search(t) and public_topic_guard and not personal_story:
            return None
        if public_topic_guard and not personal_story and LIFE_TECH_GUARDED_RE.search(t):
            return None
        return 0.9, "标题命中生活/情绪/段子/情感/萌宠美食等强信号"
    if (
        LIFE_GENERIC_TITLE_RE.search(t)
        and not TECH_GUARD_TITLE_RE.search(t)
        and not news_quote_guard
        and not (public_topic_guard and not personal_story)
    ):
        return 0.74, "标题为生活/日常/随笔类且无强技术主题词"
    if (
        LIFE_DIGEST_RE.search(h)
        and not TECH_GUARD_TITLE_RE.search(t)
        and not news_quote_guard
        and not (public_topic_guard and not personal_story)
    ):
        return 0.7, "摘要开头包含明确生活/情绪/段子标签或表达"
    return None


def _rule_career(t: str, h: str, b: str) -> tuple[float, str] | None:
    if CAREER_GUARD_RE.search(t) and not CAREER_STRONG_TITLE_RE.search(t):
        return None

    strong_match = CAREER_STRONG_TITLE_RE.search(t)
    job_change_match = CAREER_JOB_CHANGE_RE.search(t)
    if strong_match:
        # 高管薪酬、体育/公司新闻中的泛“薪酬”需有技术职场上下文。
        if CAREER_PAY_RE.search(t) and not CAREER_PAY_CONTEXT_RE.search(t):
            return None
        if (
            CAREER_RECRUIT_NEWS_GUARD_RE.search(t)
            and not CAREER_CORE_TOPIC_RE.search(t)
        ):
            return None
        return 0.92, "标题命中职场/面试/薪资/裁员/跳槽/加班等强关键词"
    if job_change_match:
        if CAREER_EXEC_NEWS_GUARD_RE.search(t) and not CAREER_WORK_CONTEXT_RE.search(t):
            return None
        if CAREER_WORK_CONTEXT_RE.search(t):
            return 0.86, "标题在技术/职场上下文中讨论离职、辞职或工作变动"
    if CAREER_PROGRAMMER_RE.search(t) and CAREER_GENERIC_TITLE_RE.search(t):
        return 0.82, "标题同时出现程序员/工程师身份与职场工作话题"
    if CAREER_PROGRAMMER_RE.search(h[:300]) and CAREER_STRONG_TITLE_RE.search(h[:300]):
        return 0.72, "摘要开头明确讨论程序员职业话题"
    return None


def _rule_recruit_event(t: str, h: str, b: str) -> tuple[float, str] | None:
    industry_news = bool(RECRUIT_INDUSTRY_NEWS_GUARD_RE.search(t))
    direct_hire = bool(RECRUIT_DIRECT_RE.search(t))
    if RECRUIT_RE.search(t):
        if industry_news and not direct_hire:
            return None
        return 0.95, "标题命中招聘/内推/校招/社招等招募关键词"
    event_match = EVENT_TITLE_RE.search(t)
    if event_match and RECRUIT_EVENT_SIGNAL_RE.search(t + "\n" + h[:500]):
        return 0.82, "标题为招聘/宣讲/直播活动，且含报名、招聘、简历或岗位等转化信号"
    digest_job_post = bool(
        RECRUIT_DIRECT_RE.search(h[:300])
        or re.search(
            r"(?:招聘|急招|诚聘)[^。\n]{0,30}(?:岗位|职位|HC|工程师|开发|经理|主管|实习生?)",
            h[:260],
            re.I,
        )
    )
    if digest_job_post and not (industry_news and not direct_hire):
        return 0.72, "摘要前部包含明确招聘岗位信息"
    return None


def _rule_course(t: str, h: str, b: str) -> tuple[float, str] | None:
    if COURSE_EXCLUDE_RE.search(t) and not COMMERCIAL_CUE_RE.search(h):
        return None
    if COURSE_CONFERENCE_GUARD_RE.search(t) and not COMMERCIAL_CUE_RE.search(t + "\n" + h[:500]):
        return None
    if COURSE_FREE_SUMMARY_RE.search(t) and not COMMERCIAL_CUE_RE.search(t + "\n" + h[:500]):
        return None
    if (
        COURSE_FREE_CONTENT_GUARD_RE.search(t)
        and not COURSE_PAID_CUE_RE.search(t + "\n" + h[:500])
        and not COURSE_LEAD_MAGNET_RE.search(t + "\n" + h[:500])
    ):
        return None
    if (
        COURSE_PLANET_PROJECT_GUARD_RE.search(t)
        and not COURSE_REAL_SALES_INTENT_RE.search(t + "\n" + h[:220])
    ):
        return None
    if COURSE_STRONG_TITLE_RE.search(t):
        return 0.9, "标题命中卖课/付费专栏/课程优惠/训练营转化等强销售信号"
    if COURSE_WEAK_TITLE_RE.search(t) and COMMERCIAL_CUE_RE.search(t + "\n" + h[:500]):
        return 0.78, "标题含课程/训练营，标题或摘要含报名、优惠、扫码、领取等销售线索"
    if COURSE_DIGEST_SALES_RE.search(h[:320]):
        return 0.7, "摘要前部出现课程售卖与转化线索"
    return None


def _rule_ad(t: str, h: str, b: str) -> tuple[float, str] | None:
    if AD_TECH_TITLE_RE.search(t) and not AD_PROMO_DIGEST_RE.search(h[:500]):
        return None
    if AD_PROMO_TITLE_RE.search(t):
        commerce_context = t + "\n" + h[:300]
        if AD_CONTENT_METAPHOR_GUARD_RE.search(t) and not AD_REAL_PURCHASE_CUE_RE.search(commerce_context):
            return None
        if (
            AD_TOOL_TUTORIAL_GUARD_RE.search(t)
            and re.search(r"(带货视频|带货短剧|直播带货|短视频带货)", t)
            and not AD_REAL_PURCHASE_CUE_RE.search(commerce_context)
        ):
            return None
        return 0.9, "标题命中广告/带货/优惠/商务合作等强推广信号"
    if AD_GENERIC_TITLE_RE.search(t) and AD_PROMO_DIGEST_RE.search(h[:500]):
        return 0.76, "标题含广告/促销词，摘要有明确购买或商务转化线索"
    if AD_PROMO_DIGEST_RE.search(h[:260]) and not (
        AD_TECH_IMPLEMENTATION_GUARD_RE.search(t) and not AD_GENERIC_TITLE_RE.search(t)
    ):
        return 0.72, "摘要前部包含明确商业推广/购买/合作信号"
    return None


def _rule_algorithm(t: str, h: str, b: str) -> tuple[float, str] | None:
    if ALGO_EXCLUDE_RE.search(t) and not ALGO_PRINCIPLE_CUE_RE.search(t):
        return None
    if ALGO_STRONG_TITLE_RE.search(t):
        return 0.9, "标题命中数据结构、复杂度、经典算法或算法原理讲解"
    return None


BUILTIN_RULES = {
    "java": _rule_java,
    "cpp": _rule_cpp,
    "ruby": _rule_ruby,
    "postgresql": _rule_postgresql,
    "kubernetes": _rule_k8s,
    "photo_video": _rule_photo,
    "travel_outdoor": _rule_travel,
    "life_emotion": _rule_life,
    "career_talk": _rule_career,
    "recruit_event": _rule_recruit_event,
    "course_selling": _rule_course,
    "ad_promo": _rule_ad,
    "algorithm_principle": _rule_algorithm,
}


def _split_keywords(value: str | None) -> list[str]:
    if not value:
        return []
    parts = re.split(r"[\n,，;；、]+", value)
    return [p.strip().lower() for p in parts if p.strip()]


def _custom_label_match(label: dict[str, Any], t: str, h: str, b: str) -> tuple[float, str] | None:
    reasons: list[str] = []
    for word in _split_keywords(label.get("title_keywords")):
        if word in t:
            reasons.append("标题关键词:" + word)
            break
    for word in _split_keywords(label.get("body_keywords")):
        if word in b:
            reasons.append("正文关键词:" + word)
            break
    for pattern_text in (label.get("regex_patterns") or "").splitlines():
        pattern_text = pattern_text.strip()
        if not pattern_text:
            continue
        try:
            if re.search(pattern_text, "\n".join([t, h]), re.I | re.S):
                reasons.append("正则:" + pattern_text[:40])
                break
        except re.error:
            continue
    if reasons:
        return 0.72, "；".join(reasons[:3])
    return None


def classify_article(article: dict[str, Any], labels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """返回文章命中的标签（含未分类兜底）。"""
    # 采集表的 title 偶发被长摘要/页脚样板污染；规则只使用首行/前 160 字，
    # 完整标题仍保留在数据库和 CSV 中供审计。
    raw_title = str(article.get("title") or "")
    first_line = re.split(r"[\r\n]+", raw_title, maxsplit=1)[0]
    title = clean_text(first_line, 160).lower()
    digest = clean_text(article.get("digest"), 800).lower()
    content = clean_text(article.get("content_text"), 3000).lower()
    head = digest[:500]
    body = "\n".join([title, digest, content[:1000]])

    labels_by_code = {l.get("code"): l for l in labels if l.get("code")}
    labels_by_id = {l["id"]: l for l in labels}
    matches: dict[int, dict[str, Any]] = {}

    def add(label: dict[str, Any], confidence: float, reason: str, source: str = "auto") -> None:
        matches[label["id"]] = {
            "label_id": label["id"],
            "code": label.get("code"),
            "name": label["name"],
            "color": label.get("color"),
            "auto_read": int(label.get("auto_read") or 0),
            "source": source,
            "confidence": round(float(confidence), 3),
            "reason": reason[:1000],
        }

    for code, rule in BUILTIN_RULES.items():
        label = labels_by_code.get(code)
        if not label:
            continue
        result = rule(title, head, body)
        if result:
            confidence, reason = result
            add(label, confidence, reason)
        custom = _custom_label_match(label, title, head, body)
        if custom and label["id"] not in matches:
            confidence, reason = custom
            add(label, confidence, reason)

    for label in labels:
        if label.get("code") in BUILTIN_RULES or label.get("code") == "uncategorized":
            continue
        custom = _custom_label_match(label, title, head, body)
        if custom:
            confidence, reason = custom
            add(label, confidence, reason)

    if not matches:
        uncategorized = labels_by_code.get("uncategorized")
        if uncategorized:
            add(uncategorized, 0.5, "未命中任何内置或自定义规则")

    return [matches[label_id] for label_id in sorted(matches, key=lambda x: labels_by_id[x].get("sort_order", 100))]


# ---------------------------------------------------------------------------
# Schema 与标签 CRUD
# ---------------------------------------------------------------------------

class LabelError(ValueError):
    """标签配置或操作参数错误。"""


def _migrate_schema(cursor) -> None:
    """兼容旧库：扩展 article_label.source 枚举。"""
    cursor.execute(
        """
        SELECT COLUMN_TYPE
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'article_label'
          AND COLUMN_NAME = 'source'
        """
    )
    row = cursor.fetchone()
    column_type = str((row or {}).get("COLUMN_TYPE") or "")
    if column_type and "'llm'" not in column_type:
        cursor.execute(
            "ALTER TABLE article_label "
            "MODIFY source ENUM('auto','manual','llm','rule_fallback') "
            "NOT NULL DEFAULT 'auto'"
        )


def ensure_schema() -> None:
    with mysql() as cur:
        for statement in LABEL_SCHEMA_STATEMENTS:
            cur.execute(statement)
        _migrate_schema(cur)
        cur.execute("SELECT meta_value FROM app_meta WHERE meta_key=%s", (SEED_VERSION,))
        if cur.fetchone():
            return
        for code, name, color, desc, auto_read, sort_order in SEED_LABELS:
            cur.execute(
                """
                INSERT IGNORE INTO label
                    (code, name, color, description, auto_read, is_system, sort_order)
                VALUES (%s, %s, %s, %s, %s, 1, %s)
                """,
                (code, name, color, desc, auto_read, sort_order),
            )
        cur.execute(
            "INSERT INTO app_meta(meta_key, meta_value) VALUES(%s, %s) "
            "ON DUPLICATE KEY UPDATE meta_value=VALUES(meta_value)",
            (SEED_VERSION, datetime.now().isoformat(timespec="seconds")),
        )


def list_labels(cursor, with_counts: bool = False) -> list[dict[str, Any]]:
    if with_counts:
        cursor.execute(
            """
            SELECT l.*, COUNT(al.article_id) AS article_count
            FROM label l
            LEFT JOIN article_label al ON al.label_id = l.id
            GROUP BY l.id
            ORDER BY l.sort_order, l.id
            """
        )
    else:
        cursor.execute("SELECT * FROM label ORDER BY sort_order, id")
    return [dict(row) for row in cursor.fetchall()]


def get_label(cursor, label_id: int) -> dict[str, Any] | None:
    cursor.execute("SELECT * FROM label WHERE id=%s", (label_id,))
    row = cursor.fetchone()
    return dict(row) if row else None


def ensure_label_codes(
    cursor,
    codes: list[str] | set[str],
    *,
    default_auto_read: int = 0,
    default_is_system: int = 0,
    default_sort_order: int = 200,
) -> list[dict[str, Any]]:
    """确保给定 code 在 label 表中存在，不存在就以默认值自动创建。

    返回本次（含已有）命中的完整 label rows，按 sort_order, id 排序，
    供上层调用者直接替换 labels_by_code / labels 缓存。
    """
    codes = {str(c).strip() for c in (codes or []) if str(c).strip()}
    if not codes:
        return []
    placeholders = ",".join(["%s"] * len(codes))
    cursor.execute(
        f"SELECT id, code FROM label WHERE code IN ({placeholders})",
        list(codes),
    )
    existing = {str(r["code"]): r["id"] for r in cursor.fetchall()}
    missing = sorted(codes - set(existing.keys()))
    if missing:
        print(f"[labels] 自动创建 {len(missing)} 个新 label: {missing}")
        for code in missing:
            cursor.execute(
                """
                INSERT INTO label
                    (code, name, color, description,
                     auto_read, is_system, sort_order)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE code = code
                """,
                (
                    code,
                    code,
                    "#6B7280",
                    f"AI 自动发现的新标签：{code}",
                    int(default_auto_read),
                    int(default_is_system),
                    int(default_sort_order),
                ),
            )
    cursor.execute(
        f"SELECT * FROM label WHERE code IN ({placeholders}) ORDER BY sort_order, id",
        list(codes),
    )
    return [dict(r) for r in cursor.fetchall()]


def _refresh_labels(
    cursor,
    labels: list[dict[str, Any]],
    extra: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """把 extra 里的新 label 合并回已有 labels 列表，按 sort_order, id 排序。

    相同 code 的条目后写覆盖先写（新 id 优先），保证 run_backfill 循环
    在每次 ensure 后拿到的是最新快照。
    """
    merged: dict[str, dict[str, Any]] = {}
    for row in labels + extra:
        code = str(row.get("code") or "")
        if code:
            merged[code] = dict(row)
    return sorted(
        merged.values(),
        key=lambda r: (int(r.get("sort_order") or 100), int(r.get("id") or 0)),
    )


def validate_regex_patterns(value: str | None) -> None:
    for line in (value or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            re.compile(line, re.I | re.S)
        except re.error as exc:
            raise LabelError(f"正则表达式无效：{line}（{exc}）") from exc


def _validate_payload(data: dict[str, Any], partial: bool = False) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    if "name" in data or not partial:
        name = str(data.get("name") or "").strip()
        if not name:
            raise LabelError("标签名称不能为空")
        if len(name) > 64:
            raise LabelError("标签名称不能超过 64 个字符")
        clean["name"] = name
    for field, max_len in (("color", 16), ("description", 512), ("title_keywords", 2000),
                          ("body_keywords", 4000), ("regex_patterns", 4000)):
        if field in data:
            value = data.get(field)
            if value is None:
                value = ""
            value = str(value).strip()
            if len(value) > max_len:
                raise LabelError(f"{field} 长度超过 {max_len}")
            clean[field] = value
    if "color" in clean and not re.fullmatch(r"#[0-9a-fA-F]{6}", clean["color"]):
        raise LabelError("颜色必须是 #RRGGBB 格式")
    if "auto_read" in data:
        clean["auto_read"] = 1 if data.get("auto_read") in (True, 1, "1", "true", "on") else 0
    if "sort_order" in data and data.get("sort_order") not in (None, ""):
        try:
            clean["sort_order"] = int(data.get("sort_order"))
        except (TypeError, ValueError) as exc:
            raise LabelError("排序值必须是整数") from exc
    if "regex_patterns" in clean:
        validate_regex_patterns(clean["regex_patterns"])
    return clean


def create_label(cursor, data: dict[str, Any]) -> dict[str, Any]:
    payload = _validate_payload(data)
    try:
        cursor.execute(
            """
            INSERT INTO label
                (name, color, description, title_keywords, body_keywords,
                 regex_patterns, auto_read, is_system, sort_order)
            VALUES (%(name)s, %(color)s, %(description)s, %(title_keywords)s,
                    %(body_keywords)s, %(regex_patterns)s, %(auto_read)s, 0, %(sort_order)s)
            """,
            {
                "name": payload["name"],
                "color": payload.get("color", "#1E9FFF"),
                "description": payload.get("description", ""),
                "title_keywords": payload.get("title_keywords", ""),
                "body_keywords": payload.get("body_keywords", ""),
                "regex_patterns": payload.get("regex_patterns", ""),
                "auto_read": payload.get("auto_read", 0),
                "sort_order": payload.get("sort_order", 100),
            },
        )
    except Exception as exc:
        if "uk_label_name" in str(exc):
            raise LabelError("标签名称已存在") from exc
        raise
    label = get_label(cursor, cursor.lastrowid)
    if not label:
        raise LabelError("标签创建后查询失败")
    return label


def update_label(cursor, label_id: int, data: dict[str, Any]) -> dict[str, Any]:
    label = get_label(cursor, label_id)
    if not label:
        raise LabelError("标签不存在")
    payload = _validate_payload(data, partial=True)
    if not payload:
        return label
    fields = ", ".join(f"{k}=%({k})s" for k in payload)
    params = dict(payload)
    params["id"] = label_id
    try:
        cursor.execute(f"UPDATE label SET {fields} WHERE id=%(id)s", params)
    except Exception as exc:
        if "uk_label_name" in str(exc):
            raise LabelError("标签名称已存在") from exc
        raise
    return get_label(cursor, label_id) or label


def delete_label(cursor, label_id: int) -> None:
    if not get_label(cursor, label_id):
        raise LabelError("标签不存在")
    cursor.execute("DELETE FROM article_label WHERE label_id=%s", (label_id,))
    cursor.execute("DELETE FROM article_label_override WHERE label_id=%s", (label_id,))
    cursor.execute("DELETE FROM label WHERE id=%s", (label_id,))


# ---------------------------------------------------------------------------
# 文章标签查询、手工覆盖与自动编排
# ---------------------------------------------------------------------------

ARTICLE_FIELDS = (
    "id, account_name, title, create_time, link, digest, content_text, "
    "read_status, read_source, favorite"
)


def get_articles_by_ids(cursor, article_ids: Iterable[int]) -> list[dict[str, Any]]:
    ids = [int(x) for x in article_ids]
    if not ids:
        return []
    placeholders = ",".join(["%s"] * len(ids))
    cursor.execute(
        f"SELECT {ARTICLE_FIELDS} FROM article_info WHERE id IN ({placeholders})",
        ids,
    )
    return [dict(row) for row in cursor.fetchall()]


def labels_for_articles(cursor, article_ids: Iterable[int]) -> dict[int, list[dict[str, Any]]]:
    ids = [int(x) for x in article_ids]
    result: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if not ids:
        return dict(result)
    placeholders = ",".join(["%s"] * len(ids))
    cursor.execute(
        f"""
        SELECT al.article_id, al.source, al.confidence, al.reason,
               l.id AS label_id, l.code, l.name, l.color, l.auto_read
        FROM article_label al
        INNER JOIN label l ON l.id = al.label_id
        WHERE al.article_id IN ({placeholders})
        ORDER BY l.sort_order, l.id
        """,
        ids,
    )
    for row in cursor.fetchall():
        item = dict(row)
        item["confidence"] = float(item["confidence"] or 0)
        result[item.pop("article_id")].append(item)
    return dict(result)


def _load_overrides(cursor, article_ids: list[int]) -> dict[int, dict[int, str]]:
    overrides: dict[int, dict[int, str]] = defaultdict(dict)
    if not article_ids:
        return dict(overrides)
    placeholders = ",".join(["%s"] * len(article_ids))
    cursor.execute(
        f"SELECT article_id, label_id, action FROM article_label_override "
        f"WHERE article_id IN ({placeholders})",
        article_ids,
    )
    for row in cursor.fetchall():
        overrides[int(row["article_id"])][int(row["label_id"])] = row["action"]
    return dict(overrides)


def get_decisions_for_articles(cursor, article_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
    ids = [int(x) for x in article_ids]
    if not ids:
        return {}
    placeholders = ",".join(["%s"] * len(ids))
    cursor.execute(
        f"""
        SELECT * FROM article_label_decision
        WHERE article_id IN ({placeholders})
        """,
        ids,
    )
    result: dict[int, dict[str, Any]] = {}
    for row in cursor.fetchall():
        item = dict(row)
        item["confidence"] = float(item.get("confidence") or 0)
        for key in ("rule_codes", "llm_codes", "final_codes"):
            try:
                item[key] = json.loads(item.get(key) or "[]")
            except (TypeError, json.JSONDecodeError):
                item[key] = []
        try:
            item["usage"] = json.loads(item.get("tokens_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            item["usage"] = {}
        result[int(item["article_id"])] = item
    return result


def get_cached_llm_decisions(
    cursor,
    article_ids: Iterable[int],
    model: str,
    prompt_version: str,
) -> dict[int, dict[str, Any]]:
    """读取可复用的成功决策；模型或 prompt 版本变化后自动重算。"""
    decisions = get_decisions_for_articles(cursor, article_ids)
    return {
        aid: d for aid, d in decisions.items()
        if d.get("status") == "llm_confirmed"
        and d.get("model") == model
        and d.get("prompt_version") == prompt_version
    }


def upsert_article_decision(cursor, decision: dict[str, Any], batch_id: str = "") -> None:
    if not decision or decision.get("article_id") is None:
        return
    rule_codes = decision.get("rule_codes")
    final_codes = decision.get("final_codes")
    llm_codes = decision.get("llm_codes")
    if not isinstance(rule_codes, str):
        rule_codes = json.dumps(rule_codes or [], ensure_ascii=False)
    if not isinstance(final_codes, str):
        final_codes = json.dumps(final_codes or [], ensure_ascii=False)
    if not isinstance(llm_codes, str):
        llm_codes = json.dumps(llm_codes or [], ensure_ascii=False)
    tokens = decision.get("usage") or decision.get("tokens") or {}
    cursor.execute(
        """
        INSERT INTO article_label_decision (
            article_id, provider, model, prompt_version, status,
            rule_codes, llm_codes, final_codes,
            llm_auto_read, final_auto_read, confidence,
            topic, reason, error, tokens_json, latency_ms, batch_id
        ) VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s,
            %s, %s, %s,
            %s, %s, %s, %s, %s, %s
        )
        ON DUPLICATE KEY UPDATE
            provider=VALUES(provider),
            model=VALUES(model),
            prompt_version=VALUES(prompt_version),
            status=VALUES(status),
            rule_codes=VALUES(rule_codes),
            llm_codes=VALUES(llm_codes),
            final_codes=VALUES(final_codes),
            llm_auto_read=VALUES(llm_auto_read),
            final_auto_read=VALUES(final_auto_read),
            confidence=VALUES(confidence),
            topic=VALUES(topic),
            reason=VALUES(reason),
            error=VALUES(error),
            tokens_json=VALUES(tokens_json),
            latency_ms=VALUES(latency_ms),
            batch_id=VALUES(batch_id)
        """,
        (
            int(decision["article_id"]),
            str(decision.get("provider") or "")[:32],
            str(decision.get("model") or "")[:128],
            str(decision.get("prompt_version") or "")[:32],
            str(decision.get("status") or "pending_llm")[:32],
            rule_codes,
            llm_codes,
            final_codes,
            1 if decision.get("llm_auto_read") else 0,
            1 if decision.get("final_auto_read") else 0,
            float(decision.get("confidence") or 0),
            str(decision.get("topic") or "")[:512],
            str(decision.get("reason") or "")[:1024],
            str(decision.get("error") or "")[:512],
            json.dumps(tokens, ensure_ascii=False)[:10000],
            int(decision.get("latency_ms") or 0),
            str(batch_id or decision.get("batch_id") or "")[:40],
        ),
    )


def mark_decisions_pending(cursor, article_ids: Iterable[int], batch_id: str = "crawl_auto") -> None:
    """采集入库后先由规则打标，同时登记等待本地大模型终审的决策行。"""
    from sub.llm_labeler import PROMPT_VERSION, resolve_config

    ids = [int(x) for x in article_ids]
    if not ids:
        return
    cfg = resolve_config()
    for aid in ids:
        upsert_article_decision(
            cursor,
            {
                "article_id": aid,
                "provider": cfg["provider"],
                "model": cfg["model"],
                "prompt_version": PROMPT_VERSION,
                "status": "pending_llm",
                "rule_codes": [],
                "llm_codes": [],
                "final_codes": [],
            },
            batch_id=batch_id,
        )


def plan_articles(
    cursor,
    articles: list[dict[str, Any]],
    labels: list[dict[str, Any]],
    protect_favorites: bool = True,
    decisions: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if not articles:
        return []
    ids = [int(a["id"]) for a in articles]
    overrides = _load_overrides(cursor, ids)
    existing = labels_for_articles(cursor, ids)
    labels_by_id = {int(l["id"]): l for l in labels}
    labels_by_code = {str(l.get("code")): l for l in labels if l.get("code")}
    plans: list[dict[str, Any]] = []

    for article in articles:
        aid = int(article["id"])
        rule_matches = classify_article(article, labels)
        rule_codes = [m.get("code") for m in rule_matches if m.get("code")]
        decision = dict(decisions[aid]) if decisions and aid in decisions else None
        if decision is not None:
            decision["rule_codes"] = rule_codes

        auto_matches = rule_matches
        llm_approval = True
        uncertain_rule_fallback = False
        if decision is not None and decision.get("status") in ("llm_ok", "llm_confirmed"):
            ai_codes = [str(code) for code in (decision.get("llm_codes") or []) if str(code)]
            rule_auto_matches = [
                match for match in rule_matches
                if int(match.get("auto_read") or 0) == 1
            ]
            # 用户口径（2026-12-18）：AI 只给出 uncategorized，且规则原本命中了
            # 可自动已读标签时，把它视为“未能给出正向分类/证据不足”，保留规则兜底，
            # 避免小模型把明确的规则候选一律改判未分类后导致通知显示“AI 确认”但 0 已读。
            if ai_codes == ["uncategorized"] and rule_auto_matches:
                uncertain_rule_fallback = True
                decision["status"] = "fallback_uncertain_uncategorized"
                decision["final_codes"] = rule_codes
                decision["final_auto_read"] = True
                fallback_prefix = "AI 未明确确认分类，按规则兜底："
                for match in rule_matches:
                    match["source"] = "rule_fallback"
                    reason = str(match.get("reason") or "")
                    if not reason.startswith(fallback_prefix):
                        match["reason"] = fallback_prefix + reason

        if decision is not None and not uncertain_rule_fallback:
            if decision.get("status") in ("llm_ok", "llm_confirmed"):
                llm_matches: list[dict[str, Any]] = []
                for code in decision.get("llm_codes") or []:
                    label = labels_by_code.get(str(code))
                    if not label:
                        continue
                    topic = str(decision.get("topic") or "").strip()
                    reason = str(decision.get("reason") or "").strip()
                    ai_reason = "AI 终审"
                    if topic:
                        ai_reason += f"：{topic}"
                    if reason:
                        ai_reason += f"；{reason}"
                    llm_matches.append({
                        "label_id": int(label["id"]),
                        "code": label.get("code"),
                        "name": label["name"],
                        "color": label.get("color"),
                        "auto_read": int(label.get("auto_read") or 0),
                        "source": "llm",
                        "confidence": float(decision.get("confidence") or 0.6),
                        "reason": ai_reason[:1000],
                    })
                if llm_matches:
                    auto_matches = llm_matches
                    decision["status"] = "llm_confirmed"
                    decision["final_codes"] = [m["code"] for m in llm_matches]
                    has_auto_read_label = any(
                        int(m.get("auto_read") or 0) == 1 for m in llm_matches
                    )
                    # 用户口径（2026-12）：标签自身的 auto_read 配置即已读意图；
                    # 能进入该分支说明决策已是 llm_ok/llm_confirmed，标签合法且
                    # 置信度达标。模型额外输出的 auto_read 布尔仅保留为审计字段
                    # （llm_auto_read），不再能否决自动已读——避免小模型分类正确
                    # 却把 auto_read 误判为 false，造成“标签已写但文章仍未读”。
                    llm_approval = True
                    decision["final_auto_read"] = bool(has_auto_read_label)
                else:
                    decision["status"] = "fallback_invalid_codes"
                    decision["final_codes"] = rule_codes
                    decision["final_auto_read"] = any(
                        int(m.get("auto_read") or 0) == 1 for m in rule_matches
                    )
                    for match in rule_matches:
                        match["source"] = "rule_fallback"
                        match["reason"] = "AI 标签非法，规则兜底：" + str(match.get("reason") or "")
            else:
                incoming_status = str(decision.get("status") or "failed")
                if incoming_status in ("empty_codes", "invalid_codes"):
                    decision["status"] = "fallback_invalid_codes"
                    prefix = "AI 标签无效，规则兜底："
                elif incoming_status == "low_confidence":
                    decision["status"] = "fallback_low_confidence"
                    prefix = "AI 置信度不足，规则兜底："
                else:
                    decision["status"] = "fallback_llm_failed"
                    prefix = "AI 不可用，规则兜底："
                decision["final_codes"] = rule_codes
                decision["final_auto_read"] = any(
                    int(m.get("auto_read") or 0) == 1 for m in rule_matches
                )
                for match in rule_matches:
                    match["source"] = "rule_fallback"
                    if not str(match.get("reason") or "").startswith(prefix):
                        match["reason"] = prefix + str(match.get("reason") or "")

        auto_by_id = {int(m["label_id"]): m for m in auto_matches}
        article_overrides = overrides.get(aid, {})
        removed = {lid for lid, action in article_overrides.items() if action == "removed"}
        added = {lid for lid, action in article_overrides.items() if action == "added"}
        existing_manual = {
            int(x["label_id"]) for x in existing.get(aid, []) if x.get("source") == "manual"
        }

        final_ids: list[int] = []
        sources: dict[int, str] = {}
        reasons: dict[int, str] = {}
        confidences: dict[int, float] = {}

        for lid, match in auto_by_id.items():
            if lid in removed or lid not in labels_by_id:
                continue
            final_ids.append(lid)
            sources[lid] = str(match.get("source") or "auto")
            reasons[lid] = match.get("reason", "")
            confidences[lid] = float(match.get("confidence") or 0.7)

        manual_ids = (existing_manual | added) - removed
        for lid in sorted(manual_ids):
            if lid not in labels_by_id or lid in final_ids:
                if lid in final_ids:
                    sources[lid] = "manual"
                continue
            final_ids.append(lid)
            sources[lid] = "manual"
            reasons[lid] = "手工添加标签"
            confidences[lid] = 1.0

        final_labels = []
        auto_read_hit = False
        for lid in final_ids:
            label = labels_by_id[lid]
            if int(label.get("auto_read") or 0) == 1:
                auto_read_hit = True
            final_labels.append({
                "label_id": lid,
                "code": label.get("code"),
                "name": label["name"],
                "color": label.get("color"),
                "auto_read": int(label.get("auto_read") or 0),
                "source": sources.get(lid, "auto"),
                "confidence": confidences.get(lid, 0.7),
                "reason": reasons.get(lid, ""),
            })

        if decision is not None:
            # 覆盖手工 removed/added 之后的真实最终标签，供审计表和 CSV 使用。
            decision["final_codes"] = [x.get("code") for x in final_labels if x.get("code")]

        favorite = int(article.get("favorite") or 0)
        read_status = int(article.get("read_status") or 0)
        skip_favorite = bool(protect_favorites and favorite == 1 and auto_read_hit and read_status == 0)
        read_will_mark = bool(
            read_status == 0 and auto_read_hit and not skip_favorite and llm_approval
        )
        if decision is not None:
            decision["final_auto_read"] = bool(read_will_mark or decision.get("final_auto_read"))

        plans.append({
            "article": article,
            "labels": final_labels,
            "rule_matches": rule_matches,
            "decision": decision,
            "llm_approval": llm_approval,
            "auto_matches": [m for m in auto_matches if int(m["label_id"]) not in removed],
            "read_will_mark": read_will_mark,
            "skip_favorite": skip_favorite,
        })
    return plans


def apply_plans(cursor, plans: list[dict[str, Any]], batch_id: str) -> list[int]:
    marked_ids: list[int] = []
    for plan in plans:
        article = plan["article"]
        aid = int(article["id"])
        label_ids = [int(x["label_id"]) for x in plan["labels"]]
        if label_ids:
            placeholders = ",".join(["%s"] * len(label_ids))
            cursor.execute(
                f"DELETE FROM article_label WHERE article_id=%s AND label_id NOT IN ({placeholders})",
                [aid] + label_ids,
            )
        else:
            cursor.execute("DELETE FROM article_label WHERE article_id=%s", (aid,))

        for item in plan["labels"]:
            cursor.execute(
                """
                INSERT INTO article_label
                    (article_id, label_id, source, confidence, reason, batch_id)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    source=VALUES(source),
                    confidence=VALUES(confidence),
                    reason=VALUES(reason),
                    batch_id=VALUES(batch_id)
                """,
                (
                    aid,
                    int(item["label_id"]),
                    item.get("source", "auto"),
                    float(item.get("confidence") or 0.7),
                    item.get("reason", "")[:1000],
                    batch_id,
                ),
            )

    read_ids = [int(p["article"]["id"]) for p in plans if p.get("read_will_mark")]
    if read_ids:
        placeholders = ",".join(["%s"] * len(read_ids))
        cursor.execute(
            f"UPDATE article_info SET read_status=1, read_source=2 "
            f"WHERE id IN ({placeholders}) AND read_status=0",
            read_ids,
        )
        marked_ids = read_ids
    return marked_ids


def add_article_label(cursor, article_id: int, label_id: int | None = None,
                      name: str | None = None) -> dict[str, Any]:
    article = get_articles_by_ids(cursor, [article_id])
    if not article:
        raise LabelError("文章不存在")
    if label_id is None:
        name = str(name or "").strip()
        if not name:
            raise LabelError("缺少标签 ID 或新标签名称")
        existing = cursor.execute("SELECT id FROM label WHERE name=%s", (name,))
        row = cursor.fetchone()
        if row:
            label_id = int(row["id"])
        else:
            label = create_label(cursor, {"name": name, "auto_read": 0})
            label_id = int(label["id"])
    label = get_label(cursor, int(label_id))
    if not label:
        raise LabelError("标签不存在")
    cursor.execute(
        """
        INSERT INTO article_label(article_id, label_id, source, confidence, reason, batch_id)
        VALUES (%s, %s, 'manual', 1.0, '手工添加标签', 'manual')
        ON DUPLICATE KEY UPDATE source='manual', confidence=1.0,
            reason='手工添加标签', batch_id='manual'
        """,
        (article_id, label_id),
    )
    cursor.execute(
        """
        INSERT INTO article_label_override(article_id, label_id, action)
        VALUES (%s, %s, 'added')
        ON DUPLICATE KEY UPDATE action='added'
        """,
        (article_id, label_id),
    )
    return labels_for_articles(cursor, [article_id]).get(int(article_id), [])[0]


def remove_article_label(cursor, article_id: int, label_id: int) -> None:
    if not get_label(cursor, label_id):
        raise LabelError("标签不存在")
    cursor.execute(
        "DELETE FROM article_label WHERE article_id=%s AND label_id=%s",
        (article_id, label_id),
    )
    cursor.execute(
        """
        INSERT INTO article_label_override(article_id, label_id, action)
        VALUES (%s, %s, 'removed')
        ON DUPLICATE KEY UPDATE action='removed'
        """,
        (article_id, label_id),
    )


def reclassify_article_ids(cursor, article_ids: list[int], batch_id: str = "manual",
                           protect_favorites: bool = True, use_llm: bool = False,
                           llm_config: dict[str, Any] | None = None) -> dict[str, Any]:
    articles = get_articles_by_ids(cursor, article_ids)
    labels = list_labels(cursor)
    decisions = None
    llm_cfg = None
    if use_llm and articles:
        from sub import llm_labeler

        llm_cfg = llm_labeler.resolve_config(llm_config)
        rule_suggestions: dict[int, dict[str, Any]] = {}
        for article in articles:
            matches = classify_article(article, labels)
            rule_suggestions[int(article["id"])] = {
                "codes": [str(m.get("code")) for m in matches if m.get("code")],
                "reasons": [str(m.get("reason") or "") for m in matches if m.get("reason")],
            }
        decisions = llm_labeler.classify_articles(
            articles,
            labels,
            llm_cfg,
            rule_suggestions=rule_suggestions,
        )
    plans = plan_articles(
        cursor,
        articles,
        labels,
        protect_favorites=protect_favorites,
        decisions=decisions,
    )
    if use_llm:
        for plan in plans:
            decision = plan.get("decision")
            if decision:
                upsert_article_decision(cursor, decision, batch_id=batch_id)
    marked = apply_plans(cursor, plans, batch_id)
    return {"plans": plans, "marked_ids": marked, "llm_config": llm_cfg}


# ---------------------------------------------------------------------------
# 存量回填 CLI 与审计文件
# ---------------------------------------------------------------------------

CANDIDATE_FIELDS = [
    "批次", "文章ID", "公众号", "标题", "发布时间", "链接", "标签ID", "标签",
    "命中来源", "置信度", "命中原因", "当前已读", "收藏", "是否计划自动已读",
    "AI状态", "AI置信度", "AI主题", "AI理由", "AI模型",
]
MARKED_FIELDS = [
    "批次", "标记时间", "文章ID", "公众号", "标题", "发布时间", "链接",
    "旧阅读状态", "新阅读状态", "收藏", "命中标签", "标记原因", "终审状态",
]
ROLLBACK_FIELDS = [
    "批次", "标记时间", "文章ID", "旧阅读状态", "新阅读状态", "标签IDs", "回滚方式",
]
LABEL_ROW_FIELDS = [
    "批次", "文章ID", "标签ID", "标签", "来源", "置信度", "命中原因", "写入时间",
]
DRY_RUN_FIELDS = [
    "文章ID", "公众号", "标题", "发布时间", "链接", "read_status", "favorite",
    "命中标签", "标签IDs", "是否计划标记已读", "收藏跳过", "命中原因",
    "终审来源", "AI状态", "AI标签", "AI置信度", "AI主题", "AI理由", "AI模型", "耗时ms",
]
DECISION_FIELDS = [
    "批次", "文章ID", "公众号", "标题", "规则标签", "AI标签", "最终标签",
    "AI建议已读", "最终自动已读", "置信度", "AI主题", "判定理由", "状态",
    "Provider", "模型", "Prompt版本", "耗时ms", "错误",
]
SAMPLE_FIELDS = ["标签", "文章ID", "公众号", "标题", "命中原因", "置信度"]


def _new_run_dir(apply: bool, output_dir: str | None) -> Path:
    if output_dir:
        path = Path(output_dir)
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        prefix = "标签批次" if apply else "dry_run_标签规则"
        path = OUT_ROOT / f"{stamp}_{prefix}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _fetch_batch(cursor, last_id: int, batch_size: int, scope: str,
                 only_unlabeled: bool = False) -> list[dict[str, Any]]:
    sql = f"SELECT {ARTICLE_FIELDS} FROM article_info"
    params: list[Any] = []
    if scope == "pending":
        sql += (
            " INNER JOIN article_label_decision d "
            "ON d.article_id = article_info.id "
            "WHERE article_info.id > %s "
            "AND d.status IN ('pending_llm', 'failed')"
        )
    else:
        sql += " WHERE id > %s"
        if scope == "unread":
            sql += " AND read_status=0"
        if only_unlabeled:
            # 全量补标签模式：只取当前没有任何标签关联的文章；
            # 已在先前中断批次中补过标签的文章会自然从结果集消失。
            sql += (
                " AND NOT EXISTS ("
                "SELECT 1 FROM article_label al "
                "WHERE al.article_id = article_info.id)"
            )
    params.append(last_id)
    sql += " ORDER BY id ASC LIMIT %s"
    params.append(int(batch_size))
    cursor.execute(sql, params)
    return [dict(row) for row in cursor.fetchall()]


def _count_scan_total(cursor, scope: str, watermark_start_id: int = 0,
                      only_unlabeled: bool = False) -> int:
    """与 _fetch_batch 的过滤口径保持一致，用于进度分母。"""
    where: list[str] = []
    params: list[Any] = []
    if scope == "unread":
        where.append("read_status=0")
    if watermark_start_id > 0:
        where.append("id > %s")
        params.append(int(watermark_start_id))
    if only_unlabeled:
        where.append(
            "NOT EXISTS (SELECT 1 FROM article_label al "
            "WHERE al.article_id = article_info.id)"
        )
    sql = "SELECT COUNT(*) AS c FROM article_info"
    if where:
        sql += " WHERE " + " AND ".join(where)
    cursor.execute(sql, params)
    return int(cursor.fetchone()["c"])


def _db_counts(cursor) -> dict[str, Any]:
    cursor.execute("SELECT read_status, COUNT(*) AS c FROM article_info GROUP BY read_status")
    read = {str(r["read_status"]): int(r["c"]) for r in cursor.fetchall()}
    cursor.execute("SELECT COUNT(*) AS c FROM article_info")
    total = int(cursor.fetchone()["c"])
    cursor.execute("SELECT COUNT(*) AS c FROM article_info WHERE favorite=1")
    favorites = int(cursor.fetchone()["c"])
    cursor.execute(
        "SELECT COUNT(DISTINCT a.id) AS c FROM article_info a "
        "WHERE EXISTS (SELECT 1 FROM article_label al WHERE al.article_id=a.id)"
    )
    labeled = int(cursor.fetchone()["c"])
    return {"total": total, "read_status": read, "favorites": favorites, "labeled_articles": labeled}


def _open_writer(path: Path, fields: list[str]):
    handle = path.open("w", encoding="utf-8-sig", newline="")
    writer = csv.DictWriter(handle, fieldnames=fields)
    writer.writeheader()
    return handle, writer


def run_backfill(apply: bool = False, scope: str = "all", limit: int | None = None,
                 batch_size: int = 500, output_dir: str | None = None,
                 protect_favorites: bool = True, sample_size: int = 20,
                 use_llm: bool = False, llm_config: dict[str, Any] | None = None,
                 candidate_only: bool = False, force_relabel: bool = False,
                 llm_max_articles: int | None = None,
                 incremental: bool = False,
                 only_unlabeled: bool = False,
                 progress_callback: Any | None = None,
                 cancel_flag: Any | None = None) -> dict[str, Any]:
    """运行标签回填/AI 候选确认。

    cancel_flag: 可选的 threading.Event 或带 is_set() 的对象；每批次开头、
    LLM 调用前、apply_plans 前都会检查；已应用的批次不会回滚。
    """
    ensure_schema()
    llm_cfg = None
    if use_llm:
        from sub import llm_labeler
        llm_cfg = llm_labeler.resolve_config(llm_config)
    run_dir = _new_run_dir(apply, output_dir)
    batch_id = datetime.now().strftime("%Y%m%d%H%M%S") + ("_apply" if apply else "_dry")
    started_at = datetime.now().isoformat(timespec="seconds")

    def emit_progress(**payload: Any) -> None:
        if not progress_callback:
            return
        try:
            progress_callback(payload)
        except Exception:
            pass

    summary: dict[str, Any] = {
        "batch_id": batch_id,
        "mode": "apply" if apply else "dry_run",
        "scope": scope,
        "started_at": started_at,
        "run_dir": str(run_dir),
        "protect_favorites": protect_favorites,
        "candidate_only": candidate_only,
        "llm": llm_labeler.public_config(llm_cfg) if use_llm and llm_cfg else {"enabled": False},
    }

    with mysql() as cursor:
        labels = list_labels(cursor)
        label_by_id = {int(l["id"]): l for l in labels}
        before = _db_counts(cursor)
        summary["before"] = before
        unread_total = int((before.get("read_status") or {}).get("0") or 0)

        # 持久化增量水位：incremental 时从上次完整扫描结束的文章 id 之后
        # 开始 keyset 分页。水位只在整轮自然扫完且无篇数上限时推进。
        watermark_start_id = 0
        watermark_previous: dict[str, Any] = {}
        if incremental and scope == "unread":
            from sub import runtime_state

            watermark_previous = runtime_state.read_ai_watermark()
            try:
                watermark_start_id = int(watermark_previous.get("last_id") or 0)
            except (TypeError, ValueError):
                watermark_start_id = 0
        scan_total = _count_scan_total(
            cursor,
            scope,
            watermark_start_id=watermark_start_id,
            only_unlabeled=only_unlabeled,
        )

        emit_progress(
            phase="scan",
            scanned=0,
            scan_total=scan_total,
            llm_selected=0,
            batch_done=0,
            batch_total=0,
            incremental=bool(incremental and scope == "unread"),
            only_unlabeled=bool(only_unlabeled),
            watermark_start_id=watermark_start_id,
        )

        handles: list[Any] = []
        candidate_writer = marked_writer = rollback_writer = label_row_writer = None
        dry_writer = sample_writer = decision_writer = None
        paths: dict[str, str] = {}

        if use_llm:
            decision_path = run_dir / "AI决策明细.csv"
            decision_handle, decision_writer = _open_writer(decision_path, DECISION_FIELDS)
            handles.append(decision_handle)
            paths["llm_decisions"] = str(decision_path)

        if apply:
            candidate_path = run_dir / "标签候选.csv"
            marked_path = run_dir / f"实际标记清单_{batch_id}.csv"
            rollback_path = run_dir / f"标记回滚清单_{batch_id}.csv"
            label_rows_path = run_dir / f"标签关联清单_{batch_id}.csv"
            for path, fields, attr in [
                (candidate_path, CANDIDATE_FIELDS, "candidate_writer"),
                (marked_path, MARKED_FIELDS, "marked_writer"),
                (rollback_path, ROLLBACK_FIELDS, "rollback_writer"),
                (label_rows_path, LABEL_ROW_FIELDS, "label_row_writer"),
            ]:
                handle, writer = _open_writer(path, fields)
                handles.append(handle)
                paths[attr] = str(path)
                if attr == "candidate_writer":
                    candidate_writer = writer
                elif attr == "marked_writer":
                    marked_writer = writer
                elif attr == "rollback_writer":
                    rollback_writer = writer
                else:
                    label_row_writer = writer
        else:
            dry_path = run_dir / "dry_run_候选.csv"
            sample_path = run_dir / "dry_run_抽样.csv"
            dry_handle, dry_writer = _open_writer(dry_path, DRY_RUN_FIELDS)
            sample_handle, sample_writer = _open_writer(sample_path, SAMPLE_FIELDS)
            handles.extend([dry_handle, sample_handle])
            paths["dry_run_candidates"] = str(dry_path)
            paths["samples"] = str(sample_path)

        scanned = 0
        llm_selected = 0
        llm_calls = 0
        llm_confirmed = 0
        llm_fallback = 0
        llm_failed = 0
        llm_total_latency_ms = 0
        label_counts: Counter[str] = Counter()
        candidate_articles = 0
        read_will_mark = 0
        favorite_skipped = 0
        sample_pool: dict[str, list[dict[str, Any]]] = defaultdict(list)
        rng = random.Random(20261218)
        last_id = watermark_start_id
        # 只有自然取空/取到尾批才算整轮扫完；limit 或 llm_max_articles
        # 触发的 break 属于被截断，不能推进持久化水位。
        scan_exhausted = False
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        try:
            while True:
                if cancel_flag is not None and cancel_flag.is_set():
                    emit_progress(phase="cancelled", scanned=scanned, llm_selected=llm_selected)
                    summary["cancelled"] = True
                    summary["cancelled_at"] = datetime.now().isoformat(timespec="seconds")
                    break
                if limit is not None and scanned >= limit:
                    break
                current_batch_size = batch_size
                if limit is not None:
                    current_batch_size = min(batch_size, limit - scanned)
                articles = _fetch_batch(
                    cursor, last_id, current_batch_size, scope,
                    only_unlabeled=only_unlabeled,
                )
                if not articles:
                    scan_exhausted = True
                    break
                scanned += len(articles)
                last_id = max(last_id, max(int(a["id"]) for a in articles))
                emit_progress(
                    phase="scan",
                    scanned=scanned,
                    scan_total=scan_total,
                    llm_selected=llm_selected,
                )

                decisions: dict[int, dict[str, Any]] = {}
                selected_articles = articles
                if use_llm:
                    rule_preplans = plan_articles(cursor, articles, labels, protect_favorites)
                    if candidate_only:
                        selected_articles = [
                            p["article"] for p in rule_preplans
                            if any(int(x.get("auto_read") or 0) == 1 for x in p.get("labels", []))
                        ]
                    if llm_max_articles is not None:
                        remaining = max(0, int(llm_max_articles) - llm_selected)
                        selected_articles = selected_articles[:remaining]
                    rule_suggestions = {
                        int(p["article"]["id"]): {
                            "codes": [
                                str(m.get("code")) for m in p.get("rule_matches", [])
                                if m.get("code")
                            ],
                            "reasons": [
                                str(m.get("reason") or "") for m in p.get("rule_matches", [])
                                if m.get("reason")
                            ],
                        }
                        for p in rule_preplans
                    }

                    if selected_articles:
                        selected_ids = [int(a["id"]) for a in selected_articles]
                        if force_relabel:
                            cached: dict[int, dict[str, Any]] = {}
                        else:
                            cached = get_cached_llm_decisions(
                                cursor,
                                selected_ids,
                                str(llm_cfg["model"]),
                                str(llm_cfg["prompt_version"]),
                            )
                        need_articles = [a for a in selected_articles if int(a["id"]) not in cached]
                        if need_articles:
                            if cancel_flag is not None and cancel_flag.is_set():
                                summary["cancelled"] = True
                                summary["cancelled_at"] = datetime.now().isoformat(timespec="seconds")
                                # 跳过本批次 LLM，已缓存的 decisions 仍会走完 apply_plans
                                # 再下一轮 while 开头的检查会彻底退出
                                need_articles = []
                            fresh = llm_labeler.classify_articles(
                                need_articles,
                                labels,
                                llm_cfg,
                                rule_suggestions=rule_suggestions,
                                progress=lambda done, total: emit_progress(
                                    phase="llm",
                                    model=llm_cfg.get("model"),
                                    batch_done=done,
                                    batch_total=total,
                                    llm_selected=llm_selected + done,
                                    scanned=scanned,
                                    scan_total=scan_total,
                                ),
                            )
                            decisions.update(fresh)
                            llm_calls += len(need_articles)
                            emit_progress(
                                phase="db_batch",
                                model=llm_cfg.get("model"),
                                scanned=scanned,
                                scan_total=scan_total,
                                llm_selected=llm_selected + len(selected_articles),
                            )
                        decisions.update(cached)
                        llm_selected += len(selected_articles)
                    else:
                        decisions = {}

                # LLM 可能返回 catalog 里没有的新 code（幻觉/新词类），先 ensure
                # 它们存在，再用刷新后的 labels 去 plan + apply，否则会被静默丢弃。
                if decisions:
                    seen_codes: set[str] = set()
                    for d in decisions.values():
                        for c in (d.get("llm_codes") or []) + (d.get("final_codes") or []):
                            seen_codes.add(str(c).strip())
                    if seen_codes:
                        created = ensure_label_codes(cursor, seen_codes)
                        labels = _refresh_labels(cursor, labels, created)

                plans = plan_articles(
                    cursor,
                    selected_articles if (use_llm and candidate_only) else articles,
                    labels,
                    protect_favorites,
                    decisions=decisions if use_llm else None,
                )

                marked_ids: list[int] = []
                if apply:
                    if cancel_flag is not None and cancel_flag.is_set():
                        summary["cancelled"] = True
                        summary["cancelled_at"] = datetime.now().isoformat(timespec="seconds")
                        break  # 连本批次 apply_plans 都不走，直接退出
                    for plan in plans:
                        if plan.get("decision"):
                            upsert_article_decision(cursor, plan["decision"], batch_id=batch_id)
                    marked_ids = apply_plans(cursor, plans, batch_id)
                marked_set = set(marked_ids)

                for plan in plans:
                    article = plan["article"]
                    aid = int(article["id"])
                    decision = plan.get("decision")
                    if decision:
                        llm_total_latency_ms += int(decision.get("latency_ms") or 0)
                        if decision.get("status") == "llm_confirmed":
                            llm_confirmed += 1
                        elif decision.get("status") == "fallback_llm_failed":
                            llm_failed += 1
                        else:
                            llm_fallback += 1
                    auto_read_labels = [
                        x for x in plan["labels"] if int(x.get("auto_read") or 0) == 1
                    ]
                    for item in plan["labels"]:
                        label_counts[item["name"]] += 1
                        code = item.get("code") or item["name"]
                        sample = {
                            "标签": item["name"],
                            "文章ID": aid,
                            "公众号": article.get("account_name") or "",
                            "标题": article.get("title") or "",
                            "命中原因": item.get("reason") or "",
                            "置信度": item.get("confidence") or "",
                        }
                        pool = sample_pool[code]
                        if len(pool) < sample_size:
                            pool.append(sample)
                        else:
                            idx = rng.randrange(len(pool) + 1)
                            if idx < sample_size:
                                pool[idx] = sample

                    if plan["skip_favorite"]:
                        favorite_skipped += 1
                    if plan["read_will_mark"]:
                        read_will_mark += 1
                    if auto_read_labels:
                        candidate_articles += 1

                    label_names = "|".join(x["name"] for x in auto_read_labels)
                    label_ids = "|".join(str(x["label_id"]) for x in auto_read_labels)
                    reasons = "；".join(
                        f"{x['name']}:{x.get('reason','')}" for x in auto_read_labels
                    )
                    decision_row = decision or {}
                    ai_status = str(decision_row.get("status") or ("rule_only" if not use_llm else ""))
                    ai_codes = "|".join(decision_row.get("llm_codes") or [])
                    final_codes = "|".join(
                        decision_row.get("final_codes")
                        or [x.get("code") for x in plan["labels"] if x.get("code")]
                    )
                    ai_reason = str(decision_row.get("reason") or "")
                    ai_topic = str(decision_row.get("topic") or "")
                    ai_model = str(decision_row.get("model") or (llm_cfg or {}).get("model") or "")

                    if use_llm and decision_writer is not None and decision is not None:
                        decision_writer.writerow({
                            "批次": batch_id,
                            "文章ID": aid,
                            "公众号": article.get("account_name") or "",
                            "标题": article.get("title") or "",
                            "规则标签": "|".join(decision_row.get("rule_codes") or []),
                            "AI标签": ai_codes,
                            "最终标签": final_codes,
                            "AI建议已读": "是" if decision_row.get("llm_auto_read") else "否",
                            "最终自动已读": "是" if plan["read_will_mark"] else "否",
                            "置信度": decision_row.get("confidence") or "",
                            "AI主题": ai_topic,
                            "判定理由": ai_reason,
                            "状态": ai_status,
                            "Provider": decision_row.get("provider") or "",
                            "模型": ai_model,
                            "Prompt版本": decision_row.get("prompt_version") or "",
                            "耗时ms": decision_row.get("latency_ms") or 0,
                            "错误": decision_row.get("error") or "",
                        })

                    if apply:
                        for item in plan["labels"]:
                            label_row_writer.writerow({
                                "批次": batch_id,
                                "文章ID": aid,
                                "标签ID": item["label_id"],
                                "标签": item["name"],
                                "来源": item.get("source", "auto"),
                                "置信度": item.get("confidence", ""),
                                "命中原因": item.get("reason", ""),
                                "写入时间": now_text,
                            })
                        if auto_read_labels:
                            for item in auto_read_labels:
                                candidate_writer.writerow({
                                    "批次": batch_id,
                                    "文章ID": aid,
                                    "公众号": article.get("account_name") or "",
                                    "标题": article.get("title") or "",
                                    "发布时间": article.get("create_time") or "",
                                    "链接": article.get("link") or "",
                                    "标签ID": item["label_id"],
                                    "标签": item["name"],
                                    "命中来源": item.get("source", "auto"),
                                    "置信度": item.get("confidence", ""),
                                    "命中原因": item.get("reason", ""),
                                    "当前已读": article.get("read_status"),
                                    "收藏": article.get("favorite"),
                                    "是否计划自动已读": "是" if plan["read_will_mark"] else (
                                        "收藏跳过" if plan["skip_favorite"] else "否"
                                    ),
                                    "AI状态": ai_status,
                                    "AI置信度": decision_row.get("confidence") or "",
                                    "AI主题": ai_topic,
                                    "AI理由": ai_reason,
                                    "AI模型": ai_model,
                                })
                        if aid in marked_set:
                            marked_writer.writerow({
                                "批次": batch_id,
                                "标记时间": now_text,
                                "文章ID": aid,
                                "公众号": article.get("account_name") or "",
                                "标题": article.get("title") or "",
                                "发布时间": article.get("create_time") or "",
                                "链接": article.get("link") or "",
                                "旧阅读状态": 0,
                                "新阅读状态": 1,
                                "收藏": article.get("favorite"),
                                "命中标签": label_names,
                                "标记原因": reasons,
                                "终审状态": ai_status or "rule_only",
                            })
                            rollback_writer.writerow({
                                "批次": batch_id,
                                "标记时间": now_text,
                                "文章ID": aid,
                                "旧阅读状态": 0,
                                "新阅读状态": 1,
                                "标签IDs": label_ids,
                                "回滚方式": f"按文章ID恢复 read_status=0；删除批次 {batch_id} 的自动标签",
                            })
                    else:
                        if auto_read_labels:
                            dry_writer.writerow({
                                "文章ID": aid,
                                "公众号": article.get("account_name") or "",
                                "标题": article.get("title") or "",
                                "发布时间": article.get("create_time") or "",
                                "链接": article.get("link") or "",
                                "read_status": article.get("read_status"),
                                "favorite": article.get("favorite"),
                                "命中标签": label_names,
                                "标签IDs": label_ids,
                                "是否计划标记已读": "是" if plan["read_will_mark"] else "否",
                                "收藏跳过": "是" if plan["skip_favorite"] else "否",
                                "命中原因": reasons,
                                "终审来源": "AI" if ai_status == "llm_confirmed" else (
                                    "规则兜底" if ai_status.startswith("fallback") else "规则"
                                ),
                                "AI状态": ai_status,
                                "AI标签": ai_codes,
                                "AI置信度": decision_row.get("confidence") or "",
                                "AI主题": ai_topic,
                                "AI理由": ai_reason,
                                "AI模型": ai_model,
                                "耗时ms": decision_row.get("latency_ms") or "",
                            })

                if use_llm and llm_max_articles is not None and llm_selected >= int(llm_max_articles):
                    break
                if len(articles) < current_batch_size:
                    scan_exhausted = True
                    break
        finally:
            for handle in handles:
                handle.close()

        # 整轮自然扫完且没有篇数截断时，才把 keyset 水位推进到本轮见到的
        # 最大文章 id。试点（max_articles=100）、limit、异常/停止都不推进。
        watermark_saved = False
        watermark_payload: dict[str, Any] = {}
        if (
            scan_exhausted
            and apply
            and scope == "unread"
            and limit is None
            and llm_max_articles is None
        ):
            try:
                from sub import runtime_state

                watermark_payload = runtime_state.save_ai_watermark(
                    last_id,
                    scanned=scanned,
                    source="ai_candidate_job",
                    scan_mode=(
                        "label_all_unlabeled" if only_unlabeled
                        else "incremental" if incremental
                        else "full"
                    ),
                )
                watermark_saved = True
            except Exception as exc:
                print(f"[labels] 保存增量水位失败：{exc}", flush=True)

        if not apply:
            # CSV handles were closed by the finally block; append samples now.
            with sample_path.open("a", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=SAMPLE_FIELDS)
                for samples in sample_pool.values():
                    for sample in samples:
                        writer.writerow(sample)

        after = _db_counts(cursor) if apply else before
        summary.update({
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "scanned_articles": scanned,
            "candidate_articles": candidate_articles,
            "candidate_articles_with_auto_read_labels": candidate_articles,
            "read_will_mark": read_will_mark,
            "read_will_or_did_mark": read_will_mark,
            "favorite_skipped": favorite_skipped,
            "label_counts": dict(label_counts),
            "llm_stats": {
                "selected_articles": llm_selected,
                "model_calls_articles": llm_calls,
                "confirmed": llm_confirmed,
                "fallback": llm_fallback,
                "failed": llm_failed,
                "total_latency_ms": llm_total_latency_ms,
            },
            "samples": {code: samples[:sample_size] for code, samples in sample_pool.items()},
            "after": after,
            "files": paths,
            "incremental": bool(incremental and scope == "unread"),
            "only_unlabeled": bool(only_unlabeled),
            "watermark": {
                "saved": watermark_saved,
                "start_id": watermark_start_id,
                "last_id": int(last_id or 0),
                "scan_exhausted": scan_exhausted,
                "record": watermark_payload,
                "previous": watermark_previous,
            },
        })
        summary_path = run_dir / "标签汇总.json"
        summary["summary_path"] = str(summary_path)
        summary["files"]["summary_json"] = str(summary_path)
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return summary


def rollback_read_csv(csv_path: str, delete_batch_labels: bool = False) -> dict[str, Any]:
    """按回滚 CSV 恢复阅读状态；可选删除该批次写入的自动标签关联。

    手工 override 不删除；source='manual' 的标签关联也不会被回滚删除。
    """
    path = Path(csv_path)
    rows: list[dict[str, str]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if row.get("文章ID"):
                rows.append(row)

    restored = 0
    deleted_label_links = 0
    status_groups: dict[int, list[int]] = defaultdict(list)
    label_pairs: list[tuple[int, int, str]] = []
    batch_ids = set()

    for row in rows:
        article_id = int(row["文章ID"])
        try:
            old_status = int(row.get("旧阅读状态") or 0)
        except (TypeError, ValueError):
            old_status = 0
        status_groups[old_status].append(article_id)

        batch_id = (row.get("批次") or "").strip()
        if batch_id:
            batch_ids.add(batch_id)
        if delete_batch_labels and batch_id:
            for raw_label_id in (row.get("标签IDs") or "").split("|"):
                raw_label_id = raw_label_id.strip()
                if raw_label_id.isdigit():
                    label_pairs.append((article_id, int(raw_label_id), batch_id))

    with mysql() as cur:
        for old_status, ids in status_groups.items():
            # 回滚 read_status 时同步清理 read_source：
            # 0 → 0（未读）；1 → 3（无法区分手动/AI/unknown，保守归未知）
            src_val = 0 if old_status == 0 else 3
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                placeholders = ",".join(["%s"] * len(chunk))
                cur.execute(
                    f"UPDATE article_info SET read_status=%s, read_source=%s "
                    f"WHERE id IN ({placeholders}) AND read_status <> %s",
                    [old_status, src_val] + chunk + [old_status],
                )
                restored += cur.rowcount

        if delete_batch_labels:
            for article_id, label_id, batch_id in label_pairs:
                cur.execute(
                    """
                    DELETE FROM article_label
                    WHERE article_id=%s AND label_id=%s
                      AND batch_id=%s
                      AND source IN ('auto', 'llm', 'rule_fallback')
                    """,
                    (article_id, label_id, batch_id),
                )
                deleted_label_links += cur.rowcount

    return {
        "csv": str(path),
        "ids": len(rows),
        "restored_rows": restored,
        "delete_batch_labels": delete_batch_labels,
        "deleted_label_links": deleted_label_links,
        "batch_ids": sorted(batch_ids),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="文章自动标签和存量回填")
    parser.add_argument("--apply", action="store_true", help="正式写入标签和已读状态；默认仅 dry-run")
    parser.add_argument("--scope", choices=["all", "unread", "pending"], default="all")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--output-dir", default=None)
    parser.add_argument("--include-favorites", action="store_true", help="收藏文章也自动标记已读")
    parser.add_argument("--sample-size", type=int, default=20)
    parser.add_argument("--llm", action="store_true", help="调用大模型终审；失败时自动降级为规则建议")
    parser.add_argument("--llm-provider", default=None, choices=["ollama", "deepseek"])
    parser.add_argument("--llm-model", default=None)
    parser.add_argument("--llm-batch-size", type=int, default=None)
    parser.add_argument("--llm-timeout", type=float, default=None)
    parser.add_argument("--llm-min-confidence", type=float, default=None)
    parser.add_argument("--candidate-only", action="store_true",
                        help="只处理规则识别出的自动已读候选；AI 确认后标记已读")
    parser.add_argument("--force-relabel", action="store_true", help="忽略已有 AI 决策缓存，强制重算")
    parser.add_argument("--llm-max-articles", type=int, default=None,
                        help="本次最多调用/处理多少篇候选文章，适合小批量试点")
    parser.add_argument("--rollback-read-csv", default=None, help="按标记/回滚 CSV 恢复旧阅读状态")
    parser.add_argument(
        "--rollback-delete-labels",
        action="store_true",
        help="配合 --rollback-read-csv：删除该批次写入的自动标签关联（不删除手工覆盖）",
    )
    args = parser.parse_args(argv)
    if args.scope == "pending":
        args.llm = True

    if args.rollback_read_csv:
        result = rollback_read_csv(
            args.rollback_read_csv,
            delete_batch_labels=args.rollback_delete_labels,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    llm_overrides = {
        key: value for key, value in {
            "provider": args.llm_provider,
            "model": args.llm_model,
            "batch_size": args.llm_batch_size,
            "timeout": args.llm_timeout,
            "min_confidence": args.llm_min_confidence,
        }.items() if value is not None
    }
    summary = run_backfill(
        apply=args.apply,
        scope=args.scope,
        limit=args.limit,
        batch_size=args.batch_size,
        output_dir=args.output_dir,
        protect_favorites=not args.include_favorites,
        sample_size=args.sample_size,
        use_llm=args.llm,
        llm_config=llm_overrides or None,
        candidate_only=args.candidate_only,
        force_relabel=args.force_relabel,
        llm_max_articles=args.llm_max_articles,
    )
    compact = {k: v for k, v in summary.items() if k != "samples"}
    print(json.dumps(compact, ensure_ascii=False, indent=2, default=str))
    print("样本数量：", {k: len(v) for k, v in summary.get("samples", {}).items()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
