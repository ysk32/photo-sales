from datetime import timedelta

import pytest
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal.auth import TOTP
from django.utils import timezone

from photosales import workflows as w
from photosales.catalog.models import Photo
from photosales.core import storage
from photosales.imaging import tasks

pytestmark = pytest.mark.django_db


def test_only_old_unsent_uploads_are_discarded(shop, monkeypatch):
    monkeypatch.setattr(storage, "delete", lambda *keys: None)
    album = shop.album(shop.event(), photos=3)
    old, new, ready = album.photos.all()
    Photo.objects.filter(pk__in=[old.pk, new.pk]).update(processing_status="uploading", visibility="hidden")
    Photo.objects.filter(pk__in=[old.pk, ready.pk]).update(created_at=timezone.now() - timedelta(hours=25))
    tasks.discard_unsent_photos()
    assert set(album.photos.all()) == {new, ready}


def test_stuck_photo_is_queued_again(shop):
    photo = shop.photo(shop.album(shop.event(), photos=0), "hidden")
    Photo.objects.filter(pk=photo.pk).update(
        processing_status="processing", processing_started_at=timezone.now() - timedelta(minutes=16)
    )
    tasks.requeue_stuck_photos()
    photo.refresh_from_db()
    assert photo.processing_status == "queued"


def test_ended_event_is_closed(shop):
    ended, live = shop.event(ends_in=timedelta(minutes=-1)), shop.event("別")
    tasks.close_ended_events()
    ended.refresh_from_db()
    live.refresh_from_db()
    assert (ended.status, live.status) == ("closed", "published")


def test_no_new_order_while_old_checkout_may_be_payable(shop, client, monkeypatch):
    album = shop.album(shop.event())
    shop.order(client, album, paid=False)
    monkeypatch.setattr(type(w.get_gateway()), "expire_session", lambda *a: 1 / 0)
    with pytest.raises(w.CheckoutUnavailable):
        shop.order(client, album, paid=False)
    assert album.event.orders.count() == 1


def test_totp_secret_is_encrypted_in_db(operator):
    TOTP.activate(operator, "JBSWY3DPEHPK3PXP")
    row = Authenticator.objects.get(user=operator, type="totp")
    assert "JBSWY3DPEHPK3PXP" not in str(row.data)
