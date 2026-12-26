from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q


def one_of(field, values, name):
    """状態の値をDBの制約でも守る。"""
    return models.CheckConstraint(condition=Q(**{f"{field}__in": values}), name=name)


class CreatedModel(models.Model):
    created_at = models.DateTimeField("作成日時", auto_now_add=True)

    class Meta:
        abstract = True


class TimestampedModel(CreatedModel):
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        abstract = True


class SiteSettings(TimestampedModel):
    """1行だけの設定。`SiteSettings.load()` で読む。"""

    REQUIRED = [
        "seller_name", "representative", "address", "phone", "email",
        "about_text", "tokushoho_text", "privacy_text", "terms_text", "refund_policy_text",
    ]

    id = models.SmallIntegerField(primary_key=True, default=1, editable=False)
    seller_name = models.CharField("事業者名（店名）", max_length=100, blank=True)
    representative = models.CharField("運営責任者", max_length=100, blank=True)
    address = models.CharField("所在地", max_length=300, blank=True)
    phone = models.CharField("電話番号", max_length=30, blank=True)
    email = models.EmailField("問い合わせ先メール", blank=True)
    invoice_number = models.CharField(
        "登録番号（インボイス）", max_length=14, null=True, blank=True,
        validators=[RegexValidator(r"^T\d{13}$", "Tと数字13桁で入力してください")],
    )
    brand_color = models.CharField(
        "基本の色", max_length=7, default="#1F5A43",
        validators=[RegexValidator(r"^#[0-9A-Fa-f]{6}$", "#1F5A43 の形で入力してください")],
        help_text="見出しの帯と主なボタンの色。白い文字を重ねるので、濃い色にする。",
    )
    about_text = models.TextField("サービスの案内", blank=True)
    tokushoho_text = models.TextField("特定商取引法に基づく表記", blank=True)
    privacy_text = models.TextField(
        "プライバシーポリシー", blank=True, help_text="写真の削除・非公開を依頼する連絡先を必ず載せる。"
    )
    terms_text = models.TextField("利用規約", blank=True)
    refund_policy_text = models.TextField("撤回・解除・返金の条件", blank=True)
    watermark_text = models.CharField("透かしの文字", max_length=100, default="見本")
    download_days = models.PositiveSmallIntegerField("ダウンロードの期限（日）", default=30)
    download_max_count = models.PositiveSmallIntegerField("ダウンロードの上限（写真1枚ごと）", default=100)

    class Meta:
        db_table = "site_settings"
        verbose_name = verbose_name_plural = "サイト設定"
        constraints = [
            models.CheckConstraint(condition=Q(id=1), name="site_settings_single"),
            models.CheckConstraint(
                condition=Q(download_days__gte=1, download_max_count__gte=1), name="site_settings_download"
            ),
        ]

    def __str__(self):
        return "サイト設定"

    @classmethod
    def load(cls):
        return cls.objects.get_or_create(pk=1)[0]

    def missing_fields(self):
        """空のままの必須項目の表示名。空の間はイベントを公開できない。"""
        return [self._meta.get_field(f).verbose_name for f in self.REQUIRED if not getattr(self, f).strip()]


class StorageUsage(models.Model):
    """保存先の使用量。1日1回数えて、1行だけを書き換える。"""

    LEVELS = (95, 80)  # 知らせる段階（上限に対する%）。高い順

    id = models.SmallIntegerField(primary_key=True, default=1, editable=False)
    bytes = models.PositiveBigIntegerField("使用量", default=0)
    files = models.PositiveIntegerField("ファイルの数", default=0)
    level = models.PositiveSmallIntegerField("知らせた段階", default=0)
    measured_at = models.DateTimeField("数えた日時")

    class Meta:
        db_table = "storage_usage"
        verbose_name = verbose_name_plural = "保存先の使用量"
        constraints = [models.CheckConstraint(condition=Q(id=1), name="storage_usage_single")]

    @property
    def percent(self):
        """上限に対する割合（切り捨て）。上限を決めていなければNone。"""
        limit = settings.STORAGE_LIMIT_BYTES
        return self.bytes * 100 // limit if limit > 0 else None

    @property
    def current_level(self):
        return next((n for n in self.LEVELS if (self.percent or 0) >= n), 0)


class AuditLog(CreatedModel):
    """操作の記録。画面からは変更・削除できない。書くのは core.audit.record() だけ。"""

    ACTORS = [("operator", "運営者"), ("buyer", "購入者"), ("system", "自動処理")]

    actor_type = models.CharField("操作者の種類", max_length=20, choices=ACTORS)
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, verbose_name="操作者"
    )
    action = models.CharField("操作", max_length=50)
    target_type = models.CharField("対象の種類", max_length=50)
    target_id = models.CharField("対象のID", max_length=50)
    ip = models.GenericIPAddressField("IP", null=True, blank=True)
    detail = models.JSONField("詳細", default=dict, blank=True)

    class Meta:
        db_table = "audit_logs"
        verbose_name = verbose_name_plural = "操作記録"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["target_type", "target_id", "created_at"]),
            models.Index(fields=["created_at"]),
        ]
        constraints = [one_of("actor_type", ["operator", "buyer", "system"], "audit_actor_type")]
