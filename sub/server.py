import copy
import logging
import os.path
import signal
import threading
import time

from flask import Flask, request, render_template, jsonify
from flask_cors import CORS
from flask_socketio import SocketIO, emit

from sub.config import *
from sub.db import mysql
from sub import labels as label_service
from sub import context_cleanup as cleanup_service
from sub import offline_download as offline_service

try:
    from weread_crawler.logstamp import install as _install_logstamp

    _install_logstamp()  # spawn 子进程不继承父进程包装过的 stdout
except Exception:
    pass

TEMPLATE = {
    "status": 200,
    "message": "",
    "total": 0,
    "rows": {
        "item": []
    }
}

app = Flask(
    "wechat",
    template_folder=os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates"),
    static_folder=os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"),
)

CORS(app, resources={
    r'*': {
        'origins': '*',
        'methods': 'GET,POST,PUT,DELETE,OPTIONS',
        'allow_headers': 'Content-Type',
        'supports_credentials': True,
    }
})

# 初始化SocketIO，显式指定异步模式为threading
ws = SocketIO(app, cors_allowed_origins="*", async_mode='threading')

remote_addr = os.getenv('REMOTE_ADDR')
port = 13001


def is_trusted_client():
    if remote_addr:
        return request.remote_addr == remote_addr
    return request.remote_addr in ("127.0.0.1", "::1")


_label_schema_ready = False
_label_schema_lock = threading.Lock()

_ai_candidate_job_lock = threading.Lock()
_ai_candidate_job: dict = {
    "running": False,
    "started_at": "",
    "finished_at": "",
    "params": {},
    "progress": {},
    "summary": None,
    "error": "",
    "cancelled": False,
}
# 内部取消句柄单独挂模块级变量，避免 deep copy 时 pickle 线程锁
_ai_candidate_cancel_event: threading.Event | None = None

_context_cleanup_job_lock = threading.Lock()
_context_cleanup_job: dict = {
    "running": False,
    "started_at": "",
    "finished_at": "",
    "params": {},
    "progress": {},
    "result": None,
    "error": "",
}

_offline_job_lock = threading.Lock()
_offline_job: dict = {
    "running": False,
    "started_at": "",
    "finished_at": "",
    "params": {},
    "progress": {},
    "result": None,
    "error": "",
    "stop_requested": False,
}
_offline_cancel_event: threading.Event | None = None


def ensure_label_schema():
    """首次使用标签功能时幂等建表并写入内置标签。"""
    global _label_schema_ready
    if _label_schema_ready:
        return
    with _label_schema_lock:
        if not _label_schema_ready:
            label_service.ensure_schema()
            _label_schema_ready = True


def json_body():
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    return request.form.to_dict() or {}


def validate_browser_write_origin():
    """阻止第三方网页借本机浏览器发起跨站写请求；curl/本机服务调用不带 Origin 时不受影响。"""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    source = request.headers.get("Origin") or request.referrer
    if not source:
        return None

    from urllib.parse import urlparse

    parsed = urlparse(source)
    request_host = urlparse("//" + (request.host or ""))
    request_port = request_host.port or (443 if request.scheme == "https" else 80)
    host = (parsed.hostname or "").lower()
    allowed_hosts = {
        "127.0.0.1",
        "::1",
        "localhost",
        (request_host.hostname or "").lower(),
    }
    try:
        source_port = parsed.port
    except ValueError:
        source_port = None
    if host not in allowed_hosts or source_port != request_port:
        return jsonify({"status": 403, "message": "拒绝跨来源写请求", "data": None}), 403
    return None


def label_error_response(exc, status=400):
    return jsonify({"status": status, "message": str(exc), "data": None}), status


@app.before_request
def _reject_cross_origin_browser_writes():
    return validate_browser_write_origin()


# WebSocket事件处理
@ws.on('connect')
def handle_connect():
    print('Client connected')
    emit('server_response', {'data': 'Connected'}, broadcast=True)


@ws.on('disconnect')
def handle_disconnect():
    print('Client disconnected')


# 发送消息给所有客户端的函数
def send_websocket_message(data):
    print(f"websocket message: {data}")
    ws.emit('sync_data', data)


