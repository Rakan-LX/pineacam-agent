from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import stat
import tempfile
from threading import Barrier
import unittest

from native.video import Clip
from tools.video import MediaCapacityError, MediaStore


# These tokens exercise the retention layer's file transport. Decode is tested separately.
VIDEO = b"\0\0\0\x18ftypmp42" + b"video-data" * 4
COVER = b"\xff\xd8\xff\xe0" + b"image-data" * 4
CLIP = Clip("visit-a", 1, 480, 492, True, True, (b"encoded frame",), ())


class MediaStoreTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.directory / "private-media"
        self.video = self.directory / "synthetic.mp4"
        self.cover = self.directory / "synthetic.jpg"
        self.video.write_bytes(VIDEO)
        self.cover.write_bytes(COVER)
        self.wall = 10_000
        self.monotonic = 500
        self.allowed = {
            ("grant-a", "visit-a", "read"),
            ("grant-a", "visit-a", "write"),
            ("grant-a", "visit-b", "read"),
            ("grant-a", "visit-b", "write"),
            ("grant-b", "visit-a", "read"),
            ("grant-b", "visit-a", "write"),
        }

    def new_store(self, max_bytes=4096, authorize=None):
        return MediaStore(
            self.root, authorize=authorize or (lambda *request: request in self.allowed),
            max_bytes=max_bytes, retention_seconds=80, clock=lambda: self.wall,
            monotonic=lambda: self.monotonic,
        )

    def test_persistent_copied_assets_return_only_with_the_original_live_scope(self):
        store = self.new_store()
        record = store.put_clip("grant-a", CLIP, self.video, self.cover)
        other = store.put_image("grant-b", "visit-a", self.cover)
        self.assertEqual(record.visit_id, "visit-a")
        self.assertEqual((record.started_at, record.ended_at), (9_980, 9_992))
        self.assertEqual((record.expires_at, record.size, record.incomplete),
                         (10_080, len(VIDEO) + len(COVER), True))
        self.assertNotEqual(other.ref, record.ref)
        # Replaying the same part is idempotent and must not create a second asset.
        self.assertEqual(store.put_clip("grant-a", CLIP, self.video, self.cover), record)
        self.video.unlink()
        self.cover.unlink()
        reopened = self.new_store()
        self.assertEqual(reopened.list("grant-a", "visit-a"), (record,))
        attachment = reopened.attachment("grant-a", "visit-a", record.ref)
        self.assertIsNotNone(attachment)
        self.assertEqual(attachment.kind, "video")
        self.assertEqual(attachment.path.read_bytes(), VIDEO)
        self.assertEqual(attachment.cover.read_bytes(), COVER)
        self.assertTrue(attachment.path.is_relative_to(self.root))
        self.assertTrue(attachment.cover.is_relative_to(self.root))
        if os.name == "posix":
            for path in (self.root, attachment.path.parent, attachment.path, attachment.cover):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0)

        self.assertEqual(reopened.list("grant-b", "visit-a"), (other,))
        self.assertEqual(reopened.list("grant-a", "visit-b"), ())
        for grant, visit, ref in [
            ("grant-b", "visit-a", record.ref),
            ("grant-a", "visit-b", record.ref),
            ("grant-a", "visit-a", other.ref),
            ("grant-a", "visit-a", "../outside.jpg"),
        ]:
            with self.subTest(grant=grant, visit=visit, ref=ref):
                self.assertIsNone(reopened.attachment(grant, visit, ref))
        self.allowed.remove(("grant-a", "visit-a", "read"))
        self.assertEqual(reopened.list("grant-a", "visit-a"), ())
        self.assertIsNone(reopened.attachment("grant-a", "visit-a", record.ref))
        self.assertIsNotNone(reopened.attachment("grant-b", "visit-a", other.ref))

    def test_quota_cleanup_expires_at_exact_boundary_and_releases_space(self):
        size = len(VIDEO) + len(COVER)
        store = self.new_store(max_bytes=size)
        record = store.put_clip("grant-a", CLIP, self.video, self.cover, expires_at=10_005)
        attachment = store.attachment("grant-a", "visit-a", record.ref)
        with self.assertRaises(MediaCapacityError):
            store.put_image("grant-a", "visit-b", self.cover)
        self.assertEqual(store.list("grant-a", "visit-b"), ())

        self.wall = 10_004.999
        self.assertEqual(store.cleanup(), 0)
        self.assertIsNotNone(store.attachment("grant-a", "visit-a", record.ref))
        self.wall = 10_005
        self.assertIsNone(store.attachment("grant-a", "visit-a", record.ref))
        self.assertEqual(store.list("grant-a", "visit-a"), ())
        self.assertEqual(store.cleanup(), 1)
        self.assertFalse(attachment.path.exists())
        self.assertFalse(attachment.cover.exists())
        next_record = store.put_image("grant-a", "visit-b", self.cover, expires_at=10_999)
        self.assertEqual(next_record.expires_at, 10_085)
        self.assertEqual(store.cleanup(), 0)

    def test_partial_write_does_not_publish_or_spend_quota(self):
        store = self.new_store(max_bytes=len(VIDEO) + len(COVER) - 1)
        with self.assertRaises(MediaCapacityError):
            store.put_clip("grant-a", CLIP, self.video, self.cover)
        self.assertEqual(store.list("grant-a", "visit-a"), ())
        record = store.put_image("grant-a", "visit-a", self.cover)
        attachment = store.attachment("grant-a", "visit-a", record.ref)
        self.assertEqual(list(attachment.path.parent.iterdir()), [attachment.path])

    def test_authorization_revoked_during_write_does_not_publish_an_asset(self):
        write_checks = iter((True, True, False))
        store = self.new_store(
            max_bytes=len(COVER),
            authorize=lambda *request: (
                next(write_checks, True) if request[-1] == "write" else True
            ),
        )
        with self.assertRaises(PermissionError):
            store.put_image("grant-a", "visit-a", self.cover)
        self.assertEqual(store.list("grant-a", "visit-a"), ())
        result = store.put_image("grant-a", "visit-b", self.cover)
        attachment = store.attachment("grant-a", "visit-b", result.ref)
        self.assertEqual(list(attachment.path.parent.iterdir()), [attachment.path])
        self.allowed.remove(("grant-a", "visit-a", "write"))
        with self.assertRaises(PermissionError):
            self.new_store().put_image("grant-a", "visit-a", self.cover)

    def test_concurrent_writes_share_one_persistent_quota(self):
        first = self.new_store(max_bytes=len(COVER))
        second = self.new_store(max_bytes=len(COVER))
        start = Barrier(2)

        def publish(store, visit):
            start.wait(timeout=4)
            try:
                return store.put_image("grant-a", visit, self.cover)
            except MediaCapacityError:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(publish, store, visit) for store, visit in (
                (first, "visit-a"), (second, "visit-b"),
            )]
            records = [result for future in futures if (result := future.result(timeout=8))]
        self.assertEqual(len(records), 1)
        retained = first.list("grant-a", "visit-a") + second.list("grant-a", "visit-b")
        self.assertEqual(retained, tuple(records))

    @unittest.skipUnless(os.name == "posix", "POSIX link behavior")
    def test_link_is_neither_copied_in_nor_returned_from_private_storage(self):
        store = self.new_store()
        link = self.directory / "alias.jpg"
        link.symlink_to(self.cover)
        with self.assertRaises(ValueError):
            store.put_image("grant-a", "visit-a", link)
        record = store.put_image("grant-a", "visit-a", self.cover)
        attachment = store.attachment("grant-a", "visit-a", record.ref)
        attachment.path.unlink()
        attachment.path.symlink_to(self.cover)
        self.assertIsNone(store.attachment("grant-a", "visit-a", record.ref))
        self.assertEqual(store.list("grant-a", "visit-a"), ())
        self.assertEqual(self.cover.read_bytes(), COVER)
