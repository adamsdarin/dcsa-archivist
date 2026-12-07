"""Retention: the state directory keeps only what is in flight (retention.py).

Synthetic state directory and library in a temporary folder; no live corpus access.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from dcsa_custodian import retention
from dcsa_custodian.cli import parser
from dcsa_custodian.release import publish_candidate
from dcsa_custodian.release_contract import POINTER

DAY = 86400


def write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def age(path: Path, seconds: float) -> None:
    """Set the modification time of ``path`` and everything under it to ``seconds`` ago."""
    moment = time.time() - seconds
    if path.is_file():
        os.utime(path, (moment, moment))
        return
    for folder, _, files in os.walk(path):
        for name in files:
            os.utime(os.path.join(folder, name), (moment, moment))
        os.utime(folder, (moment, moment))


def ended_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


class RetentionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.addCleanup(self.writable)
        self.base = Path(temporary.name)
        self.project = self.base / "archivist"
        self.state = self.project / ".custodian"
        self.library = self.base / "library"
        self.config = {"state_directory": ".custodian"}
        old = 3 * DAY

        self.release("rel-a", None, report=False)  # no change report: cannot be published
        self.release("rel-b", "rel-a")             # built on an older release: superseded
        self.release("rel-c", "rel-b")             # the current release
        self.release("rel-d", "rel-c")             # built on the current release: publishable
        for name in ("rel-a", "rel-b", "rel-c", "rel-d"):
            age(self.state / "releases" / name, old)
        self.release("rel-e", "rel-a")             # superseded but written just now

        self.snapshots = ["fix-20261101T000000Z", "20261102T000000123456Z", "20261103T000000Z",
                          "20261104T000000Z", "20261105T000000Z"]
        for name in self.snapshots:
            write(self.state / "rollback" / name / "ROBOT_READABLE_DIRECTORY/MANIFESTS/documents.jsonl", "old")
            age(self.state / "rollback" / name, old)
        write(self.library / POINTER, json.dumps({
            "release_id": "rel-c", "rollback_snapshot": str(self.state / "rollback" / "fix-20261101T000000Z")}))

        # A stopped build's staging: one library file linked, one manifest copied.
        self.shared = write(self.library / "HUMAN_READABLE_DIRECTORY/doc.pdf", "library bytes")
        stale = self.state / "intake-stale" / "library"
        stale.mkdir(parents=True)
        os.link(self.shared, stale / "doc.pdf")
        write(stale / "documents.jsonl", "copied")
        age(self.state / "intake-stale", old)
        live = self.state / "intake-live"
        write(live / "library/a.txt")
        retention.claim_staging(live)
        age(live, old)
        ended = self.state / "intake-ended"
        write(ended / "library/a.txt")
        write(ended / retention.OWNER, json.dumps({"schema_version": "1.0", "pid": ended_pid()}))
        age(ended, old)
        write(self.state / "intake-recent" / "library/a.txt")

        self.packets = [write(self.state / "incoming/run1/events/events-alpha.json", "{}"),
                        write(self.state / "incoming/run2/events/events-alpha.json", "{}"),
                        write(self.state / "incoming/run2/events/events-beta.json", "{}")]
        age(self.packets[0], 2 * DAY)
        age(self.packets[1], DAY)
        age(self.packets[2], DAY)

    def writable(self):
        for folder, _, files in os.walk(self.base):
            for name in files:
                path = os.path.join(folder, name)
                os.chmod(path, os.stat(path).st_mode | stat.S_IWRITE)

    def release(self, name, previous, report=True):
        root = self.state / "releases" / name
        write(root / "production/ROBOT_READABLE_DIRECTORY/MANIFESTS/DOCUMENTS_ENRICHED.jsonl", "p" * 100)
        write(root / "indexes/CHUNKS_FTS.sqlite", "i" * 50)
        write(root / "publication/20261101T000000Z/ROBOT_READABLE_DIRECTORY/STATE/LIBRARY_STATE.json", "{}")
        write(root / "RELEASE_MANIFEST.json", "{}")
        write(root / "VALIDATION.json", json.dumps({"valid": True}))
        if report:
            write(root / "reports/RELEASE_CHANGES.json", json.dumps(
                {"schema_version": "1.0", "release_id": name, "previous_release_id": previous, "changes": []}, indent=2))
        else:
            write(root / "reports/PRODUCTION_AUDIT.json", "{}")

    def removal_paths(self, result):
        return {Path(item["path"]).relative_to(self.state).as_posix() for item in result["remove"]}

    def test_a_dry_run_lists_what_goes_and_removes_nothing(self):
        result = retention.prune(self.project, self.config, self.library)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["current_release"], "rel-c")
        self.assertEqual(self.removal_paths(result), {
            "releases/rel-a", "releases/rel-b", "rollback/20261102T000000123456Z",
            "intake-stale", "intake-ended", "incoming/run1/events/events-alpha.json"})
        kept = {(item["kind"], item.get("release_id") or item.get("name") or Path(item["path"]).name) for item in result["keep"]}
        for expected in [("release", "rel-c"), ("release", "rel-d"), ("release", "rel-e"),
                         ("rollback", "fix-20261101T000000Z"), ("rollback", "20261105T000000Z"),
                         ("staging", "intake-live"), ("staging", "intake-recent")]:
            self.assertIn(expected, kept)
        self.assertTrue((self.state / "releases/rel-a/production").is_dir())
        self.assertTrue((self.state / "intake-stale").is_dir())
        self.assertTrue(self.packets[0].is_file())
        # A release only gives up its bulky folders.
        release_a = next(item for item in result["remove"] if item["kind"] == "release" and item["release_id"] == "rel-a")
        self.assertEqual(release_a["remove"], ["indexes", "production", "publication"])

    def test_applying_keeps_reports_receipts_and_the_library(self):
        result = retention.prune(self.project, self.config, self.library, apply_changes=True)
        self.assertEqual(result["result"]["left"], [])
        for name in ("rel-a", "rel-b"):
            release = self.state / "releases" / name
            self.assertFalse((release / "production").exists())
            self.assertFalse((release / "indexes").exists())
            self.assertFalse((release / "publication").exists())
            self.assertTrue((release / "reports").is_dir())
            self.assertTrue((release / "RELEASE_MANIFEST.json").is_file())
            self.assertTrue((release / "VALIDATION.json").is_file())
            self.assertEqual(json.loads((release / retention.PRUNED).read_text(encoding="utf-8"))["removed"],
                             ["indexes", "production", "publication"])
        self.assertTrue((self.state / "releases/rel-b/reports/RELEASE_CHANGES.json").is_file())
        for name in ("rel-c", "rel-d", "rel-e"):
            self.assertTrue((self.state / "releases" / name / "production").is_dir())
        remaining = sorted(path.name for path in (self.state / "rollback").iterdir())
        self.assertEqual(remaining, sorted(set(self.snapshots) - {"20261102T000000123456Z"}))
        self.assertFalse((self.state / "intake-stale").exists())
        self.assertFalse((self.state / "intake-ended").exists())
        self.assertTrue((self.state / "intake-live").is_dir())
        self.assertTrue((self.state / "intake-recent").is_dir())
        self.assertFalse(self.packets[0].exists())
        self.assertTrue(self.packets[1].is_file() and self.packets[2].is_file())
        # The linked library file is still the library's, and was not counted as freed.
        self.assertEqual(self.shared.read_text(encoding="utf-8"), "library bytes")
        self.assertEqual(os.stat(self.shared).st_nlink, 1)
        self.assertLess(result["result"]["freed_bytes"], result["result"]["bytes"])
        # Applying again finds nothing more to remove.
        self.assertEqual(retention.prune(self.project, self.config, self.library)["remove"], [])

    def test_a_read_only_library_file_linked_into_staging_is_never_made_writable(self):
        protected = write(self.library / "HUMAN_READABLE_DIRECTORY/protected.pdf", "protected")
        staged = self.state / "intake-protected" / "library"
        staged.mkdir(parents=True)
        os.link(protected, staged / "protected.pdf")
        os.chmod(protected, stat.S_IREAD)
        age(self.state / "intake-protected", 3 * DAY)
        retention.prune(self.project, self.config, self.library, apply_changes=True)
        self.assertEqual(protected.read_text(encoding="utf-8"), "protected")
        self.assertFalse(os.stat(protected).st_mode & stat.S_IWRITE, "the library file's read-only attribute was cleared")

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to remove an empty folder marked read-only")
    def test_folders_marked_read_only_are_removed(self):
        # Staging and rollback copies keep the library's folder attributes, and Windows
        # refuses to remove a read-only folder even once it is empty.
        staging = self.state / "intake-readonly"
        tree = staging / "library" / "HUMAN_READABLE_DIRECTORY" / "AUTHORITIES"
        write(tree / "CFR" / "a.txt", "staged")
        (tree / "EMPTY").mkdir()
        age(staging, 3 * DAY)
        marked = [tree / "CFR", tree / "EMPTY", tree, tree.parent]
        for folder in marked:
            os.chmod(folder, stat.S_IREAD)
        self.addCleanup(lambda: [os.chmod(folder, stat.S_IWRITE) for folder in marked if folder.exists()])
        result = retention.prune(self.project, self.config, self.library, apply_changes=True)
        self.assertEqual(result["result"]["left"], [])
        self.assertFalse(staging.exists())

    def test_nothing_outside_the_state_directory_is_removed(self):
        with self.assertRaises(ValueError):
            retention.remove(self.shared, self.state, self.library)
        with self.assertRaises(ValueError):
            retention.remove(self.state, self.state, self.library)
        inside_library = self.library / ".custodian"
        write(inside_library / "releases/x/production/a.txt")
        with self.assertRaises(ValueError):
            retention.remove(inside_library / "releases/x/production", inside_library, self.library)
        self.assertTrue(self.shared.is_file())

    def test_rollback_keep_must_retain_at_least_one_snapshot(self):
        for value in (0, -1, True, "3", 2.5):
            with self.assertRaises(ValueError):
                retention.settings({"retention": {"rollback_keep": value}})
        self.assertEqual(retention.settings({})["rollback_keep"], 3)
        found = retention.prune(self.project, {**self.config, "retention": {"rollback_keep": 1}}, self.library)
        gone = {Path(item["path"]).name for item in found["remove"] if item["kind"] == "rollback"}
        self.assertEqual(gone, {"20261102T000000123456Z", "20261103T000000Z", "20261104T000000Z"})

    def test_process_alive_never_signals(self):
        self.assertTrue(retention.process_alive(os.getpid()))
        self.assertFalse(retention.process_alive(ended_pid()))
        for value in (0, -1, None, True, "123"):
            self.assertFalse(retention.process_alive(value))

    def test_a_build_sweeps_only_staging_no_running_build_owns(self):
        swept = retention.sweep_staging(self.project, self.config)
        self.assertEqual(sorted(Path(path).name for path in swept["removed"]), ["intake-ended", "intake-stale"])
        self.assertTrue((self.state / "intake-live").is_dir())
        self.assertTrue((self.state / "intake-recent").is_dir())
        self.assertTrue((self.state / "releases/rel-a/production").is_dir(), "a build sweeps staging only")

    def test_a_pruned_candidate_is_refused_at_publication(self):
        retention.prune(self.project, self.config, self.library, apply_changes=True)
        with self.assertRaisesRegex(RuntimeError, "pruned"):
            publish_candidate(self.project, self.library, self.config, self.state / "releases/rel-a")

    def test_pruning_after_publication_reports_and_never_raises(self):
        self.assertEqual(retention.after_publication(self.project, {**self.config, "retention": {"auto_prune": False}}, self.library),
                         {"skipped": "retention.auto_prune is false"})
        missing = retention.after_publication(self.project, self.config, self.base / "no-library")
        self.assertIn("no release pointer", missing["error"])
        done = retention.after_publication(self.project, self.config, self.library)
        self.assertEqual(done["removed"], {"release": 2, "rollback": 1, "staging": 2, "event_packet": 1})
        self.assertEqual(done["left"], [])

    def test_the_previous_release_is_read_past_a_long_report_head(self):
        release = self.state / "releases" / "rel-late"
        self.release("rel-late", None)
        padding = [{"document_id": f"doc-{index}", "kind": "added"} for index in range(4000)]
        write(release / "reports/RELEASE_CHANGES.json",
              json.dumps({"changes": padding, "previous_release_id": "rel-c"}, indent=2))
        age(release, 3 * DAY)
        kept = {item.get("release_id"): item["reason"] for item in retention.plan(self.project, self.config, self.library)["keep"]}
        self.assertIn("can still be published", kept["rel-late"])

    def test_the_prune_command_is_a_dry_run_unless_applied(self):
        arguments = parser().parse_args(["prune", "--library-root", "x"])
        self.assertFalse(arguments.apply)
        arguments = parser().parse_args(["prune", "--apply", "--rollback-keep", "5", "--grace-hours", "1"])
        self.assertTrue(arguments.apply)
        self.assertEqual((arguments.rollback_keep, arguments.grace_hours), (5, 1.0))


if __name__ == "__main__":
    unittest.main()