# 公开函数供外部调用
def notify_ui_sync(count):
    send_websocket_message({'message': f'新增{count}条数据', 'action': 'refresh'})


@app.route('/')
def index():
    with mysql() as cursor:  # type: pymysql.cursors.DictCursor
        cursor.execute(f"select account_name from `{query_db}`.`{query_table}` group by account_name;")
        user = [item["account_name"] for item in cursor.fetchall()]

    content = {
        'user': user,
        "port": port,
        'addr': '127.0.0.1',
    }
    if not is_trusted_client():
        content['addr'] = request.host.split(':')[0]
    return render_template("index.html", **content)


@app.route('/health')
def health():
    return {"status": "ok"}


class _SkipHealthAccessLog(logging.Filter):
    def filter(self, record):
        return '"GET /health' not in record.getMessage()


logging.getLogger("werkzeug").addFilter(_SkipHealthAccessLog())


@app.route('/data')
def data():
    ensure_label_schema()
    b = copy.deepcopy(TEMPLATE)
    page = int(request.args.get('page', 1) or 1)
    limit = int(request.args.get('limit', 25) or 25)
    if not is_trusted_client() and limit > 200:
        limit = 200
    offset = (page - 1) * limit

    clauses = []
    args = []
    search = request.args.get('search', '')
    if search != "":
        clauses.append('LOWER(title) LIKE LOWER(%s)')
        args.append('%' + search.lower() + '%')

    fav = request.args.get('fav', 'N')
    if fav != 'ALL':
        clauses.append('favorite = %s')
        args.append(0 if fav == 'N' else 1)

    read = request.args.get('read', 'N')
    if read != 'ALL':
        clauses.append('read_status = %s')
        args.append(0 if read == 'N' else 1)

    import json
    accounts = json.loads(request.args.get('account', "[]"))
    if len(accounts) > 0:
        clauses.append('account_name IN %s')
        args.append(accounts)

    label_filter = (request.args.get('label_id') or request.args.get('label') or '').strip()
    if label_filter:
        if label_filter.lower() == 'none':
            clauses.append(
                'id NOT IN (SELECT article_id FROM article_label)'
            )
        elif label_filter.isdigit():
            clauses.append(
                'id IN (SELECT article_id FROM article_label WHERE label_id=%s)'
            )
            args.append(int(label_filter))
        else:
            clauses.append(
                'id IN ('
                'SELECT al.article_id FROM article_label al '
                'INNER JOIN label l ON l.id=al.label_id '
                'WHERE l.code=%s OR l.name=%s)'
            )
            args.extend([label_filter, label_filter])

    where_sql = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
    columns = (
        "id, aid, fakeid, account_name, author_name, title, create_time, "
        "link, cover, read_status, read_source, favorite"
    )
    with mysql() as cursor:  # type: pymysql.cursors.DictCursor
        cursor.execute(
            f"SELECT COUNT(*) AS count FROM `{query_db}`.`{query_table}`{where_sql}",
            args=args
        )
        res = cursor.fetchone()
        b['total'] = res['count']

        query_args = list(args) + [limit, offset]
        cursor.execute(
            f"SELECT {columns} FROM `{query_db}`.`{query_table}`{where_sql} "
            f"ORDER BY `create_time` DESC, `id` DESC LIMIT %s OFFSET %s",
            args=query_args
        )
        res = cursor.fetchall()
        article_ids = [row['id'] for row in res]
        labels_map = label_service.labels_for_articles(cursor, article_ids)
        for i, row in enumerate(res):
            row['num'] = i
            row['labels'] = labels_map.get(row['id'], [])
        b['rows']["item"] = res
    # create_time 为 datetime 类型，default=str 保证可序列化
    return json.dumps(b, ensure_ascii=False, indent=4, default=str)


@app.route("/fav-status/up/<_id>", methods=['POST'])
def favstatusup(_id):
    if not is_trusted_client():
        return 'ok'
    with mysql() as cursor:  # type: pymysql.cursors.DictCursor
        cursor.execute(f"update `{query_db}`.`{query_table}` set favorite=1 where id=%s", args=(_id,))
    return "ok"


