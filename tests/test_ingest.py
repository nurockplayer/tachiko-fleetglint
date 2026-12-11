import contextlib
import gzip
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fleetglint import cli, config, ingest, query, schema, store
from fleetglint.adapters.base import ScanResult
from fleetglint.adapters.claude_code import ClaudeCodeAdapter
from fleetglint.adapters.codex import CodexAdapter
from fleetglint.adapters.harness import HarnessAdapter

BASE = datetime(2026, 11, 6, 3, 0, tzinfo=timezone.utc)
RECORD_TYPES = {"run", "job", "inbox_item", "session"}


def stamp(**delta):
    return (BASE + timedelta(**delta)).isoformat()


def run(id="r1", state="running", source_id="s@host", updated_at=None, **extra):
    record = {"v": 1, "type": "run", "id": id, "source_id": source_id,
              "updated_at": updated_at or stamp(), "state": state, "agent": "codex-cli"}
    record.update(extra)
    return record


def job(id="j1", state="running", source_id="s@host", updated_at=None, **extra):
    record = {"v": 1, "type": "job", "id": id, "source_id": source_id,
              "updated_at": updated_at or stamp(), "state": state,
              "command_summary": "orb-test"}
    record.update(extra)
    return record


def inbox(id="i1", state="open", source_id="s@host", updated_at=None, subject=None, **extra):
    record = {"v": 1, "type": "inbox_item", "id": id, "source_id": source_id,
              "updated_at": updated_at or stamp(), "state": state, "role_id": "lead",
              "kind": "run_finished", "created_at": updated_at or stamp(),
              "subject": subject or {"type": "run", "id": "r1"}}
    record.update(extra)
    return record


def session(id="s1", state="unknown", source_id="s@host", updated_at=None, **extra):
    record = {"v": 1, "type": "session", "id": id, "source_id": source_id,
              "updated_at": updated_at or stamp(), "state": state, "agent": "claude-code",
              "last_activity_at": updated_at or stamp()}
    record.update(extra)
    return record


