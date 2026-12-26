"""日付の入力。2027/01/20、2027年1月20日、2027-01-20 のどれでも受け付ける（全角の数字も）。"""

import unicodedata

from django import forms

FORMATS = ["%Y-%m-%d", "%Y/%m/%d", "%Y年%m月%d日"]
DATE_HINT = "例: 2027/01/20（2027年1月20日 の形でもよい）"
DATETIME_HINT = "例: 2027/01/20 と 23:59（2027年1月20日 の形でもよい）"
BAD_DATE = "日付を読み取れません。2027/01/20 の形で入力してください"
BAD_TIME = "時刻を読み取れません。23:59 の形で入力してください"


def _plain(value):
    return "".join(unicodedata.normalize("NFKC", value).split()) if isinstance(value, str) else value


class DateField(forms.DateField):
    default_error_messages = {"invalid": BAD_DATE}

    def __init__(self, **kwargs):
        super().__init__(**{"input_formats": FORMATS, **kwargs})

    def to_python(self, value):
        return super().to_python(_plain(value))


class TimeField(forms.TimeField):
    default_error_messages = {"invalid": BAD_TIME}

    def to_python(self, value):
        return super().to_python(_plain(value))


class DateTimeField(forms.SplitDateTimeField):
    """日付と時刻の2つの欄。"""

    default_error_messages = {
        "required": "日付と時刻の両方を入力してください", "invalid_date": BAD_DATE, "invalid_time": BAD_TIME,
    }

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.fields = (DateField(required=False), TimeField(required=False))
        for field in self.fields:
            field.disabled = self.disabled
