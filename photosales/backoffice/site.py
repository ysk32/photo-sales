from django.contrib.admin import AdminSite


class OperatorAdminSite(AdminSite):
    site_header = site_title = "写真販売の管理"
    index_title = "要対応の一覧"
