"""PostgreSQLのアドバイザリーロック。行を持たないものの順番を付ける時に使う。"""

import contextlib

from django.db import DatabaseError, connection


def advisory_lock(name):
    """今のトランザクションが終わるまで、同じ名前の処理を待たせる。"""
    with connection.cursor() as c:
        c.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", [name])


@contextlib.contextmanager
def held_lock(name):
    """トランザクションの外で使うロック。Stripeとの通信をはさむ処理の順番を付ける。

    行のロックではないので、同じ名前の処理以外は止めない。DBの接続が切れれば自動で外れる。
    """
    with connection.cursor() as c:
        c.execute("select pg_advisory_lock(hashtextextended(%s, 0))", [name])
    try:
        yield
    finally:
        try:
            with connection.cursor() as c:
                c.execute("select pg_advisory_unlock(hashtextextended(%s, 0))", [name])
        except DatabaseError:
            connection.close()  # 外せないまま接続を使い回すと、次の処理が待ち続ける