def fake_validator(raw, expected_source_id):
    """The contract's validator shape, without depending on schema.py."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            record = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None, "invalid_json", "not JSON"
    else:
        record = raw
    if not isinstance(record, dict):
        return None, "schema", "not an object"
    if record.get("v") != 1:
        return None, "unsupported_version", "v must be 1"
    if record.get("type") not in RECORD_TYPES:
        return None, "unsupported_type", "unknown type"
    if record.get("source_id") != expected_source_id:
        return None, "source_mismatch", "source_id does not match the source"
    for key in ("id", "updated_at", "state"):
        if key not in record:
            return None, "schema", f"missing {key}"
    try:
        store.parse_timestamp(record["updated_at"])
    except ValueError:
        return None, "schema", "invalid updated_at"
    return record, None, None


class Clock:
    def __init__(self, value=BASE):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, **delta):
        self.value += timedelta(**delta)


class FakeAdapter:
    def __init__(self, source_id="tool@host", records=(), status="ok", detail=None,
                 available=True):
        self.source_id = source_id
        self.allowed_roots = []
        self.records = list(records)
        self.status = status
        self.detail = detail
        self.available_flag = available

    def available(self):
        return self.available_flag

    def scan(self, now):
        return ScanResult(self.status, self.detail, list(self.records))


class IngestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.root = self.dir / "sources"
        self.root.mkdir()
        cfg = config.Config()
        cfg.roots = [self.root]
        cfg.db_path = self.dir / "db.sqlite"
        self.cfg = cfg
        self.clock = Clock()
        self.conn = store.open_db(cfg.db_path)
        self.addCleanup(self.conn.close)
        self.ing = ingest.Ingestor(self.conn, cfg, validator=fake_validator, clock=self.clock)

    # --- helpers ----------------------------------------------------------

    def source_dir(self, source_id="s@host"):
        path = self.root / source_id
        path.mkdir(exist_ok=True)
        return path

    def write_segment(self, records, seq=1, source_id="s@host", gz=False):
        directory = self.source_dir(source_id)
        name = f"{seq:010d}.ndjson" + (".gz" if gz else "")
        data = "".join(json.dumps(record) + "\n" for record in records)
        path = directory / name
        if gz:
            path.write_bytes(gzip.compress(data.encode("utf-8")))
        else:
            path.write_text(data, encoding="utf-8")
        return path

    def segment_path(self, seq=1, source_id="s@host", gz=False):
        name = f"{seq:010d}.ndjson" + (".gz" if gz else "")
        return self.source_dir(source_id) / name

    def history_count(self):
        return self.conn.execute("SELECT count(*) FROM history").fetchone()[0]

    def status(self, source_id="s@host"):
        row = store.get_source(self.conn, source_id)
        return row["status"] if row else None

    # --- NDJSON -----------------------------------------------------------

    def test_ingests_segments_and_builds_read_model(self):
        first, second = run(state="running"), run(state="done", updated_at=stamp(minutes=5))
        self.write_segment([first, inbox()], seq=1)
        self.write_segment([second], seq=2)
        self.ing.scan_roots()

        latest = store.get_latest(self.conn, "s@host", "run", "r1")
        self.assertEqual(latest["state"], "done")
        self.assertEqual((latest["seq"], latest["byte_offset"]), (2, self.segment_path(2).stat().st_size))
        self.assertEqual(self.history_count(), 3)
        self.assertEqual(store.get_latest(self.conn, "s@host", "inbox_item", "i1")["state"], "open")
        checkpoint = store.get_checkpoint(self.conn, "s@host")
        self.assertEqual((checkpoint["seq"], checkpoint["byte_offset"]),
                         (2, self.segment_path(2).stat().st_size))
        source = store.get_source(self.conn, "s@host")
        self.assertEqual((source["kind"], source["status"], source["root"]),
                         ("ndjson", "ok", str(self.root)))
        self.assertEqual(source["last_record_at"], stamp(minutes=5))
        refs = self.conn.execute("SELECT * FROM refs ORDER BY rel").fetchall()
        self.assertEqual([(row["rel"], row["to_type"], row["to_id"]) for row in refs],
                         [("subject", "run", "r1")])

        self.ing.scan_roots()
        self.assertEqual(self.history_count(), 3)

    def test_incomplete_trailing_line_waits(self):
        first = run(state="running")
        second = run(id="r2", updated_at=stamp(minutes=1))
        complete = json.dumps(first) + "\n"
        self.segment_path().write_text(complete + json.dumps(second)[:12], encoding="utf-8")
        self.ing.scan_roots()
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r1"))
        self.assertIsNone(store.get_latest(self.conn, "s@host", "run", "r2"))
        self.assertEqual(store.get_checkpoint(self.conn, "s@host")["byte_offset"], len(complete))

        with open(self.segment_path(), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(second)[12:] + "\n")
        self.ing.scan_roots()
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r2"))

    def test_unterminated_line_in_a_closed_segment_is_quarantined_once(self):
        first = run(state="running")
        second = run(id="r2", state="running", updated_at=stamp(minutes=1))
        partial = json.dumps(run(id="r3", state="running", updated_at=stamp(minutes=2)))[:17]
        self.segment_path(1).write_text(json.dumps(first) + "\n" + partial, encoding="utf-8")
        self.write_segment([second], seq=2)
        self.ing.scan_roots()

        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r1"))
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r2"))
        self.assertIsNone(store.get_latest(self.conn, "s@host", "run", "r3"))
        rows = store.quarantine_for(self.conn, "s@host")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["seq"], rows[0]["reason"], rows[0]["detail"]),
                         (1, "invalid_json", "unterminated line in a closed segment"))
        self.assertTrue(rows[0]["excerpt"])
        self.assertEqual(store.get_checkpoint(self.conn, "s@host")["seq"], 2)

        self.ing.scan_roots()
        self.assertEqual(len(store.quarantine_for(self.conn, "s@host")), 1)
        self.assertEqual(self.history_count(), 2)

    # --- real validator ---------------------------------------------------

    def real_ingestor(self):
        return ingest.Ingestor(self.conn, self.cfg, clock=self.clock)

    def test_real_validator_ingests_a_valid_record(self):
        self.write_segment([run(id="r1", started_at=stamp())])
        self.real_ingestor().scan_roots()
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r1"))
        self.assertEqual(store.quarantine_for(self.conn, "s@host"), [])

    def test_real_validator_quarantines_malformed_json(self):
        self.segment_path().write_bytes(
            b'{"v": 1\n' + (json.dumps(run(id="r1", started_at=stamp())) + "\n").encode())
        self.real_ingestor().scan_roots()
        rows = store.quarantine_for(self.conn, "s@host")
        self.assertEqual([row["reason"] for row in rows], ["invalid_json"])
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r1"))

    def test_real_validator_quarantines_a_wrong_source_id(self):
        self.write_segment([run(id="r1", source_id="other@host", started_at=stamp())])
        self.real_ingestor().scan_roots()
        rows = store.quarantine_for(self.conn, "s@host")
        self.assertEqual([row["reason"] for row in rows], ["source_mismatch"])
        self.assertIsNone(store.get_latest(self.conn, "s@host", "run", "r1"))

    def test_real_validator_quarantines_an_oversize_line_and_keeps_reading(self):
        big = b"x" * (5 * 1024 * 1024)
        valid = (json.dumps(run(id="r1", started_at=stamp())) + "\n").encode()
        path = self.segment_path()
        path.write_bytes(big + b"\n" + valid)
        self.real_ingestor().scan_roots()
        rows = store.quarantine_for(self.conn, "s@host")
        self.assertEqual([row["reason"] for row in rows], ["too_large"])
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r1"))
        self.assertEqual(store.get_checkpoint(self.conn, "s@host")["byte_offset"],
                         path.stat().st_size)

    # --- bounded lines ----------------------------------------------------

    def test_iter_lines_clips_an_overlong_line(self):
        path = self.dir / "big.ndjson"
        path.write_bytes(b"a" * (5 * 1024 * 1024) + b"\ntail")
        lines = list(ingest._iter_lines(path, False, 0))
        self.assertEqual(len(lines), 1)
        raw, end = lines[0]
        self.assertEqual(len(raw), schema.MAX_LINE_BYTES + 1)
        self.assertEqual(end, 5 * 1024 * 1024 + 1)

    def test_an_overlong_line_split_across_appends_is_quarantined_once(self):
        path = self.segment_path()
        path.write_bytes(b"x" * (5 * 1024 * 1024))
        ingestor = self.real_ingestor()
        ingestor.scan_roots()
        self.assertEqual(store.quarantine_for(self.conn, "s@host"), [])
        self.assertEqual(store.get_checkpoint(self.conn, "s@host")["byte_offset"], 0)

        valid = (json.dumps(run(id="r1", started_at=stamp())) + "\n").encode()
        with open(path, "ab") as handle:
            handle.write(b"y" * 1024 + b"\n" + valid)
        ingestor.scan_roots()
        rows = store.quarantine_for(self.conn, "s@host")
        self.assertEqual([row["reason"] for row in rows], ["too_large"])
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r1"))
        self.assertEqual(store.get_checkpoint(self.conn, "s@host")["byte_offset"],
                         path.stat().st_size)

    def test_iter_lines_streams_a_compressed_segment_from_an_offset(self):
        path = self.dir / "seg.ndjson.gz"
        overlong = b"x" * (5 * 1024 * 1024) + b"\n"
        path.write_bytes(gzip.compress(overlong + b"tail\n"))
        raw, end = next(iter(ingest._iter_lines(path, True, 0)))
        self.assertEqual(len(raw), schema.MAX_LINE_BYTES + 1)
        self.assertEqual(end, 5 * 1024 * 1024 + 1)
        self.assertEqual(list(ingest._iter_lines(path, True, end)), [(b"tail", end + 5)])
        self.assertEqual(list(ingest._iter_lines(path, True, end + 5)), [])
        with self.assertRaises(ingest._Discontinuity):
            list(ingest._iter_lines(path, True, end + 6))

    # --- vanished directories ---------------------------------------------

    def test_a_vanished_source_directory_is_a_discontinuity_and_reset_recovers(self):
        self.write_segment([run(id="r1")])
        self.ing.scan_roots()
        shutil.rmtree(self.source_dir())
        self.ing.scan_roots()
        source = store.get_source(self.conn, "s@host")
        self.assertEqual((source["status"], source["detail"]),
                         ("discontinuity", "source directory is missing"))

        self.write_segment([run(id="r1")])
        self.ing.reset_source("s@host")
        self.assertEqual(self.status(), "ok")
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r1"))

    def test_a_vanished_root_marks_its_sources(self):
        self.write_segment([run(id="r1")])
        self.ing.scan_roots()
        shutil.rmtree(self.root)
        self.ing.scan_roots()
        source = store.get_source(self.conn, "s@host")
        self.assertEqual((source["status"], source["detail"]),
                         ("discontinuity", "source directory is missing"))

    def test_a_vanished_directory_after_retention_is_not_a_discontinuity(self):
        self.write_segment([run(id="r1", state="done")], seq=1)
        self.write_segment([run(id="r2", state="done", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        store.set_meta(self.conn, "retention_deleted:s@host", "2")
        self.conn.execute("DELETE FROM segments WHERE source_id = 's@host'")
        shutil.rmtree(self.source_dir())
        self.ing.scan_roots()
        self.assertEqual(self.status(), "ok")

    def test_a_vanished_demo_directory_removes_the_source(self):
        self.write_segment([run(id="r1", source_id="demo@fleetglint")],
                           source_id="demo@fleetglint")
        self.ing.scan_roots()
        self.assertIsNotNone(store.get_latest(self.conn, "demo@fleetglint", "run", "r1"))
        shutil.rmtree(self.source_dir("demo@fleetglint"))
        self.ing.scan_roots()
        self.assertIsNone(store.get_source(self.conn, "demo@fleetglint"))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM records WHERE source_id = 'demo@fleetglint'").fetchone()[0], 0)

    def test_removing_the_demo_source_clears_its_retention_markers(self):
        self.write_segment([run(id="r1", source_id="demo@fleetglint")],
                           source_id="demo@fleetglint")
        self.ing.scan_roots()
        store.set_meta(self.conn, "retired:demo@fleetglint:1", "{}")
        store.set_meta(self.conn, "retention_deleted:demo@fleetglint", "1")
        shutil.rmtree(self.source_dir("demo@fleetglint"))
        self.ing.scan_roots()
        self.assertIsNone(store.get_meta(self.conn, "retired:demo@fleetglint:1"))
        self.assertIsNone(store.get_meta(self.conn, "retention_deleted:demo@fleetglint"))

    def test_another_demo_named_source_is_kept_when_its_directory_vanishes(self):
        self.write_segment([run(id="r1", source_id="demo@host")], source_id="demo@host")
        self.ing.scan_roots()
        shutil.rmtree(self.source_dir("demo@host"))
        self.ing.scan_roots()
        self.assertEqual(store.get_source(self.conn, "demo@host")["status"], "discontinuity")
        self.assertIsNotNone(store.get_latest(self.conn, "demo@host", "run", "r1"))

    def test_a_missing_source_is_marked_once(self):
        self.write_segment([run(id="r1")])
        self.ing.scan_roots()
        shutil.rmtree(self.source_dir())
        self.ing.scan_roots()
        changes = self.conn.total_changes
        marked = store.get_source(self.conn, "s@host")["discontinuity_at"]
        self.ing.scan_roots()
        self.assertEqual(self.conn.total_changes, changes)
        self.assertEqual(store.get_source(self.conn, "s@host")["discontinuity_at"], marked)

    def test_all_segments_missing_is_a_discontinuity(self):
        self.write_segment([run()], seq=1)
        self.ing.scan_roots()
        self.segment_path(1).unlink()
        self.ing.scan_roots()
        self.assertEqual(self.status(), "discontinuity")
        self.assertIn("all segments are missing",
                      store.get_source(self.conn, "s@host")["detail"])

    def test_all_segments_missing_after_retention_is_not_a_discontinuity(self):
        self.write_segment([run(state="done")], seq=1)
        self.write_segment([run(id="r2", state="done", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        # Simulate a retention pass that recorded deleting the checkpointed segment too.
        store.set_meta(self.conn, "retention_deleted:s@host", "2")
        self.segment_path(1).unlink()
        self.segment_path(2).unlink()
        self.ing.scan_roots()
        self.assertEqual(self.status(), "ok")

    def test_crash_rolls_back_the_open_batch_without_loss_or_duplicates(self):
        self.assertEqual(self.ing.MAX_BATCH_LINES, 1000)
        self.assertEqual(self.ing.MAX_BATCH_BYTES, 4 * 1024 * 1024)
        records = [run(id=f"r{index}", updated_at=stamp(minutes=index)) for index in range(5)]
        self.write_segment(records)
        self.ing.max_batch_lines = 2

        calls = {"count": 0}

        def crash(record, seq, offset):
            calls["count"] += 1
            if calls["count"] == 3:
                raise RuntimeError("simulated crash")

        self.ing.line_hook = crash
        with self.assertRaises(RuntimeError):
            self.ing.scan_roots()
        self.assertEqual(self.history_count(), 2)
        self.assertEqual(store.get_checkpoint(self.conn, "s@host")["byte_offset"],
                         len((json.dumps(records[0]) + "\n" + json.dumps(records[1]) + "\n").encode()))

        self.ing.line_hook = None
        self.ing.scan_roots()
        self.assertEqual(self.history_count(), 5)
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r4"))
        self.ing.scan_roots()
        self.assertEqual(self.history_count(), 5)

    def test_truncation_is_a_discontinuity_and_reset_recovers(self):
        records = [run(id="r1"), run(id="r2", updated_at=stamp(minutes=1))]
        path = self.write_segment(records)
        self.ing.scan_roots()
        first_line = (json.dumps(records[0]) + "\n").encode()
        path.write_bytes(first_line + b'{"v": 1')
        self.ing.scan_roots()
        self.assertEqual(self.status(), "discontinuity")
        self.assertIn("truncated", store.get_source(self.conn, "s@host")["detail"])

        self.ing.reset_source("s@host")
        self.assertEqual(self.status(), "ok")
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r1"))
        self.assertIsNone(store.get_latest(self.conn, "s@host", "run", "r2"))
        self.assertEqual(store.get_source(self.conn, "s@host")["detail"], None)

    def test_replaced_prefix_is_a_discontinuity(self):
        first = json.dumps(run(id="r1"))
        second = json.dumps(run(id="r2", updated_at=stamp(minutes=1)))
        width = max(len(first), len(second))
        path = self.segment_path()
        path.write_text(first.ljust(width) + "\n", encoding="utf-8")
        self.ing.scan_roots()
        self.assertEqual(self.status(), "ok")
        path.write_text(second.ljust(width) + "\n", encoding="utf-8")
        self.ing.scan_roots()
        self.assertEqual(self.status(), "discontinuity")
        self.assertIn("replaced", store.get_source(self.conn, "s@host")["detail"])

    def test_replaced_inode_is_a_discontinuity(self):
        path = self.write_segment([run(id="r1")])
        self.ing.scan_roots()
        replacement = self.dir / "replacement.ndjson"
        replacement.write_bytes(path.read_bytes())
        os.replace(replacement, path)
        self.ing.scan_roots()
        self.assertEqual(self.status(), "discontinuity")
        self.assertIn("inode", store.get_source(self.conn, "s@host")["detail"])

    def test_changed_closed_segment_is_a_discontinuity(self):
        self.write_segment([run(id="r1")], seq=1)
        self.write_segment([run(id="r2", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        with open(self.segment_path(1), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(run(id="r3")) + "\n")
        self.ing.scan_roots()
        self.assertEqual(self.status(), "discontinuity")
        self.assertIn("changed", store.get_source(self.conn, "s@host")["detail"])

    def test_lower_segment_appearing_is_a_discontinuity(self):
        self.write_segment([run(id="r2")], seq=2)
        self.ing.scan_roots()
        self.assertEqual(self.status(), "ok")
        self.write_segment([run(id="r1")], seq=1)
        self.ing.scan_roots()
        self.assertEqual(self.status(), "discontinuity")
        self.assertIn("appeared", store.get_source(self.conn, "s@host")["detail"])

    def test_gap_before_ingestion_is_a_discontinuity(self):
        self.write_segment([run(id="r1")], seq=1)
        self.write_segment([run(id="r3")], seq=3)
        self.ing.scan_roots()
        self.assertEqual(self.status(), "discontinuity")
        self.assertIn("missing", store.get_source(self.conn, "s@host")["detail"])

    def test_compression_is_not_a_discontinuity(self):
        self.write_segment([run(id="r1")], seq=1)
        self.write_segment([run(id="r2", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        plain = self.segment_path(1)
        gz = self.segment_path(1, gz=True)
        gz.write_bytes(gzip.compress(plain.read_bytes()))
        plain.unlink()
        self.ing.scan_roots()
        self.assertEqual(self.status(), "ok")
        self.assertEqual(self.history_count(), 2)
        self.assertEqual(store.get_segment(self.conn, "s@host", 1)["compressed"], 1)

    def test_segments_missing_below_the_lowest_are_retention(self):
        self.write_segment([run(id="r2")], seq=2)
        self.write_segment([run(id="r3", updated_at=stamp(minutes=1))], seq=3)
        self.ing.scan_roots()
        self.assertEqual(self.status(), "ok")
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r2"))

    def test_symlinked_sources_and_segments_are_skipped(self):
        outside = self.dir / "outside"
        outside.mkdir()
        (outside / "0000000001.ndjson").write_text(json.dumps(run(source_id="link@host")) + "\n")
        os.symlink(outside, self.root / "link@host")
        (self.root / "Bad Name").mkdir()

        directory = self.source_dir()
        self.write_segment([run(id="r1")], seq=1)
        external = self.dir / "external.ndjson"
        external.write_text(json.dumps(run(id="r2")) + "\n")
        os.symlink(external, directory / "0000000002.ndjson")
        self.ing.scan_roots()

        link = store.get_source(self.conn, "link@host")
        self.assertIn("symlink", link["detail"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM records WHERE source_id = 'link@host'").fetchone()[0], 0)
        self.assertIsNone(store.get_source(self.conn, "Bad Name"))
        self.assertIn("symlink", store.get_source(self.conn, "s@host")["detail"])
        self.assertEqual(self.status(), "ok")
        self.assertEqual(self.history_count(), 1)

    def test_invalid_lines_are_quarantined_and_do_not_stop_the_batch(self):
        bad = [b"not json", json.dumps({"v": 2, "type": "run", "id": "r9",
                                        "source_id": "s@host", "updated_at": stamp(),
                                        "state": "running"}).encode(),
               json.dumps(run(source_id="other@host")).encode()]
        directory = self.source_dir()
        with open(directory / "0000000001.ndjson", "wb") as handle:
            for line in bad:
                handle.write(line + b"\n")
            handle.write(json.dumps(run(id="r1")).encode() + b"\n")
        self.ing.scan_roots()
        rows = store.quarantine_for(self.conn, "s@host")
        self.assertEqual({row["reason"] for row in rows},
                         {"invalid_json", "unsupported_version", "source_mismatch"})
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r1"))

    def test_session_observed_ts_uses_last_activity(self):
        activity = stamp(minutes=7)
        self.write_segment([session(updated_at=stamp(), last_activity_at=activity)])
        self.ing.scan_roots()
        row = store.get_latest(self.conn, "s@host", "session", "s1")
        self.assertEqual(row["observed_ts"], store.epoch(activity))

    # --- adapters ---------------------------------------------------------

    def adapter_ingestor(self, adapter):
        return ingest.Ingestor(self.conn, self.cfg, validator=fake_validator,
                               adapters=(adapter,), clock=self.clock)

    def test_duplicate_claude_transcripts_keep_one_current_session(self):
        projects = self.dir / "projects"
        session_id = "11111111-1111-4111-8111-111111111111"
        older = projects / "older" / f"{session_id}.jsonl"
        newer = projects / "newer" / f"{session_id}.jsonl"
        older.parent.mkdir(parents=True)
        newer.parent.mkdir()

        def append_title(path, title, seconds):
            timestamp = BASE + timedelta(seconds=seconds)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"type": "ai-title", "aiTitle": title,
                                         "sessionId": session_id,
                                         "timestamp": timestamp.isoformat()}) + "\n")
            os.utime(path, (timestamp.timestamp(), timestamp.timestamp()))

        append_title(older, "Older title", -2)
        append_title(newer, "Newer title", -1)
        ingestor = self.adapter_ingestor(ClaudeCodeAdapter(projects, hostname="host"))
        backend = query.QueryBackend(self.cfg)

        def board_sessions():
            return [(row["ref"]["id"], row["title"]) for row in backend.board(BASE)["sessions"]]

        ingestor.scan_adapters()
        initial_sessions = board_sessions()
        counts = [self.history_count()]
        for _ in range(3):
            ingestor.scan_adapters()
            counts.append(self.history_count())
        self.assertEqual((initial_sessions, board_sessions(), counts),
                         ([(session_id, "Newer title")], [(session_id, "Newer title")], [1] * 4))

        for path, title, seconds in ((older, "Older transcript updated", 0),
                                     (newer, "Newer transcript updated", 1)):
            append_title(path, title, seconds)
            self.clock.advance(seconds=1)
            ingestor.scan_adapters()
            self.assertEqual(board_sessions(), [(session_id, title)])
            self.assertEqual(self.history_count(), seconds + 2)

    def test_partial_append_keeps_current_claude_transcript(self):
        projects = self.dir / "projects"
        session_id = "11111111-1111-4111-8111-111111111111"
        older = projects / "older" / f"{session_id}.jsonl"
        newer = projects / "newer" / f"{session_id}.jsonl"

        def title_line(title, seconds):
            return json.dumps({"type": "ai-title", "aiTitle": title,
                               "sessionId": session_id, "timestamp": stamp(seconds=seconds)}) + "\n"

        for path, title, seconds in ((older, "Older title", -2), (newer, "Newer title", -1)):
            path.parent.mkdir(parents=True)
            path.write_text(title_line(title, seconds), encoding="utf-8")
            mtime = BASE.timestamp() + seconds
            os.utime(path, (mtime, mtime))

        ingestor = self.adapter_ingestor(ClaudeCodeAdapter(projects, hostname="host"))
        backend = query.QueryBackend(self.cfg)

        def board_and_history():
            return ([row["title"] for row in backend.board(BASE)["sessions"]], self.history_count())

        ingestor.scan_adapters()
        self.assertEqual(board_and_history(), (["Newer title"], 1))

        line = title_line("Completed title", 0)
        split = len(line) // 2
        with newer.open("a", encoding="utf-8") as handle:
            handle.write(line[:split])
        # A clock rollback changes the file's mtime before any line is complete.
        mtime = BASE.timestamp() - 3
        os.utime(newer, (mtime, mtime))
        ingestor.scan_adapters()
        self.assertEqual(board_and_history(), (["Newer title"], 1))

        with newer.open("a", encoding="utf-8") as handle:
            handle.write(line[split:])
        mtime = BASE.timestamp()
        os.utime(newer, (mtime, mtime))
        ingestor.scan_adapters()
        self.assertEqual(board_and_history(), (["Completed title"], 2))

    def claude_duplicate_fixture(self):
        projects = self.dir / "projects"
        session_id = "11111111-1111-4111-8111-111111111111"
        older = projects / "older" / f"{session_id}.jsonl"
        newer = projects / "newer" / f"{session_id}.jsonl"
        for path, title, seconds in ((older, "Older title", -2), (newer, "Newer title", -1)):
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"type": "ai-title", "aiTitle": title,
                                        "sessionId": session_id, "timestamp": stamp(seconds=seconds)})
                            + "\n", encoding="utf-8")
            mtime = BASE.timestamp() + seconds
            os.utime(path, (mtime, mtime))
        return projects, older, session_id

    def test_claude_partial_append_keeps_current_transcript_after_restart(self):
        projects, older, _ = self.claude_duplicate_fixture()
        self.adapter_ingestor(ClaudeCodeAdapter(projects, hostname="host")).scan_adapters()
        with older.open("a", encoding="utf-8") as handle:
            handle.write('{"type": "ai-title"')
        mtime = BASE.timestamp()
        os.utime(older, (mtime, mtime))

        self.adapter_ingestor(ClaudeCodeAdapter(projects, hostname="host")).scan_adapters()

        titles = [row["title"] for row in query.QueryBackend(self.cfg).board(BASE)["sessions"]]
        self.assertEqual((titles, self.history_count()), (["Newer title"], 1))

    def test_claude_line_completed_between_stat_and_read_updates_current_transcript(self):
        projects, older, session_id = self.claude_duplicate_fixture()
        adapter = ClaudeCodeAdapter(projects, hostname="host")
        ingestor = self.adapter_ingestor(adapter)
        ingestor.scan_adapters()
        line = json.dumps({"type": "ai-title", "aiTitle": "Completed title",
                           "sessionId": session_id, "timestamp": stamp()})
        with older.open("a", encoding="utf-8") as handle:
            handle.write(line)
        mtime = BASE.timestamp() - 2
        os.utime(older, (mtime, mtime))

        read_file = adapter._read_file

        def complete_then_read(path, state):
            with path.open("a", encoding="utf-8") as handle:
                handle.write("\n")
            mtime = BASE.timestamp()
            os.utime(path, (mtime, mtime))
            return read_file(path, state)

        backend = query.QueryBackend(self.cfg)
        with mock.patch.object(adapter, "_read_file", side_effect=complete_then_read):
            ingestor.scan_adapters()
        first_titles = [row["title"] for row in backend.board(BASE)["sessions"]]
        ingestor.scan_adapters()
        next_titles = [row["title"] for row in backend.board(BASE)["sessions"]]
        self.assertEqual((first_titles, next_titles, self.history_count()),
                         (["Completed title"], ["Completed title"], 2))

    def test_tachi_run_finish_row_replaces_running_job(self):
        ledger = self.dir / "worker-ledger" / "runs.tsv"
        ledger.parent.mkdir()
        ledger.touch()
        root = self.dir / "tachi-run"
        active = root / "active/123"
        active.parent.mkdir(parents=True)
        pstart = "Fri Nov  6 02:00:00 2026    "
        label = "python3 -m unittest :: python3 -m unittest tests.test_ingest"
        active.write_text(f"demo\t123\t{pstart}\t512\t{label}\n")
        finish = root / "runs.tsv"
        finish.write_text("ended_epoch\tpid\tpstart\tproject\tlabel\texit_code\tqueued_epoch\t"
                          "started_epoch\theavy\twhere\tpaused_s\test_s\tpriority\n")
        adapter = HarnessAdapter(self.dir, hostname="host")
        ingestor = ingest.Ingestor(self.conn, self.cfg, adapters=(adapter,), clock=self.clock)
        queued = int((BASE - timedelta(hours=1)).timestamp())
        job_id = f"orb-test.123.{queued}"
        ingestor.scan_adapters()
        self.assertEqual(store.get_latest(self.conn, adapter.source_id, "job", job_id)["state"], "running")

        active.unlink()
        self.clock.advance(minutes=1)
        ended = int(self.clock().timestamp())
        with finish.open("a") as handle:
            handle.write(f"{ended}\t123\t{pstart}\tdemo\t{label}\t128\t{queued}\t{ended - 30}\t0\thost\t0\t-\t0\n")
        ingestor.scan_adapters()
        row = store.get_latest(self.conn, adapter.source_id, "job", job_id)
        self.assertEqual(row["state"], "failed")
        record = json.loads(row["json"])
        self.assertEqual(record["exit_code"], 128)
        self.assertEqual(record["started_at"], "2026-11-06T11:00:00+09:00")
        self.assertEqual(record["ended_at"], "2026-11-06T12:01:00+09:00")
        self.assertEqual(record["updated_at"], record["ended_at"])

    def test_damaged_codex_archive_does_not_abort_adapter_ingest(self):
        codex_home = self.dir / "codex"
        archives = codex_home / "archived_sessions"
        archives.mkdir(parents=True)
        session_id = "44444444-4444-4444-8444-444444444444"
        line = json.dumps({"timestamp": stamp(), "type": "session_meta",
                           "payload": {"id": session_id}}) + "\n"
        compressed = gzip.compress(line.encode("utf-8"))
        (archives / "rollout-healthy.jsonl.gz").write_bytes(compressed)
        damaged = archives / "rollout-damaged.jsonl.gz"
        # After the 10-byte gzip header, DEFLATE block type 3 is invalid.
        damaged.write_bytes(compressed[:10] + b"\x07" + compressed[11:])
        codex = CodexAdapter(codex_home, hostname="host")
        harness = HarnessAdapter(Path(__file__).parent / "fixtures" / "harness" / "state",
                                 hostname="host")
        ingestor = ingest.Ingestor(self.conn, self.cfg, adapters=(harness, codex), clock=self.clock)

        ingestor.scan_adapters()

        self.assertIsNotNone(store.get_latest(self.conn, codex.source_id, "session", session_id))
        self.assertIsNotNone(store.get_latest(self.conn, harness.source_id, "job",
                                              "build-20261105-090000-777"))
        with mock.patch.object(codex, "_read_file", wraps=codex._read_file) as read_file:
            self.assertEqual(codex.scan(BASE).detail, "1 unreadable file(s)")
        self.assertEqual([call.args[0] for call in read_file.call_args_list], [damaged])

    def test_adapter_records_are_upserted_only_when_changed(self):
        adapter = FakeAdapter(records=[run(source_id="tool@host")])
        ingestor = self.adapter_ingestor(adapter)
        ingestor.scan_adapters()

        row = store.get_latest(self.conn, "tool@host", "run", "r1")
        self.assertEqual((row["seq"], row["byte_offset"]), (0, 1))
        self.assertEqual(self.history_count(), 1)
        self.assertEqual(store.get_source(self.conn, "tool@host")["kind"], "adapter")
        self.assertEqual(store.get_checkpoint(self.conn, "tool@host")["byte_offset"], 1)

        counter = store.get_change_counter(self.conn)
        refreshed = dict(run(source_id="tool@host"), observed_at=stamp(minutes=5))
        adapter.records = [refreshed]
        ingestor.scan_adapters()
        self.assertEqual(self.history_count(), 1)
        self.assertEqual(store.get_change_counter(self.conn), counter)
        row = store.get_latest(self.conn, "tool@host", "run", "r1")
        self.assertEqual(json.loads(row["json"])["observed_at"], stamp(minutes=5))
        self.assertEqual(row["observed_ts"], store.epoch(stamp(minutes=5)))

        adapter.records = [run(state="done", source_id="tool@host")]
        ingestor.scan_adapters()
        self.assertEqual(self.history_count(), 2)
        self.assertEqual(store.get_latest(self.conn, "tool@host", "run", "r1")["state"], "done")
        self.assertEqual(store.get_checkpoint(self.conn, "tool@host")["byte_offset"], 3)

    def test_unchanged_adapter_record_skips_validation_but_changes_do_not(self):
        adapter = FakeAdapter(records=[run(source_id="tool@host")])
        ingestor = self.adapter_ingestor(adapter)
        with mock.patch.object(ingestor, "_validate", wraps=ingestor._validate) as validate:
            ingestor.scan_adapters()
            self.assertEqual(validate.call_count, 1)
            ingestor.scan_adapters()
            self.assertEqual(validate.call_count, 1)
            adapter.records[0]["state"] = "done"
            ingestor.scan_adapters()
            self.assertEqual(validate.call_count, 2)
            # Python equality treats True and 1 as equal; schema validation must not.
            adapter.records[0]["v"] = True
            ingestor.validator = None
            ingestor.scan_adapters()
            self.assertEqual(validate.call_count, 3)
        self.assertEqual(self.history_count(), 2)
        self.assertTrue(store.quarantine_for(self.conn, "tool@host"))

    def test_adapter_bulk_lookup_preserves_multiple_updates_to_one_id(self):
        adapter = FakeAdapter(records=[run(source_id="tool@host", state=state)
                                       for state in ("queued", "running", "done")])
        ingestor = self.adapter_ingestor(adapter)
        with mock.patch.object(store, "get_latest", wraps=store.get_latest) as lookup:
            ingestor.scan_adapters()
            lookup.assert_not_called()
        latest = store.get_latest(self.conn, "tool@host", "run", "r1")
        self.assertEqual(latest["state"], "done")
        self.assertEqual(latest["byte_offset"], 3)
        self.assertEqual(self.history_count(), 3)

    def test_unchanged_adapter_inputs_skip_record_storage_and_json(self):
        adapter = FakeAdapter(records=[run(source_id="tool@host")])
        ingestor = self.adapter_ingestor(adapter)
        ingestor.scan_adapters()
        with mock.patch.object(ingestor, "_apply_adapter_record") as apply, \
                mock.patch.object(store, "canonical_json") as serialize:
            ingestor.scan_adapters()
            apply.assert_not_called()
            serialize.assert_not_called()
        self.assertEqual(store.get_checkpoint(self.conn, "tool@host")["byte_offset"], 2)

    def test_retention_invalidates_adapter_input_cache(self):
        adapter = FakeAdapter(records=[run(source_id="tool@host", state="done",
                                            updated_at=stamp(days=-40))])
        ingestor = self.adapter_ingestor(adapter)
        ingestor.scan_adapters()
        ingestor.apply_retention()
        self.assertIsNone(store.get_latest(self.conn, "tool@host", "run", "r1"))
        ingestor.scan_adapters()
        self.assertIsNotNone(store.get_latest(self.conn, "tool@host", "run", "r1"))

    def test_adapter_invalid_record_is_quarantined(self):
        bad = {"v": 1, "type": "run", "id": "bad", "source_id": "tool@host",
               "updated_at": stamp()}
        adapter = FakeAdapter(records=[bad, run(source_id="tool@host")])
        self.adapter_ingestor(adapter).scan_adapters()
        rows = store.quarantine_for(self.conn, "tool@host")
        self.assertEqual([row["reason"] for row in rows], ["schema"])
        self.assertIsNotNone(store.get_latest(self.conn, "tool@host", "run", "r1"))

    def test_unavailable_adapter_keeps_records(self):
        adapter = FakeAdapter(records=[run(source_id="tool@host")])
        ingestor = self.adapter_ingestor(adapter)
        ingestor.scan_adapters()
        adapter.available_flag = False
        ingestor.scan_adapters()
        source = store.get_source(self.conn, "tool@host")
        self.assertEqual(source["status"], "unavailable")
        self.assertIsNotNone(store.get_latest(self.conn, "tool@host", "run", "r1"))

        unseen = FakeAdapter(source_id="absent@host", available=False)
        self.adapter_ingestor(unseen).scan_adapters()
        self.assertIsNone(store.get_source(self.conn, "absent@host"))

    def test_adapter_scan_status_unavailable_keeps_records(self):
        adapter = FakeAdapter(records=[run(source_id="tool@host")])
        ingestor = self.adapter_ingestor(adapter)
        ingestor.scan_adapters()
        adapter.status = "unavailable"
        adapter.detail = "state directory vanished"
        ingestor.scan_adapters()
        source = store.get_source(self.conn, "tool@host")
        self.assertEqual((source["status"], source["detail"]),
                         ("unavailable", "state directory vanished"))
        self.assertIsNotNone(store.get_latest(self.conn, "tool@host", "run", "r1"))

        adapter.status = "ok"
        ingestor.scan_adapters()
        self.assertEqual(store.get_source(self.conn, "tool@host")["status"], "ok")

    # --- retention --------------------------------------------------------

    def make_old(self, path, days=40):
        when = (BASE - timedelta(days=days)).timestamp()
        os.utime(path, (when, when))

    def retain(self):
        self.ing.apply_retention()

    def test_retention_deletes_old_closed_segment_with_terminal_records(self):
        self.write_segment([run(state="done")], seq=1)
        self.write_segment([run(id="r2", state="running", updated_at=stamp(minutes=1))], seq=2)
        self.write_segment([run(id="r3", state="done", updated_at=stamp(minutes=2))], seq=3)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        self.make_old(self.segment_path(2))
        self.retain()
        self.assertFalse(self.segment_path(1).exists())
        self.assertTrue(self.segment_path(2).exists())
        self.assertTrue(self.segment_path(3).exists())
        self.assertIsNone(store.get_segment(self.conn, "s@host", 1))

        self.ing.scan_roots()
        self.assertEqual(self.status(), "ok")

    def test_retention_failure_before_commit_deletes_no_file(self):
        self.write_segment([run(state="done")], seq=1)
        self.write_segment([run(id="r2", state="done", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        with mock.patch.object(store, "set_meta", side_effect=sqlite3.OperationalError("boom")):
            with self.assertRaises(sqlite3.OperationalError):
                self.retain()
        self.assertTrue(self.segment_path(1).exists())
        self.assertIsNotNone(store.get_segment(self.conn, "s@host", 1))

    def test_reset_drops_retention_tombstones_so_restored_segments_reingest(self):
        self.write_segment([run(id="r1", state="done")], seq=1)
        self.write_segment([run(id="r2", state="done", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        # A crash after retention's COMMIT leaves the file and its tombstone behind.
        with mock.patch.object(Path, "unlink", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.retain()
        self.assertTrue(self.segment_path(1).exists())
        self.assertIsNotNone(store.get_meta(self.conn, "retired:s@host:1"))
        self.assertIsNotNone(store.get_meta(self.conn, "retention_deleted:s@host"))

        self.ing.reset_source("s@host")
        self.assertEqual(self.status(), "ok")
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r1"))
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r2"))
        self.assertIsNone(store.get_meta(self.conn, "retired:s@host:1"))
        self.assertIsNone(store.get_meta(self.conn, "retention_deleted:s@host"))

    def test_crash_after_commit_leaves_a_retired_file_that_is_skipped_then_removed(self):
        self.write_segment([run(state="done")], seq=1)
        self.write_segment([run(id="r2", state="done", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        with mock.patch.object(Path, "unlink", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.retain()
        self.assertTrue(self.segment_path(1).exists())
        self.assertIsNone(store.get_segment(self.conn, "s@host", 1))
        self.ing.scan_roots()
        self.assertEqual(self.status(), "ok")
        self.retain()
        self.assertFalse(self.segment_path(1).exists())

    def test_crash_cleanup_never_deletes_a_replaced_file(self):
        self.write_segment([run(state="done")], seq=1)
        self.write_segment([run(id="r2", state="done", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        with mock.patch.object(Path, "unlink", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.retain()
        self.segment_path(1).write_text("someone else's file\n")
        self.retain()
        self.assertEqual(self.segment_path(1).read_text(), "someone else's file\n")

    def test_retention_keeps_segment_with_non_terminal_record(self):
        self.write_segment([run(id="r1")], seq=1)
        self.write_segment([run(id="r2", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        self.retain()
        self.assertTrue(self.segment_path(1).exists())

    def test_retention_deletes_abandoned_non_terminal_record(self):
        self.write_segment([run(updated_at=stamp(days=-100))], seq=1)
        self.write_segment([run(id="r2", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        self.retain()
        self.assertFalse(self.segment_path(1).exists())

    def test_retention_flags_open_inbox_item(self):
        self.write_segment([run(state="done")], seq=1)
        self.write_segment([inbox(updated_at=stamp(days=-200))], seq=2)
        self.write_segment([run(id="r3", state="done", updated_at=stamp(minutes=2))], seq=3)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        self.make_old(self.segment_path(2))
        self.retain()
        self.assertFalse(self.segment_path(1).exists())
        self.assertTrue(self.segment_path(2).exists())
        self.assertEqual(store.get_latest(self.conn, "s@host", "inbox_item", "i1")["blocks_retention"], 1)

    def test_retention_treats_open_and_unknown_sessions_as_non_terminal(self):
        self.write_segment([session(state="unknown", updated_at=stamp())], seq=1)
        self.write_segment([run(id="r2", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        self.retain()
        self.assertTrue(self.segment_path(1).exists())

    def test_retention_deletes_ended_session_and_acked_inbox_segments(self):
        self.write_segment([session(id="s1", state="ended", updated_at=stamp(days=-100))], seq=1)
        self.write_segment([inbox(state="acked", updated_at=stamp(days=-100),
                                  acked_at=stamp(days=-100))], seq=2)
        self.write_segment([run(id="r3", updated_at=stamp(minutes=2))], seq=3)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        self.make_old(self.segment_path(2))
        self.retain()
        self.assertFalse(self.segment_path(1).exists())
        self.assertFalse(self.segment_path(2).exists())
        self.assertTrue(self.segment_path(3).exists())

    def test_retention_deletes_oldest_first(self):
        self.write_segment([run(id="r1")], seq=1)
        self.write_segment([run(id="r2", state="done", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        self.make_old(self.segment_path(2))
        self.retain()
        self.assertTrue(self.segment_path(1).exists())
        self.assertTrue(self.segment_path(2).exists())

    def test_history_retention_drops_old_history_and_terminal_records(self):
        self.write_segment([run(state="done")])
        self.ing.scan_roots()
        self.assertEqual(self.history_count(), 1)
        self.clock.advance(days=40)
        self.retain()
        self.assertEqual(self.history_count(), 0)
        self.assertIsNone(store.get_latest(self.conn, "s@host", "run", "r1"))

    def test_history_retention_keeps_non_terminal_latest_record(self):
        self.write_segment([run(state="running")])
        self.ing.scan_roots()
        self.clock.advance(days=40)
        self.retain()
        self.assertEqual(self.history_count(), 0)
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r1"))

    def test_retention_does_not_follow_a_symlinked_source_dir(self):
        self.write_segment([run(state="done")], seq=1)
        self.write_segment([run(id="r2", state="done", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        outside = self.dir / "outside"
        outside.mkdir()
        moved = outside / "s@host"
        os.rename(self.source_dir(), moved)
        os.symlink(moved, self.root / "s@host")
        self.retain()
        self.assertTrue((moved / "0000000001.ndjson").exists())
        self.assertIsNotNone(store.get_segment(self.conn, "s@host", 1))

    def test_retention_refuses_a_segment_replaced_after_ingestion(self):
        real_a = self.dir / "root-a"
        real_a.mkdir()
        self.root.rmdir()
        os.symlink(real_a, self.root)
        self.write_segment([run(state="done")], seq=1)
        self.write_segment([run(id="r2", state="done", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))

        real_b = self.dir / "root-b"
        (real_b / "s@host").mkdir(parents=True)
        replacement = real_b / "s@host" / "0000000001.ndjson"
        replacement.write_text(json.dumps(run(id="r1", state="running")) + "\n")
        os.unlink(self.root)
        os.symlink(real_b, self.root)

        self.retain()
        self.assertTrue(replacement.exists())
        self.assertIsNotNone(store.get_segment(self.conn, "s@host", 1))
        self.assertEqual(self.status(), "discontinuity")
        self.assertIn("segment 0000000001 changed before retention",
                      store.get_source(self.conn, "s@host")["detail"])

    def test_retention_does_not_delete_a_symlinked_segment_target(self):
        self.write_segment([run(state="done")], seq=1)
        self.write_segment([run(id="r2", state="done", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        self.make_old(self.segment_path(1))
        outside = self.dir / "outside.ndjson"
        outside.write_bytes(self.segment_path(1).read_bytes())
        self.segment_path(1).unlink()
        os.symlink(outside, self.segment_path(1))
        self.retain()
        self.assertTrue(outside.exists())

    # --- rebuild and CLI --------------------------------------------------

    def test_rebuild_replays_retained_segments(self):
        self.write_segment([run(id="r1")], seq=1)
        self.write_segment([run(id="r2", updated_at=stamp(minutes=1))], seq=2)
        self.ing.scan_roots()
        self.conn.close()
        with mock.patch.object(ingest, "_classify_line", fake_validator):
            ingest.rebuild(self.cfg)
        conn = store.open_db(self.cfg.db_path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT count(*) FROM records").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT count(*) FROM history").fetchone()[0], 2)
        self.assertEqual(store.get_checkpoint(conn, "s@host")["seq"], 2)

    def write_config(self):
        path = self.dir / "config.toml"
        path.write_text(f'[ingest]\nroots = ["{self.root}"]\ndb_path = "{self.cfg.db_path}"\n')
        return path

    def run_cli(self, *args):
        parsed = cli.build_parser().parse_args(["--config", str(self.write_config()), *args])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ingest, "_classify_line", fake_validator), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ingest.run(parsed)
        return code, out.getvalue(), err.getvalue()

    def test_cli_once_status_reset_rebuild(self):
        self.write_segment([run(id="r1")])
        code, out, err = self.run_cli("ingest", "--once")
        self.assertEqual(code, 0)
        self.assertIn("ingest:", out)

        code, out, err = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("s@host", out)
        self.assertIn("db:", out)

        self.segment_path().write_bytes(b'{"v": 1')
        self.run_cli("ingest", "--once")
        self.assertEqual(self.status(), "discontinuity")
        code, out, err = self.run_cli("source", "reset", "s@host")
        self.assertEqual(code, 0)
        self.assertEqual(self.status(), "ok")

        self.conn.close()
        code, out, err = self.run_cli("rebuild")
        self.assertEqual(code, 0)
        self.assertTrue(self.cfg.db_path.exists())

    def test_service_lock_blocks_rebuild_reset_and_once(self):
        self.write_segment([run(id="r1")])
        self.ing.scan_roots()
        before = self.cfg.db_path.read_bytes()
        with ingest.hold_service_lock(self.cfg):
            for command in (("rebuild",), ("ingest", "--once"),
                            ("source", "reset", "s@host")):
                code, out, err = self.run_cli(*command)
                self.assertEqual(code, 3, command)
                self.assertIn("fleetglint is running", err)
                self.assertNotIn("Traceback", err)
                self.assertTrue(self.cfg.db_path.exists())
                self.assertEqual(self.cfg.db_path.read_bytes(), before)
        self.assertEqual(self.status(), "ok")
        self.assertIsNotNone(store.get_latest(self.conn, "s@host", "run", "r1"))

    def test_cli_reports_validator_import_error(self):
        self.write_segment([run()])
        parsed = cli.build_parser().parse_args(
            ["--config", str(self.write_config()), "ingest", "--once"])

        def unavailable(raw, expected_source_id):
            raise ImportError("cannot import name 'classify_line'")

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ingest, "_classify_line", unavailable), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ingest.run(parsed)
        self.assertEqual(code, 3)
        self.assertIn("validator", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main()
