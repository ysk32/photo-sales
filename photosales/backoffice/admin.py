"""管理画面への登録の入口。Djangoが起動時に読む。"""

from . import admin_catalog, admin_codes, admin_orders, admin_records, admin_settings, admin_users  # noqa: F401
from .site import name_sections

name_sections()