@app.route("/fav-status/down/<_id>", methods=['POST'])
def favstatusdown(_id):
    if not is_trusted_client():
        return 'ok'
    with mysql() as cursor:  # type: pymysql.cursors.DictCursor
        cursor.execute(f"update `{query_db}`.`{query_table}` set favorite=0 where id=%s", args=(_id,))
    return "ok"


@app.route("/read-status/up/<_id>", methods=['POST'])
def readstatusup(_id):
    if not is_trusted_client():
        return 'ok'
    with mysql() as cursor:  # type: pymysql.cursors.DictCursor
        cursor.execute(f"update `{query_db}`.`{query_table}` set read_status=1, read_source=1 where id=%s", args=(_id,))
    return "ok"


@app.route("/read-status/down/<_id>", methods=['POST'])
def readstatusdown(_id):
    if not is_trusted_client():
        return 'ok'
    with mysql() as cursor:  # type: pymysql.cursors.DictCursor
        cursor.execute(f"update `{query_db}`.`{query_table}` set read_status=0, read_source=0 where id=%s", args=(_id,)
                       )
    return "ok"


# ---------------------------------------------------------------------------
# 标签管理与文章打标 API
# ---------------------------------------------------------------------------

@app.route("/labels", methods=['GET'])
def labels_list():
    ensure_label_schema()
    with mysql() as cursor:
        rows = label_service.list_labels(
            cursor,
            with_counts=str(request.args.get('with_counts', '')).lower() in ('1', 'true', 'yes'),
        )
    return jsonify({"status": 200, "message": "", "data": rows})


@app.route("/labels", methods=['POST'])
def labels_create():
    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机或受信任客户端修改标签"), 403)
    ensure_label_schema()
    try:
        with mysql() as cursor:
            row = label_service.create_label(cursor, json_body())
        return jsonify({"status": 200, "message": "标签已创建", "data": row})
    except label_service.LabelError as exc:
        return label_error_response(exc)


@app.route("/labels/<int:label_id>", methods=['PUT', 'POST'])
def labels_update(label_id):
    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机或受信任客户端修改标签"), 403)
    ensure_label_schema()
    try:
        with mysql() as cursor:
            row = label_service.update_label(cursor, label_id, json_body())
        return jsonify({"status": 200, "message": "标签已更新", "data": row})
    except label_service.LabelError as exc:
        return label_error_response(exc, 404 if "不存在" in str(exc) else 400)


@app.route("/labels/<int:label_id>", methods=['DELETE'])
def labels_delete(label_id):
    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机或受信任客户端删除标签"), 403)
    ensure_label_schema()
    try:
        with mysql() as cursor:
            label_service.delete_label(cursor, label_id)
        return jsonify({"status": 200, "message": "标签已删除", "data": {"id": label_id}})
    except label_service.LabelError as exc:
        return label_error_response(exc, 404 if "不存在" in str(exc) else 400)


@app.route("/articles/<int:article_id>/labels", methods=['GET'])
def article_labels_list(article_id):
    ensure_label_schema()
    with mysql() as cursor:
        rows = label_service.labels_for_articles(cursor, [article_id]).get(article_id, [])
        decision = label_service.get_decisions_for_articles(cursor, [article_id]).get(article_id)
    return jsonify({
        "status": 200,
        "message": "",
        "data": rows,
        "decision": decision,
    })


@app.route("/articles/<int:article_id>/labels", methods=['POST'])
def article_labels_add(article_id):
    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机或受信任客户端修改文章标签"), 403)
    ensure_label_schema()
    body = json_body()
    label_id = body.get('label_id')
    name = body.get('name')
    try:
        label_id = int(label_id) if label_id not in (None, "", "null") else None
        with mysql() as cursor:
            label_service.add_article_label(
                cursor,
                article_id,
                label_id=label_id,
                name=name,
            )
            # 手工新增命中自动已读标签时，也按标签配置和收藏保护统一收敛状态。
            result = label_service.reclassify_article_ids(
                cursor,
                [article_id],
                batch_id="manual_label_api",
                protect_favorites=True,
            )
            rows = label_service.labels_for_articles(cursor, [article_id]).get(article_id, [])
        return jsonify({
            "status": 200,
            "message": "文章标签已更新",
            "data": {
                "labels": rows,
                "marked_read_ids": result.get("marked_ids", []),
            },
        })
    except (label_service.LabelError, ValueError, TypeError) as exc:
        return label_error_response(exc, 404 if "不存在" in str(exc) else 400)


