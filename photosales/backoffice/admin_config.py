from django.contrib.admin.apps import AdminConfig


class BackofficeAdminConfig(AdminConfig):
    default_site = "photosales.backoffice.site.OperatorAdminSite"
