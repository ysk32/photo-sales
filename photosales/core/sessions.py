"""DBのセッション。複数のタブが同時に保存しても、互いの変更を消さない。

標準の保存は、読んだ時の内容をまるごと書き戻す（後勝ち）。ここでは、読んだ時から自分が変えた所だけを
今の保存内容に重ねる。
"""

import copy

from django.contrib.sessions.backends.db import SessionStore as DBStore
from django.db import router, transaction

MISSING = object()


def merge(base, mine, theirs):
    """baseからmineへの変更を、theirsに重ねた値。辞書と一覧は中身ごとに重ねる。"""
    if mine == base:
        return theirs
    if theirs == base or MISSING in (mine, theirs):
        return mine
    if isinstance(mine, dict) and isinstance(theirs, dict):
        before = base if isinstance(base, dict) else {}
        merged = {
            k: merge(before.get(k, MISSING), mine.get(k, MISSING), theirs.get(k, MISSING))
            for k in [*theirs, *(k for k in mine if k not in theirs)]
        }
        return {k: v for k, v in merged.items() if v is not MISSING}
    if isinstance(mine, list) and isinstance(theirs, list):
        before = base if isinstance(base, list) else []
        kept = [x for x in theirs if x in mine or x not in before]
        return kept + [x for x in mine if x not in before and x not in kept]
    return mine


class SessionStore(DBStore):
    _base = None  # 最後に読み書きした時の内容

    def load(self):
        data = super().load()
        self._base = copy.deepcopy(data)
        return data

    def save(self, must_create=False):
        if self.session_key is None:
            return self.create()
        mine = self._plain(self._get_session(no_load=must_create))
        with transaction.atomic(using=router.db_for_write(self.model)):
            if not must_create and self._base is not None:
                row = self.model.objects.select_for_update().filter(session_key=self.session_key).first()
                if row:
                    mine = merge(self._base, mine, self.decode(row.session_data))
            self._session_cache = mine
            super().save(must_create=must_create)
        self._base = copy.deepcopy(mine)

    def _plain(self, data):
        """保存すると変わる型（組、数字の鍵など）を、先にそろえておく。"""
        return self.serializer().loads(self.serializer().dumps(data))
