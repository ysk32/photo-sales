"""画像の検査と変換。state-transitions.md 10 の9番（位置情報が残らない）を含む。"""

from datetime import UTC

import pytest
import pyvips

from photosales.catalog.models import Photo
from photosales.core import storage
from photosales.core.transitions import InvalidTransition
from photosales.imaging import services as s


def jpeg(image, **options):
    return image.jpegsave_buffer(Q=95, **options)


def flat(colour, width=300, height=200, interpretation="srgb"):
    image = pyvips.Image.black(width, height).new_from_image(colour)
    return image.cast("uchar").copy(interpretation=interpretation)


def with_exif(image, **fields):
    image = image.copy()
    for name, value in fields.items():
        image.set_type(pyvips.GValue.gstr_type, name.replace("__", "-"), value)
    return image


def mean(data):
    image = pyvips.Image.jpegload_buffer(data)
    return [round(image[b].avg()) for b in range(image.bands)]


def near(actual, expected, tolerance=4):
    return len(actual) == len(expected) and all(abs(a - b) <= tolerance for a, b in zip(actual, expected, strict=True))


def test_location_and_exif_are_removed_from_every_output():
    data = jpeg(with_exif(
        flat([90, 140, 200]),
        exif__ifd0__Make="TESTCAMERA (TESTCAMERA, ASCII, 11 components, 11 bytes)",
        exif__ifd3__GPSLatitude="35/1 40/1 0/1 (35, 40,  0, Rational, 3 components, 24 bytes)",
        exif__ifd3__GPSLatitudeRef="N (N, ASCII, 2 components, 2 bytes)",
    ))
    source = pyvips.Image.jpegload_buffer(data)
    assert source.get_typeof("exif-ifd3-GPSLatitude") and b"TESTCAMERA" in data
    for out in s.render(data, "見本")[:3]:
        fields = pyvips.Image.jpegload_buffer(out).get_fields()
        assert not [f for f in fields if f.startswith(("exif", "xmp", "iptc"))]
        assert b"Exif" not in out and b"TESTCAMERA" not in out


def test_rotation_is_baked_in():
    half = flat([250, 0, 0], 100, 200).join(flat([0, 0, 250], 200, 200), "horizontal").copy()
    half.set_type(pyvips.GValue.gint_type, "orientation", 6)  # 時計回りに90度
    delivery, _, _, width, height = s.render(jpeg(half), "見本")
    assert (width, height) == (200, 300)
    out = pyvips.Image.jpegload_buffer(delivery)
    assert (out.width, out.height, out.get_typeof("orientation")) == (200, 300, 0)
    assert out(100, 20)[0] > 200 and out(100, 280)[2] > 200


def test_greyscale_and_cmyk_become_srgb():
    grey = s.render(jpeg(flat(128, interpretation="b-w")), "見本")[0]
    assert near(mean(grey), [128, 128, 128])
    cyan = mean(s.render(jpeg(flat([255, 0, 0, 0], interpretation="cmyk")), "見本")[0])
    assert len(cyan) == 3 and cyan[0] < 90 and cyan[2] > 180


def test_embedded_profile_is_converted():
    wide = flat([200, 60, 60]).icc_transform("p3", input_profile="srgb")
    data = jpeg(wide)
    assert pyvips.Image.jpegload_buffer(data).get_typeof("icc-profile-data")
    assert near(mean(s.render(data, "見本")[0]), [200, 60, 60])


def test_broken_profile_does_not_stop_the_photo():
    image = flat([90, 140, 200]).copy()
    image.set_type(pyvips.GValue.blob_type, "icc-profile-data", b"broken" * 40)
    assert near(mean(s.render(jpeg(image), "見本")[0]), [90, 140, 200])


def test_adobe_rgb_marked_only_in_exif_is_converted():
    # sRGBの (200, 60, 60) をAdobeRGBで表した値
    image = with_exif(
        flat([176, 60, 61]), exif__ifd4__InteroperabilityIndex="R03 (R03, ASCII, 4 components, 4 bytes)"
    )
    assert near(mean(s.render(jpeg(image), "見本")[0]), [200, 60, 60], 6)


@pytest.mark.parametrize("make", [
    lambda i: i.pngsave_buffer(), lambda i: i.webpsave_buffer(), lambda i: i.tiffsave_buffer(),
    lambda i: b"<svg xmlns='http://www.w3.org/2000/svg'/>", lambda i: b"",
])
def test_only_jpeg_is_accepted(make):
    with pytest.raises(s.Rejected, match="not_jpeg"):
        s.render(make(flat([1, 2, 3])), "見本")


