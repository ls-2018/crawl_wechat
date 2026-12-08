from contextlib import contextmanager

import pymysql
import pymysql.cursors

from sub.config import db_host, db_password, db_port, db_user, query_db


@contextmanager
def mysql():
    conn = pymysql.connect(
        host=db_host,
        port=db_port,
        user=db_user,
        password=db_password,
        database=query_db,
        charset="utf8mb4",
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        with conn.cursor() as cursor:
            yield cursor
    finally:
        conn.close()
