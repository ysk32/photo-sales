"""保存先への読み書きと署名URL。画像を出す時は、必ず権限を確かめてからここを呼ぶ（R1）。"""

from functools import cache
from urllib.parse import quote

import boto3
from botocore.config import Config
from django.conf import settings


@cache
def _client(endpoint):
    o = settings.S3_OPTIONS
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=o["access_key"],
        aws_secret_access_key=o["secret_key"],
        region_name=o["region_name"],
        config=Config(signature_version="s3v4", s3={"addressing_style": o["addressing_style"]}),
    )


def _bucket():
    return settings.S3_OPTIONS["bucket_name"]


def internal():
    return _client(settings.S3_ENDPOINT_URL)


def signed_get_url(key, *, download_as=None):
    """約5分だけ使える閲覧用のURL。download_asを渡すと、その名前で保存させる。"""
    params = {"Bucket": _bucket(), "Key": key}
    if download_as:
        params["ResponseContentDisposition"] = f"attachment; filename*=UTF-8''{quote(download_as)}"
    return _client(settings.S3_PUBLIC_ENDPOINT_URL).generate_presigned_url(
        "get_object", Params=params, ExpiresIn=settings.SIGNED_URL_SECONDS
    )


def signed_put_url(key, *, size, content_type):
    """直接アップロード用。大きさと形式を署名に含め、宣言と違うものを拒否させる。"""
    return _client(settings.S3_PUBLIC_ENDPOINT_URL).generate_presigned_url(
        "put_object",
        Params={"Bucket": _bucket(), "Key": key, "ContentLength": size, "ContentType": content_type},
        ExpiresIn=settings.SIGNED_URL_SECONDS * 6,
    )


def read(key):
    return internal().get_object(Bucket=_bucket(), Key=key)["Body"].read()


def write(key, data, content_type="image/jpeg"):
    internal().put_object(Bucket=_bucket(), Key=key, Body=data, ContentType=content_type)


def size(key):
    """実際の大きさ。なければNone。"""
    try:
        return internal().head_object(Bucket=_bucket(), Key=key)["ContentLength"]
    except internal().exceptions.ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            return None
        raise


def copy(source, target):
    internal().copy_object(Bucket=_bucket(), Key=target, CopySource={"Bucket": _bucket(), "Key": source})


def list_keys(prefix):
    """prefixで始まるファイルの名前を、すべて順に返す。"""
    pages = internal().get_paginator("list_objects_v2").paginate(Bucket=_bucket(), Prefix=prefix)
    for page in pages:
        yield from (row["Key"] for row in page.get("Contents", []))


def usage():
    """保存先にある全ファイルの (大きさの合計, 数)。"""
    total = count = 0
    for page in internal().get_paginator("list_objects_v2").paginate(Bucket=_bucket()):
        rows = page.get("Contents", [])
        total += sum(row["Size"] for row in rows)
        count += len(rows)
    return total, count


def delete(*keys):
    for key in filter(None, keys):
        internal().delete_object(Bucket=_bucket(), Key=key)
