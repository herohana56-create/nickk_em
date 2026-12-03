"""Offline checks for authorization, double posting, crash recovery and migration."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
import urllib.error

from publisher import ACCOUNT, Meta, Problem, Queue, credentials, run_once, write_private

AT = datetime(2026, 12, 5, 0, 2, tzinfo=timezone.utc)


def review(text="Согласованный текст", external=None):
    return {"package_id": "test", "account": ACCOUNT, "timezone": "Asia/Vladivostok", "days": [{
        "date": "2026-12-05", "posts": [{"display_number": 1, "version": 1, "status": "APPROVED",
        "proposal": {"account": ACCOUNT, "text": text, "media": [], "publish_at": AT.isoformat()},
        "approval": {"approved_by_user": True, "text_approved": True, "media_approved": True,
                     "publication_time_approved": True, "approved_text": text, "approved_text_version": 1},
        "execution": external or {}}]}]}


class FakeMeta:
    def __init__(self):
        self.calls = []
        self.username = ACCOUNT
        self.available = 250
        self.fail_publish = False
        self.fail_create = False
        self.fail_read = False
        self.remote_text = "Согласованный текст"
        self.container_status = "FINISHED"

    def identity(self):
        self.calls.append("identity")
        return {"id": "123", "username": self.username}

    def quota(self, user_id):
        self.calls.append("quota")
        return self.available

    def create(self, user_id, text):
        self.calls.append("create")
        if self.fail_create:
            raise Problem("Network outcome unavailable")
        return {"id": "456"}

    def container(self, container_id):
        self.calls.append("container")
        return {"status": self.container_status}

    def publish(self, user_id, container_id):
        self.calls.append("publish")
        if self.fail_publish:
            raise Problem("Network outcome unavailable")
        return {"id": "789"}

    def post(self, remote_id):
        self.calls.append("post")
        if self.fail_read:
            raise Problem("Read unavailable")
        return {"id": "789", "username": ACCOUNT, "owner": {"id": "123"},
                "text": self.remote_text, "timestamp": AT.isoformat(), "media_type": "TEXT_POST",
                "permalink": f"https://www.threads.com/@{ACCOUNT}/post/verified"}


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.queue = Queue(self.root / "queue.sqlite3")
        self.api = FakeMeta()

    def tearDown(self):
        self.queue.close()
        self.temp.cleanup()

    def load(self, data=None):
        path = self.root / "review.json"
        path.write_text(json.dumps(data or review()))
        self.queue.import_review(path, clock=lambda: AT - timedelta(days=1))
        return self.queue.rows()[0]

    def arm(self, data=None):
        row = self.load(data)
        self.queue.activate(row["id"], row["fingerprint"], clock=lambda: AT - timedelta(days=1))
        return row["id"]

    def tick(self, at=AT):
        return run_once(self.queue, self.api, "123", live=True, enabled=True, clock=lambda: at)

    def test_import_is_staged_and_dry_run_makes_no_api_calls(self):
        row = self.load()
        self.assertEqual(row["status"], "STAGED")
        run_once(self.queue, self.api, "123", clock=lambda: AT)
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.queue.get(row["id"])["status"], "STAGED")

    def test_false_approval_fails_closed(self):
        for field in ("approved_by_user", "text_approved", "media_approved", "publication_time_approved"):
            data = review()
            data["days"][0]["posts"][0]["approval"][field] = False
            with self.assertRaises(Problem):
                self.load(data)
        self.assertEqual(len(self.queue.rows()), 0)

    def test_changed_approved_text_rejected(self):
        data = review()
        data["days"][0]["posts"][0]["proposal"]["text"] = "Different"
        with self.assertRaises(Problem):
            self.load(data)

    def test_images_are_rejected_not_silently_dropped(self):
        data = review()
        data["days"][0]["posts"][0]["proposal"]["media"] = ["https://example.com/image.jpg"]
        with self.assertRaises(Problem):
            self.load(data)

    def test_external_pending_requires_cancellation_evidence(self):
        row = self.load(review(external={"metricool_post_id": "999", "scheduled": True}))
        self.assertEqual(row["status"], "EXTERNAL_QUEUE")
        with self.assertRaises(Problem):
            self.queue.activate(row["id"], row["fingerprint"], clock=lambda: AT - timedelta(days=1))

    def test_wrong_fingerprint_cannot_activate(self):
        row = self.load()
        with self.assertRaises(Problem):
            self.queue.activate(row["id"], "wrong", clock=lambda: AT - timedelta(days=1))

    def test_no_automatic_catchup(self):
        key = self.arm()
        self.tick(AT + timedelta(hours=1))
        self.assertEqual(self.queue.get(key)["status"], "EXPIRED")
        self.assertNotIn("create", self.api.calls)

    def test_live_switch_required(self):
        self.arm()
        with self.assertRaises(Problem):
            run_once(self.queue, self.api, "123", live=True, clock=lambda: AT)
        self.assertEqual(self.api.calls, [])

    def test_wrong_account_blocks_all_writes(self):
        self.arm()
        self.api.username = "someone_else"
        with self.assertRaises(Problem):
            self.tick()
        self.assertNotIn("create", self.api.calls)

    def test_quota_exhaustion_blocks_creation(self):
        key = self.arm()
        self.api.available = 0
        self.tick()
        self.assertEqual(self.queue.get(key)["status"], "ERROR")
        self.assertNotIn("create", self.api.calls)

    def test_prepare_before_due_but_do_not_publish_early(self):
        key = self.arm()
        self.tick(AT - timedelta(seconds=50))
        self.tick(AT - timedelta(seconds=1))
        self.assertEqual(self.queue.get(key)["status"], "CREATED")
        self.assertNotIn("publish", self.api.calls)
        self.tick()
        self.assertEqual(self.queue.get(key)["status"], "PUBLISHED")
        self.tick()
        self.assertEqual(self.api.calls.count("publish"), 1)

    def test_publish_timeout_is_never_automatically_retried(self):
        key = self.arm()
        self.tick()
        self.api.fail_publish = True
        self.tick()
        self.tick()
        self.assertEqual(self.queue.get(key)["status"], "UNCERTAIN")
        self.assertEqual(self.api.calls.count("publish"), 1)

    def test_create_timeout_is_never_automatically_retried(self):
        key = self.arm()
        self.api.fail_create = True
        self.tick()
        self.tick()
        self.assertEqual(self.queue.get(key)["status"], "UNCERTAIN")
        self.assertEqual(self.api.calls.count("create"), 1)

    def test_crash_during_publish_does_not_republish(self):
        key = self.arm()
        self.queue.change(key, "PUBLISHING", container_id="456")
        self.tick()
        self.assertEqual(self.queue.get(key)["status"], "UNCERTAIN")
        self.assertNotIn("publish", self.api.calls)

    def test_failed_verification_retries_only_read(self):
        key = self.arm()
        self.tick()
        self.api.fail_read = True
        self.tick()
        self.assertEqual(self.queue.get(key)["status"], "VERIFYING")
        self.api.fail_read = False
        self.tick()
        self.assertEqual(self.queue.get(key)["status"], "PUBLISHED")
        self.assertEqual(self.api.calls.count("publish"), 1)

    def test_wrong_remote_text_cannot_be_marked_published(self):
        key = self.arm()
        self.tick()
        self.api.remote_text = "not approved"
        self.tick()
        self.assertEqual(self.queue.get(key)["status"], "VERIFYING")
        self.assertIsNone(self.queue.get(key)["url"])

    def test_already_published_container_not_republished(self):
        key = self.arm()
        self.tick()
        self.api.container_status = "PUBLISHED"
        self.tick()
        self.assertNotIn("publish", self.api.calls)
        self.assertEqual(self.queue.get(key)["status"], "UNCERTAIN")

    def test_reimport_never_rearms_an_uncertain_post(self):
        key = self.arm()
        self.queue.change(key, "UNCERTAIN")
        self.load()
        self.assertEqual(self.queue.get(key)["status"], "UNCERTAIN")

    def test_published_external_never_activated(self):
        row = self.load(review(external={"published": True, "network_post_id": "789"}))
        with self.assertRaises(Problem):
            self.queue.activate(row["id"], row["fingerprint"], clock=lambda: AT - timedelta(days=1))

    def test_import_rollback_on_conflict(self):
        self.load()
        data = review("Changed")
        with self.assertRaises(Problem):
            self.load(data)
        self.assertEqual(len(self.queue.rows()), 1)

    def test_private_credentials_and_atomic_refresh_storage(self):
        path = self.root / "credentials.json"
        write_private(path, {"access_token": "secret", "account": ACCOUNT, "user_id": "123", "expires_at": (AT + timedelta(days=30)).isoformat()})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(credentials(path, clock=lambda: AT)["user_id"], "123")
        path.chmod(0o644)
        with self.assertRaises(Problem):
            credentials(path, clock=lambda: AT)

    def test_parallel_executor_is_blocked(self):
        second = Queue(self.root / "queue.sqlite3")
        try:
            with self.queue.lock():
                with self.assertRaises(Problem):
                    with second.lock():
                        self.fail("Concurrent writer obtained the queue lock")
        finally:
            second.close()

    def test_network_exception_does_not_expose_token(self):
        class BrokenOpener:
            def open(self, request, timeout):
                raise urllib.error.URLError(request.full_url)
        api = Meta("never-print-this-token")
        api.opener = BrokenOpener()
        with self.assertRaises(Problem) as captured:
            api.identity()
        self.assertNotIn("never-print-this-token", str(captured.exception))

    def test_import_is_atomic_when_later_record_conflicts(self):
        self.load()
        data = review("Changed")
        new = review("New post")["days"][0]["posts"][0]
        new["display_number"] = 2
        data["days"][0]["posts"].insert(0, new)
        with self.assertRaises(Problem):
            self.load(data)
        self.assertEqual(len(self.queue.rows()), 1)

    def test_real_review_packages_are_importable_without_activation(self):
        repo = Path(__file__).resolve().parents[2]
        for name in ("threads-review-2026-11-25-27-v1.json", "threads-review-2026-11-28-12-01-v1.json"):
            self.queue.import_review(repo / ".agents/handoffs" / name)
        self.assertEqual(len(self.queue.rows()), 35)
        self.assertTrue(all(r["status"] not in ("READY", "CREATED") for r in self.queue.rows()))


if __name__ == "__main__":
    unittest.main()
