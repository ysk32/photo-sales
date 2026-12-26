import re

ORDER_LINK = re.compile(r"/(?:o|%6f)(?:/|%2f)[^/\s?#\"']+", re.IGNORECASE)


def hide_tokens(text):
    return ORDER_LINK.sub("/o/***", text)


class HideTokens:
    """注文リンクのトークンを伏せる。知っている人はだれでも写真を保存できる値なので、ログに残さない。"""

    def filter(self, record):
        record.msg = hide_tokens(str(record.msg))
        if isinstance(record.args, tuple):
            record.args = tuple(hide_tokens(a) if isinstance(a, str) else a for a in record.args)
        return True
