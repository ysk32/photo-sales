"""公開ページの文面のひな形。埋める所は【　】で示し、残っている間は保存も販売もできない。"""

import re
from pathlib import Path
from string import Template

FOLDER = Path(__file__).parent / "legal_templates"
FIELDS = ["about_text", "tokushoho_text", "privacy_text", "terms_text", "refund_policy_text"]
BLANK = re.compile(r"【[^】]*】")
NOTE = (
    "空の項目には、ひな形を入れられます。ひな形は一般的な項目だけなので、"
    "公開する前に、必ず弁護士などの専門家に確認してもらってください。"
    "【　】は自分で埋める所です。残っている間は保存できません。"
)


def templates(site):
    """{項目: ひな形}。サイト設定にある事業者の情報は、先に入れておく。"""
    names = ["seller_name", "representative", "address", "phone", "email", "download_days", "download_max_count"]
    values = {n: getattr(site, n) or f"【{site._meta.get_field(n).verbose_name}】" for n in names}
    return {f: Template((FOLDER / f"{f}.txt").read_text()).substitute(values) for f in FIELDS}


def blanks(text):
    """埋め残した所。"""
    return list(dict.fromkeys(BLANK.findall(text or "")))


def unfilled(site):
    """埋め残しがある項目の名前。"""
    return [site._meta.get_field(f).verbose_name for f in FIELDS if blanks(getattr(site, f))]
