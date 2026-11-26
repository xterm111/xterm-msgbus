import json
import os
import stat
import time
import unittest
from unittest import mock

import support

from xterm_msgbus.spool import CorruptRecord, QueueFull, Spool


class SpoolTests(support.BusTestCase):
    def spool(self) -> Spool:
        spool = Spool(str(self.spool_dir))
        spool.setup()
        return spool

    def age(self, path, days):
        past = time.time() - days * 86400
        os.utime(path, (past, past))

    def test_setup_creates_layout_and_cleans_tmp(self):
        self.spool()
        leftover = self.spool_dir / "tmp" / "half.json"
        leftover.write_text("{")
        self.spool()
        for name in ("tmp", "pending", "failed", "corrupt"):
            self.assertTrue((self.spool_dir / name).is_dir(), name)
        self.assertEqual(self.files("tmp"), [])

    def test_enqueue_load_update_complete(self):
        spool = self.spool()
        record = self.make_record(text="caf\u00e9 \U0001F600")
        spool.enqueue(record, 10)
        path = self.spool_dir / "pending" / f"{record['id']}.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.files("tmp"), [])
        self.assertEqual(spool.load(record["id"]), record)
        self.assertEqual(spool.count_pending(), 1)

        record["deliveries"]["fake"]["attempts"] = 3
        spool.update(record)
        self.assertEqual(spool.load(record["id"])["deliveries"]["fake"]["attempts"], 3)
        spool.complete(record["id"])
        self.assertEqual(spool.count_pending(), 0)

    def test_fail_moves_to_dead_letters(self):
        spool = self.spool()
        record = self.make_record()
        spool.enqueue(record, 10)
        spool.fail(record["id"])
        self.assertEqual(self.files("pending"), [])
        self.assertEqual(self.files("failed"), [f"{record['id']}.json"])
        self.assertEqual(spool.count_failed(), 1)

    def test_queue_full(self):
        spool = self.spool()
        spool.enqueue(self.make_record(), 2)
        spool.enqueue(self.make_record(), 2)
        with self.assertRaises(QueueFull) as caught:
            spool.enqueue(self.make_record(), 2)
        self.assertEqual(caught.exception.pending, 2)
        self.assertEqual(spool.count_pending(), 2)

    def test_failed_write_leaves_nothing_behind(self):
        spool = self.spool()
        for target in ("os.replace", "os.fsync"):
            with self.subTest(target=target):
                with mock.patch(target, side_effect=OSError(28, "No space left")):
                    with self.assertRaises(OSError):
                        spool.enqueue(self.make_record(), 10)
                self.assertEqual(self.files("tmp"), [])
                self.assertEqual(self.files("pending"), [])

    def test_corrupt_files_are_moved_not_deleted(self):
        spool = self.spool()
        good = self.make_record()
        spool.enqueue(good, 100)

        def broken(change):
            record = self.make_record()
            change(record)
            return record

        def delivery(key, value):
            return lambda r: r["deliveries"]["fake"].__setitem__(key, value)

        variants = [
            broken(lambda r: r.pop("subject")),
            broken(lambda r: r.pop("deliveries")),
            broken(lambda r: r.__setitem__("deliveries", {})),
            broken(lambda r: r.__setitem__("deliveries", [])),
            broken(lambda r: r.__setitem__("deliveries", {"fake": None})),
            broken(delivery("state", "unknown")),
            broken(delivery("attempts", -1)),
            broken(delivery("next_attempt_at", "soon")),
            broken(lambda r: r["deliveries"]["fake"].pop("remote_id")),
            broken(lambda r: r.__setitem__("severity", "loud")),
            broken(lambda r: r.__setitem__("silent", "no")),
            broken(lambda r: r.__setitem__("created_at", None)),
            broken(lambda r: r.__setitem__("v", 2)),
            broken(lambda r: r.__setitem__("text", "\ud800")),
        ]
        bad_names = [f"{self.seed(record)}.json" for record in variants]
        pending = self.spool_dir / "pending"
        (pending / "garbage.json").write_bytes(b"\xff{not json")
        (pending / "list.json").write_text("[]")
        (pending / "renamed.json").write_text(json.dumps(good))
        bad_names += ["garbage.json", "list.json", "renamed.json"]
        for name in bad_names:
            self.age(pending / name, 365)

        self.assertEqual([record["id"] for record in spool.load_all()], [good["id"]])
        spool.prune(30)  # quarantining restarts the retention clock
        self.assertEqual(self.files("corrupt"), sorted(bad_names))
        self.assertEqual(self.files("pending"), [f"{good['id']}.json"])
        events = self.logs.events("spool_corrupt")
        self.assertEqual(sorted(event["file"] for event in events), sorted(bad_names))
        self.assertTrue(all(event["level"] == "error" and event["error"] for event in events))

    def test_load_single_corrupt(self):
        spool = self.spool()
        (self.spool_dir / "pending" / "x.json").write_text("{")
        with self.assertRaises(CorruptRecord):
            spool.load("x")

    def test_prune_by_age(self):
        spool = self.spool()
        for subdir in ("failed", "corrupt", "pending"):
            for name, days in (("old", 31), ("new", 29)):
                path = self.spool_dir / subdir / f"{name}.json"
                path.write_text("{}")
                self.age(path, days)
        spool.prune(30)
        self.assertEqual(self.files("failed"), ["new.json"])
        self.assertEqual(self.files("corrupt"), ["new.json"])
        self.assertEqual(self.files("pending"), ["new.json", "old.json"])  # never pruned

    def test_unusable_spool_does_not_raise(self):
        blocker = self.tmp / "blocker"
        blocker.write_text("a file where the directory should be")
        spool = Spool(str(blocker))
        spool.setup()
        spool.prune(30)
        self.assertEqual(spool.load_all(), [])
        self.assertFalse(spool.writable())
        self.assertEqual(spool.count_failed(), 0)
        self.assertTrue(self.logs.events("spool_error", operation="setup"))

    def test_writable_follows_pending_dir(self):
        spool = self.spool()
        self.assertTrue(spool.writable())
        # Removing the directory works as a fault even when running as root.
        (self.spool_dir / "pending").rmdir()
        self.assertFalse(spool.writable())


if __name__ == "__main__":
    unittest.main()