@app.route("/articles/<int:article_id>/labels/<int:label_id>", methods=['DELETE'])
def article_labels_remove(article_id, label_id):
    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机或受信任客户端修改文章标签"), 403)
    ensure_label_schema()
    try:
        with mysql() as cursor:
            label_service.remove_article_label(cursor, article_id, label_id)
            rows = label_service.labels_for_articles(cursor, [article_id]).get(article_id, [])
        return jsonify({"status": 200, "message": "文章标签已移除", "data": rows})
    except label_service.LabelError as exc:
        return label_error_response(exc, 404 if "不存在" in str(exc) else 400)


@app.route("/labels/reclassify", methods=['POST'])
def labels_reclassify():
    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机或受信任客户端触发重算"), 403)
    ensure_label_schema()
    body = json_body()
    raw_ids = body.get('article_ids') or []
    if not isinstance(raw_ids, list) or not raw_ids:
        return label_error_response(label_service.LabelError("article_ids 必须是非空数组"))
    try:
        article_ids = [int(x) for x in raw_ids][:500]
        protect_favorites = body.get('protect_favorites', True)
        if isinstance(protect_favorites, str):
            protect_favorites = protect_favorites.lower() not in ('0', 'false', 'no')
        use_llm = body.get('use_llm', False)
        if isinstance(use_llm, str):
            use_llm = use_llm.lower() in ('1', 'true', 'yes')
        llm_config = body.get('llm_config') if isinstance(body.get('llm_config'), dict) else None
        with mysql() as cursor:
            result = label_service.reclassify_article_ids(
                cursor,
                article_ids,
                batch_id=str(body.get('batch_id') or 'manual_api')[:40],
                protect_favorites=bool(protect_favorites),
                use_llm=bool(use_llm),
                llm_config=llm_config,
            )
            labels_map = label_service.labels_for_articles(cursor, article_ids)
        return jsonify({
            "status": 200,
            "message": "标签已重新识别",
            "data": {
                "marked_read_ids": result.get("marked_ids", []),
                "labels": {str(k): v for k, v in labels_map.items()},
            },
        })
    except (label_service.LabelError, ValueError, TypeError) as exc:
        return label_error_response(exc)


def _run_ai_candidate_job(params: dict) -> None:
    try:
        cancel_event = _ai_candidate_cancel_event

        def update_progress(progress: dict) -> None:
            with _ai_candidate_job_lock:
                _ai_candidate_job["progress"].update(progress or {})

        label_all_unlabeled = bool(params.get("label_all_unlabeled"))
        include_read = bool(params.get("include_read"))
        scope = "all" if label_all_unlabeled and include_read else "unread"
        summary = label_service.run_backfill(
            apply=True,
            scope=scope,
            batch_size=int(params.get("batch_size") or 100),
            protect_favorites=True,
            use_llm=True,
            llm_config=params.get("llm_config"),
            candidate_only=not label_all_unlabeled,
            force_relabel=bool(params.get("force_relabel")),
            llm_max_articles=params.get("max_articles"),
            incremental=bool(params.get("incremental")) and not label_all_unlabeled,
            only_unlabeled=label_all_unlabeled,
            progress_callback=update_progress,
            cancel_flag=cancel_event,
        )
        compact = {k: v for k, v in summary.items() if k != "samples"}
        was_cancelled = bool(summary.get("cancelled"))
        with _ai_candidate_job_lock:
            _ai_candidate_job.update({
                "running": False,
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "summary": compact,
                "error": "",
                "cancelled": was_cancelled,
            })
    except Exception as exc:
        logging.exception("AI candidate job failed")
        with _ai_candidate_job_lock:
            _ai_candidate_job.update({
                "running": False,
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "error": f"{type(exc).__name__}: {exc}",
                "cancelled": False,
            })