def test_broken_and_oversized_files(settings):
    noise = pyvips.Image.gaussnoise(600, 600, mean=128, sigma=40).cast("uchar").colourspace("srgb")
    data = jpeg(noise)
    for broken in (data[: len(data) // 2], b"\xff\xd8\xff" + b"x" * 500):
        with pytest.raises(s.Rejected, match="broken"):
            s.render(broken, "見本")
    settings.UPLOAD_MAX_PIXELS = 600 * 600 - 1
    with pytest.raises(s.Rejected, match="too_many_pixels"):
        s.render(data, "見本")
    settings.UPLOAD_MAX_BYTES = len(data) - 1
    with pytest.raises(s.Rejected, match="too_large"):
        s.render(data, "見本")


@pytest.mark.parametrize("size", [(1500, 1000), (600, 1800), (90, 60)])
def test_watermark_leaves_no_large_clean_area(size):
    """どこを切り抜いても文字が残る。短い辺の3分の1の四角で調べる。"""
    grey = [120, 120, 120]
    _, preview, thumb, _, _ = s.render(jpeg(flat(grey, *size)), "見本")
    for data in (preview, thumb):
        image = pyvips.Image.jpegload_buffer(data)
        marks = (image.extract_band(1) - 120).abs() > 12
        box = max(20, min(image.width, image.height) // 3)
        for y in range(0, image.height - box + 1, max(1, box // 2)):
            for x in range(0, image.width - box + 1, max(1, box // 2)):
                assert marks.crop(x, y, box, box).avg() > 5


# --- 1枚の処理 ---

class Files(dict):
    """通信しない保存先。"""

    def install(self, monkeypatch):
        monkeypatch.setattr(storage, "copy", lambda a, b: self.__setitem__(b, self[a]))
        monkeypatch.setattr(storage, "read", self.__getitem__)
        monkeypatch.setattr(storage, "write", lambda k, d, *a: self.__setitem__(k, d))
        monkeypatch.setattr(storage, "delete", lambda *keys: [self.pop(k, None) for k in keys])
        return self


@pytest.fixture
def files(monkeypatch):
    return Files().install(monkeypatch)


@pytest.fixture
def queued(shop, files):
    album = shop.album(shop.event(), photos=0)

    def make(data=None, **kwargs):
        data = data or jpeg(flat([90, 140, 200]))
        n = album.photos.count() + 1
        files[f"upload/{n}"] = data
        return Photo.objects.create(**{
            "album": album, "event": album.event, "number": n, "byte_size": len(data),
            "upload_key": f"upload/{n}", "processing_status": "queued", **kwargs,
        })

    return make


def test_process_makes_three_files(queued, files):
    photo = s.process_photo(queued().pk)
    assert (photo.processing_status, photo.width, photo.height, photo.error_code) == ("ready", 300, 200, None)
    assert {photo.original_key, photo.delivery_key, photo.preview_key, photo.thumb_key} < set(files)
    assert len(bytes(photo.sha256)) == 32
    s.process_photo(photo.pk)  # 二重に登録されていても何もしない
    assert len(files) == 5


def test_rejected_photo_keeps_its_original_key_for_deletion(queued, files):
    photo = s.process_photo(queued(b"\xff\xd8\xff" + b"x" * 500).pk)
    assert (photo.processing_status, photo.error_code) == ("rejected", "broken")
    assert photo.error_message and photo.original_key in files


def test_file_replaced_after_the_check_is_rejected(queued):
    photo = s.process_photo(queued(byte_size=10).pk)
    assert (photo.processing_status, photo.error_code) == ("rejected", "size_mismatch")


def test_storage_failure_retries_then_fails_without_leftovers(queued, files, monkeypatch):
    photo = queued()
    real = storage.write

    def broken_write(key, data, *args):
        if key.endswith("thumb.jpg"):
            raise OSError
        real(key, data)

    monkeypatch.setattr(storage, "write", broken_write)
    for status in ("queued", "queued", "failed"):
        with pytest.raises(OSError):
            s.process_photo(photo.pk)
        photo.refresh_from_db()
        assert photo.processing_status == status
    assert set(files) == {photo.upload_key, photo.original_key}
    monkeypatch.setattr(storage, "write", real)
    assert s.requeue_photo(photo).attempts == 0
    assert s.process_photo(photo.pk).processing_status == "ready"


def test_reprocess_removes_the_old_files(queued, files):
    first = s.process_photo(queued().pk)
    s.requeue_photo(first)
    second = s.process_photo(first.pk)
    assert second.processing_status == "ready" and second.original_key == first.original_key
    assert first.thumb_key not in files and second.thumb_key in files and len(files) == 5


def test_photo_deleted_while_processing_leaves_no_files(queued, files, monkeypatch):
    photo = queued()
    real = s.render

    def slow(*args):
        Photo.objects.filter(pk=photo.pk).update(visibility="deleted")
        return real(*args)

    monkeypatch.setattr(s, "render", slow)
    s.process_photo(photo.pk)
    assert set(files) == {photo.upload_key}


def test_visible_photo_is_not_reprocessed(shop):
    photo = shop.album(shop.event(), photos=1).photos.get()
    with pytest.raises(InvalidTransition):
        s.requeue_photo(photo)


# --- 撮影日時 ---

def shot(taken, offset=None):
    fields = {"exif__ifd2__DateTimeOriginal": f"{taken} ({taken}, ASCII, 20 components, 20 bytes)"}
    if offset:
        fields["exif__ifd2__OffsetTimeOriginal"] = f"{offset} ({offset}, ASCII, 7 components, 7 bytes)"
    return jpeg(with_exif(flat([90, 140, 200]), **fields))


@pytest.mark.parametrize("taken, offset, expected", [
    ("2026:05:10 10:20:30", None, "2026-05-10T01:20:30+00:00"),  # 時差がなければ日本時間
    ("2026:05:10 10:20:30", "-05:00", "2026-05-10T15:20:30+00:00"),
    ("2026:05:10 10:20:30", "  :  ", "2026-05-10T01:20:30+00:00"),
    ("0000:00:00 00:00:00", None, None),
    ("0001:01:01 00:00:00", None, None),
    ("    :  :     :  :  ", None, None),
])
def test_taken_at_is_read_from_exif(taken, offset, expected):
    value = s.read_taken_at(shot(taken, offset))
    assert (value and value.astimezone(UTC).isoformat()) == expected


def test_photo_without_exif_has_no_taken_at():
    assert s.read_taken_at(jpeg(flat([1, 2, 3]))) is None


def test_taken_at_is_saved_but_not_left_in_the_outputs(queued, files):
    photo = s.process_photo(queued(shot("2026:05:10 10:20:30")).pk)
    assert photo.taken_at.isoformat() == "2026-05-10T10:20:30+09:00"
    for key in (photo.delivery_key, photo.preview_key, photo.thumb_key):
        assert b"2026:05:10" not in files[key]
