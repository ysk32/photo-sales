"""モジュールをまたぐ定期処理（docs/state-transitions.md 9）。cronの時刻はUTC。"""

import logging

from asgiref.sync import async_to_sync
from django.utils import timezone
from procrastinate.contrib.django import app
from procrastinate.jobs import Status

logger = logging.getLogger(__name__)

# ワーカーは10秒ごとに生存を記録する。これだけ途切れたら、落ちたとみなす
WORKER_SILENCE_SECONDS = 120
# ワーカーを何度も落とすジョブ（大きすぎる画像など）を、いつまでも繰り返さない
MAX_JOB_ATTEMPTS = 10


@app.periodic(cron="10 18 * * *")  # 日本時間の3:10
@app.task(name="purge_expired_events", queueing_lock="purge_expired_events", lock="purge_expired_events")
def purge_expired_events(timestamp=None):
    """保存期限を過ぎたイベントの写真を消す。"""
    from photosales import workflows

    workflows.purge_expired_events()


@app.periodic(cron="40 18 * * *")  # 日本時間の3:40
@app.task(name="purge_old_records", queueing_lock="purge_old_records")
def purge_old_records(timestamp=None):
    """保管期間を過ぎた記録を消す。"""
    from photosales import retention

    logger.info("保管期間を過ぎた記録を消しました: %s", retention.purge_old_records())


@app.periodic(cron="40 19 * * *")  # 日本時間の4:40。消す処理の後に数える
@app.task(name="check_storage_usage", queueing_lock="check_storage_usage")
def check_storage_usage(timestamp=None):
    """保存先の使用量を数え、上限に近づいたら運営者に知らせる。"""
    from photosales import workflows

    workflows.check_storage_usage()


@app.periodic(cron="*/10 * * * *")
@app.task(name="requeue_stalled_jobs", queueing_lock="requeue_stalled_jobs")
def requeue_stalled_jobs(timestamp=None):
    """ワーカーが落ちて「実行中」のまま残ったジョブと、処理されなかったStripeの通知を登録し直す。"""
    from photosales.payment.tasks import requeue_webhooks

    manager = app.job_manager
    failed = 0
    for job in async_to_sync(manager.get_stalled_jobs)(seconds_since_heartbeat=WORKER_SILENCE_SECONDS):
        try:
            if job.attempts >= MAX_JOB_ATTEMPTS:
                async_to_sync(manager.finish_job_by_id_async)(job.id, Status.FAILED, delete_job=False)
            else:
                manager.retry_job_by_id(job.id, timezone.now())
        except Exception:  # 確かめた後に終わったジョブなど。ほかのジョブは続ける
            logger.exception("止まったジョブを戻せませんでした（ジョブ %s）", job.id)
            failed += 1
    requeue_webhooks()
    if failed:
        raise RuntimeError(f"{failed}件のジョブを戻せなかった")