@app.route("/labels/ai-candidate-job", methods=["GET", "POST"])
def labels_ai_candidate_job():
    ensure_label_schema()
    if request.method == "GET":
        from sub import runtime_state

        with _ai_candidate_job_lock:
            return jsonify({
                "status": 200,
                "message": "",
                "data": copy.deepcopy(_ai_candidate_job),
                "watermark": runtime_state.read_ai_watermark(),
            })

    if request.method == "POST" and str(request.json_body if False else json_body().get("action") or "").strip().lower() in ("stop", "cancel"):
        return labels_ai_candidate_job_stop()

    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机或受信任客户端启动 AI 任务"), 403)

    body = json_body()
    with _ai_candidate_job_lock:
        if _ai_candidate_job.get("running"):
            return jsonify({
                "status": 409,
                "message": "已有 AI 打标任务在运行",
                "data": copy.deepcopy(_ai_candidate_job),
            }), 409

        label_all_unlabeled = bool(body.get("label_all_unlabeled", False))
        include_read = bool(body.get("include_read", False))

        raw_limit = body.get("max_articles", 100)
        if raw_limit in (None, "", "all", "ALL", 0, "0"):
            max_articles = None
        else:
            try:
                max_articles = int(raw_limit)
            except (TypeError, ValueError):
                return label_error_response(label_service.LabelError("max_articles 必须是整数、0 或 all"))
            if max_articles < 0 or max_articles > 100000:
                return label_error_response(label_service.LabelError("max_articles 超出允许范围"))

        if label_all_unlabeled:
            # 全量补标签模式下，增量水位不适用（NOT EXISTS 标签即天然续跑边界）。
            scan_mode = "label_all_unlabeled"
        else:
            raw_scan_mode = str(body.get("scan_mode") or "").strip().lower()
            if not raw_scan_mode and bool(body.get("incremental", False)):
                raw_scan_mode = "incremental"
            if raw_scan_mode in ("", "full", "all", "default"):
                scan_mode = "full"
            elif raw_scan_mode in ("incremental", "incr", "watermark", "new_only"):
                scan_mode = "incremental"
            else:
                return label_error_response(label_service.LabelError("scan_mode 仅支持 full 或 incremental"))

        raw_llm_config = body.get("llm_config") if isinstance(body.get("llm_config"), dict) else {}
        llm_config = {
            key: raw_llm_config[key]
            for key in ("provider", "model", "batch_size", "timeout", "min_confidence", "concurrency")
            if key in raw_llm_config and raw_llm_config[key] not in (None, "")
        }
        params = {
            "max_articles": max_articles,
            "force_relabel": bool(body.get("force_relabel", False)),
            "batch_size": min(500, max(10, int(body.get("batch_size") or 100))),
            "llm_config": llm_config or None,
            "scan_mode": scan_mode,
            "incremental": scan_mode == "incremental",
            "label_all_unlabeled": label_all_unlabeled,
            "include_read": include_read,
        }
        _ai_candidate_job.update({
            "running": True,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": "",
            "params": params,
            "progress": {"phase": "started"},
            "summary": None,
            "error": "",
            "cancelled": False,
        })
        # 独立模块级句柄，避免 deepcopy pickle 线程锁
        global _ai_candidate_cancel_event
        _ai_candidate_cancel_event = threading.Event()

    thread = threading.Thread(target=_run_ai_candidate_job, args=(params,), daemon=True)
    thread.start()
    with _ai_candidate_job_lock:
        return jsonify({
            "status": 200,
            "message": "AI 候选确认任务已启动",
            "data": copy.deepcopy(_ai_candidate_job),
        })


@app.route("/labels/ai-candidate-job/stop", methods=["POST", "DELETE"])
def labels_ai_candidate_job_stop():
    """停止正在运行的 AI 打标任务；已应用的批次不会回滚。"""
    ensure_label_schema()
    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机或受信任客户端停止 AI 任务"), 403)
    with _ai_candidate_job_lock:
        if not _ai_candidate_job.get("running"):
            return jsonify({
                "status": 404,
                "message": "当前没有 AI 任务在运行",
                "data": copy.deepcopy(_ai_candidate_job),
            }), 404
        if _ai_candidate_cancel_event is not None:
            _ai_candidate_cancel_event.set()
        _ai_candidate_job["progress"] = dict(_ai_candidate_job.get("progress") or {})
        _ai_candidate_job["progress"]["stop_requested"] = True
        return jsonify({
            "status": 200,
            "message": "停止请求已发送，当前批次处理完后会退出",
            "data": copy.deepcopy(_ai_candidate_job),
        })


@app.route("/labels/backfill-stats", methods=["GET"])
def labels_backfill_stats():
    """只读：返回未读/无标签存量，供启动对话框展示影响范围。"""
    ensure_label_schema()
    try:
        with mysql() as cursor:
            cursor.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN a.read_status=0 THEN 1 ELSE 0 END) AS unread_total,
                    SUM(CASE WHEN al.article_id IS NULL THEN 1 ELSE 0 END) AS unlabeled_total,
                    SUM(CASE WHEN a.read_status=0 AND al.article_id IS NULL THEN 1 ELSE 0 END)
                        AS unlabeled_unread
                FROM article_info a
                LEFT JOIN (
                    SELECT DISTINCT article_id FROM article_label
                ) al ON al.article_id = a.id
                """
            )
            row = cursor.fetchone() or {}
        return jsonify({"status": 200, "message": "", "data": {
            "total": int(row.get("total") or 0),
            "unread_total": int(row.get("unread_total") or 0),
            "unlabeled_total": int(row.get("unlabeled_total") or 0),
            "unlabeled_unread": int(row.get("unlabeled_unread") or 0),
        }})
    except Exception as exc:
        logging.exception("backfill stats failed")
        return label_error_response(exc, 500)


@app.route("/context-cleanup/preview", methods=["GET"])
def context_cleanup_preview():
    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机客户端预览缓存清理"), 403)
    include_images = request.args.get("include_images", "1").lower() not in ("0", "false", "no")
    try:
        return jsonify({
            "status": 200,
            "message": "",
            "data": cleanup_service.preview_cleanup(include_images=include_images),
        })
    except Exception as exc:
        logging.exception("Context cleanup preview failed")
        return label_error_response(exc, 500)


def _run_context_cleanup_job(params: dict) -> None:
    try:
        def update_progress(progress: dict) -> None:
            with _context_cleanup_job_lock:
                _context_cleanup_job["progress"].update(progress or {})

        result = cleanup_service.execute_cleanup(
            include_images=bool(params.get("include_images", True)),
            progress_callback=update_progress,
        )
        with _context_cleanup_job_lock:
            _context_cleanup_job.update({
                "running": False,
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "result": result,
                "error": "",
            })
    except Exception as exc:
        logging.exception("Context cleanup job failed")
        with _context_cleanup_job_lock:
            _context_cleanup_job.update({
                "running": False,
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "error": f"{type(exc).__name__}: {exc}",
            })


@app.route("/context-cleanup/job", methods=["GET", "POST"])
def context_cleanup_job():
    if request.method == "GET":
        with _context_cleanup_job_lock:
            return jsonify({
                "status": 200,
                "message": "",
                "data": copy.deepcopy(_context_cleanup_job),
            })

    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机或受信任客户端清理缓存"), 403)

    body = json_body()
    if body.get("confirmed") is not True:
        return label_error_response(ValueError("请在页面二次确认后再执行清理"), 400)

    with _context_cleanup_job_lock:
        if _context_cleanup_job.get("running"):
            return jsonify({
                "status": 409,
                "message": "已有缓存清理任务在运行",
                "data": copy.deepcopy(_context_cleanup_job),
            }), 409

        params = {
            "include_images": body.get("include_images", True) is not False
            and str(body.get("include_images", "1")).lower() not in ("0", "false", "no"),
        }
        _context_cleanup_job.update({
            "running": True,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": "",
            "params": params,
            "progress": {"phase": "started"},
            "result": None,
            "error": "",
        })

    thread = threading.Thread(target=_run_context_cleanup_job, args=(params,), daemon=True)
    thread.start()
    with _context_cleanup_job_lock:
        return jsonify({
            "status": 200,
            "message": "已读未收藏文章缓存清理任务已启动",
            "data": copy.deepcopy(_context_cleanup_job),
        })


@app.route("/offline-download/preview", methods=["GET"])
def offline_download_preview():
    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机客户端预览离线下载"), 403)
    try:
        return jsonify({
            "status": 200,
            "message": "",
            "data": offline_service.preview(),
        })
    except Exception as exc:
        logging.exception("Offline download preview failed")
        return label_error_response(exc, 500)


def _run_offline_download_job(params: dict) -> None:
    try:
        def update_progress(progress: dict) -> None:
            with _offline_job_lock:
                _offline_job["progress"].update(progress or {})

        result = offline_service.run_download(
            progress_callback=update_progress,
            cancel_event=_offline_cancel_event,
        )
        with _offline_job_lock:
            _offline_job.update({
                "running": False,
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "result": result,
                "error": "",
            })
    except Exception as exc:
        logging.exception("Offline download job failed")
        with _offline_job_lock:
            _offline_job.update({
                "running": False,
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "error": f"{type(exc).__name__}: {exc}",
            })


@app.route("/offline-download/job", methods=["GET", "POST"])
def offline_download_job():
    if request.method == "GET":
        with _offline_job_lock:
            return jsonify({
                "status": 200,
                "message": "",
                "data": copy.deepcopy(_offline_job),
            })

    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机或受信任客户端启动离线下载"), 403)

    body = json_body()
    if body.get("confirmed") is not True:
        return label_error_response(ValueError("请在页面确认后再启动离线下载"), 400)

    with _offline_job_lock:
        if _offline_job.get("running"):
            return jsonify({
                "status": 409,
                "message": "已有离线下载任务在运行",
                "data": copy.deepcopy(_offline_job),
            }), 409

        params = {}
        _offline_job.update({
            "running": True,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": "",
            "params": params,
            "progress": {"phase": "started"},
            "result": None,
            "error": "",
            "stop_requested": False,
        })
        global _offline_cancel_event
        _offline_cancel_event = threading.Event()

    thread = threading.Thread(
        target=_run_offline_download_job, args=(params,), daemon=True)
    thread.start()
    with _offline_job_lock:
        return jsonify({
            "status": 200,
            "message": "离线下载任务已启动",
            "data": copy.deepcopy(_offline_job),
        })


@app.route("/offline-download/job/stop", methods=["POST", "DELETE"])
def offline_download_job_stop():
    if not is_trusted_client():
        return label_error_response(PermissionError("仅允许本机或受信任客户端停止离线下载"), 403)
    with _offline_job_lock:
        if not _offline_job.get("running"):
            return jsonify({
                "status": 404,
                "message": "当前没有离线下载任务在运行",
                "data": copy.deepcopy(_offline_job),
            }), 404
        if _offline_cancel_event is not None:
            _offline_cancel_event.set()
        _offline_job["stop_requested"] = True
        return jsonify({
            "status": 200,
            "message": "停止请求已发送，当前文章处理完后会退出",
            "data": copy.deepcopy(_offline_job),
        })


class Server:
    def run(self):
        global port
        port = self.port
        ensure_label_schema()

        # Start queue listener in a background thread
        listener = threading.Thread(target=self.listen_queue, daemon=True)
        listener.start()

        ws.run(app, host="0.0.0.0", port=self.port, debug=False, allow_unsafe_werkzeug=True)

    def __init__(self, queue=None, port=13001):
        self.port = port
        self.queue = queue

    def listen_queue(self):
        """监听队列中的消息并发送WebSocket通知"""
        print("开始监听队列")
        while True:
            try:
                # 阻塞等待队列中的消息
                count = self.queue.get()
                print(f"从队列接收到消息: {count}")
                # 发送WebSocket通知
                send_websocket_message({'message': f'新增{count}条数据', 'action': 'refresh'})
            except Exception as e:
                print(f"处理队列消息时出错: {e}")
                time.sleep(1)  # 出错后暂停1秒再继续

    def openChrome(self):
        os.system(f'open -a "/Applications/Chromium.app" http://127.0.0.1:{self.port}')


def run_server(queue=None, listen_port=13001):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    Server(queue=queue, port=listen_port).run()


if __name__ == '__main__':
    port = 13001
    ensure_label_schema()
    ws.run(app, "0.0.0.0", 13001, debug=False, allow_unsafe_werkzeug=True)
