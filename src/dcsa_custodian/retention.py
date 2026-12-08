"""Keep the state directory to what is in flight: ``custodian.py prune``.

Until 2026-12-07 nothing removed what a run left under the state directory
(``.custodian``): every publication kept its whole candidate (about 1.2 GB of
manifests, chunks and indexes the library then holds itself), a rollback snapshot
and the consumer packets of its run, and a build that was stopped kept its staged
library. On that day the folder held about 105 GB beside a 22 GB library.

Owner, 2026-12-07: the Archivist should store documents only in the moment. So
pruning keeps

- the current release (the one the library's pointer names) whole, and any candidate
  that can still be published on top of it (its change report's previous release is
  the current one);
- every release's ``reports/`` folder and top-level receipts (``RELEASE_MANIFEST``,
  ``VALIDATION``, ``APPROVAL``): each publication event names its release's
  ``reports/RELEASE_CHANGES.json`` by path and hash, ``pending_events`` hashes that
  file for every event, and ``summary_history`` walks earlier reports;
- the newest ``rollback_keep`` rollback snapshots (default 3) and the one the current
  pointer names;
- the newest packet of each consumer under ``incoming`` (``events --output`` writes a
  fresh one at any time);
- anything written in the last ``grace_hours`` (default 6), and staging a running
  build owns, because a build may be under way;

and removes the rest: the bulky folders of older candidates (``production``,
``indexes``, ``publication``), older rollback snapshots, staging left by builds that
did not finish, and superseded consumer packets.

A staged library is mostly hard links to the library's own files. Removing a link
leaves the library's file where it is. A read-only file that has another link is
never made writable, because the attribute belongs to the library's file too; it is
left and reported. Nothing outside the state directory is removed, and links are
removed as links, never followed.
"""
from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .common import read_json, utc_now, write_json
from .release_contract import POINTER

DEFAULTS: dict[str, Any] = {"rollback_keep": 3, "grace_hours": 6.0, "auto_prune": True}
# What every release keeps after pruning, besides its top-level files.
KEPT_IN_EVERY_RELEASE = frozenset({"reports"})
OWNER = "OWNER.json"
PRUNED = "PRUNED.json"
STAMP = re.compile(r"(\d{8}T\d{6})(\d*)Z")
PACKET = re.compile(r"events-(.+)\.json")
PREVIOUS = re.compile(r'"previous_release_id":\s*(null|"(?:[^"\\]|\\.)*")')
# The failures a single command reports as "ERROR: ..." (cli.main).
FAILURES = (OSError, ValueError, KeyError, json.JSONDecodeError, RuntimeError)


def settings(config: dict[str, Any]) -> dict[str, Any]:
    chosen = {**DEFAULTS, **(config.get("retention") or {})}
    keep = chosen["rollback_keep"]
    if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
        raise ValueError("retention.rollback_keep must be a whole number of at least 1 (AGENTS.md rule 9 keeps rollback information)")
    grace = chosen["grace_hours"]
    if isinstance(grace, bool) or not isinstance(grace, (int, float)) or grace < 0:
        raise ValueError("retention.grace_hours must be a number of hours, 0 or more")
    if not isinstance(chosen["auto_prune"], bool):
        raise ValueError("retention.auto_prune must be true or false")
    return chosen


def state_directory(project_root: Path, config: dict[str, Any]) -> Path:
    return project_root / config.get("state_directory", ".custodian")


# --- processes -------------------------------------------------------------------

def process_alive(pid: Any) -> bool:
    """Whether a process with this ID is running. It is never signalled: on Windows
    ``os.kill`` ends a process, so Windows asks the kernel for its exit code instead."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: it exists
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def claim_staging(directory: Path) -> None:
    """Mark intake staging as this process's, so pruning leaves it while the process runs."""
    write_json(directory / OWNER, {"schema_version": "1.0", "pid": os.getpid(), "started_utc": utc_now()})


# --- files -----------------------------------------------------------------------

def _key(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _within(path: Path, parent: Path) -> bool:
    child, base = _key(path), _key(parent)
    return child != base and child.startswith(base.rstrip("\\/") + os.sep)


def _guard(path: Path, state: Path, library: Path | None) -> None:
    if not _within(path, state):
        raise ValueError(f"refusing to remove a path outside the state directory: {path}")
    if library is not None and (_key(path) == _key(library) or _within(path, library) or _within(state, library)):
        raise ValueError(f"refusing to remove a path inside the library: {path}")


def _is_link(entry: os.DirEntry) -> bool:
    if entry.is_symlink():
        return True
    is_junction = getattr(entry, "is_junction", None)  # Python 3.12
    if is_junction is not None:
        return is_junction()
    attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _path_is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    attributes = getattr(os.stat(path, follow_symlinks=False), "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _walk(path: Path) -> tuple[list[Path], list[Path]]:
    """Folders (parents first) and non-folder entries under ``path``; links are entries, never followed."""
    folders: list[Path] = [path]
    entries: list[Path] = []
    pending = [path]
    while pending:
        current = pending.pop()
        with os.scandir(current) as listing:
            for entry in listing:
                if entry.is_dir(follow_symlinks=False) and not _is_link(entry):
                    folders.append(Path(entry.path))
                    pending.append(Path(entry.path))
                else:
                    entries.append(Path(entry.path))
    return folders, entries


def measure(path: Path) -> dict[str, int]:
    """Bytes under ``path``, and how many of them removing it frees (files with no other link)."""
    if not path.exists() and not path.is_symlink():
        return {"files": 0, "bytes": 0, "freed_bytes": 0}
    if path.is_file() or _path_is_link(path):
        entries = [path]
    else:
        _, entries = _walk(path)
    files = size = freed = 0
    for entry in entries:
        try:
            status = os.stat(entry, follow_symlinks=False)  # os.stat fills st_nlink on Windows; a listing does not
        except OSError:
            continue
        files += 1
        size += status.st_size
        if status.st_nlink <= 1:
            freed += status.st_size
    return {"files": files, "bytes": size, "freed_bytes": freed}


def _remove_entry(path: Path, result: dict[str, Any]) -> None:
    try:
        status = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return
    linked = status.st_nlink > 1
    try:
        if _path_is_link(path):
            try:
                os.unlink(path)
            except OSError:
                os.rmdir(path)  # a junction or a directory link: removes the link, not its target
        else:
            os.unlink(path)
    except PermissionError:
        if linked:
            # Read-only and linked elsewhere: clearing the attribute would change the
            # library's own file. Leave it and say so.
            result["left"].append(f"{path} (read-only with another link; not made writable)")
            return
        try:
            os.chmod(path, status.st_mode | stat.S_IWRITE)
            os.unlink(path)
        except OSError as error:
            result["left"].append(f"{path} ({error.strerror or error})")
            return
    except OSError as error:
        result["left"].append(f"{path} ({error.strerror or error})")
        return
    result["files"] += 1
    result["bytes"] += status.st_size
    if not linked:
        result["freed_bytes"] += status.st_size


def remove(path: Path, state: Path, library: Path | None) -> dict[str, Any]:
    """Remove a file or folder under the state directory, links as links; what could not go is listed."""
    _guard(path, state, library)
    result: dict[str, Any] = {"path": str(path), "files": 0, "bytes": 0, "freed_bytes": 0, "left": []}
    if not path.exists() and not path.is_symlink():
        return result
    if path.is_file() or _path_is_link(path):
        _remove_entry(path, result)
        return result
    folders, entries = _walk(path)
    for entry in entries:
        _remove_entry(entry, result)
    for folder in reversed(folders):
        _remove_folder(folder, result)
    return result


def _remove_folder(folder: Path, result: dict[str, Any]) -> None:
    """Remove an emptied folder, clearing its read-only attribute if Windows refuses it.

    Copies of the library keep its folder attributes, and Windows will not remove a
    read-only folder even when it is empty. A folder is never hard-linked and
    ``_walk`` never lists a link as a folder, so the attribute cleared here is this
    copy's own, never the library's.
    """
    try:
        os.rmdir(folder)
        return
    except FileNotFoundError:
        return
    except PermissionError:
        try:
            os.chmod(folder, os.stat(folder, follow_symlinks=False).st_mode | stat.S_IWRITE)
            os.rmdir(folder)
            return
        except OSError as error:
            failure: OSError = error
    except OSError as error:
        failure = error
    # Once something inside was left, every folder above it fails too; the first says it.
    if not result["left"]:
        result["left"].append(f"{folder} ({failure.strerror or failure})")


# --- what to keep ----------------------------------------------------------------

def _newest(path: Path, depth: int = 2) -> float:
    """The newest modification time at the top ``depth`` levels of ``path``."""
    newest = path.stat().st_mtime
    pending = [(path, 0)]
    while pending:
        current, level = pending.pop()
        if level >= depth:
            continue
        try:
            with os.scandir(current) as listing:
                for entry in listing:
                    try:
                        newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
                    except OSError:
                        continue
                    if entry.is_dir(follow_symlinks=False) and not _is_link(entry):
                        pending.append((Path(entry.path), level + 1))
        except OSError:
            continue
    return newest


def _previous_release(release: Path) -> tuple[bool, str | None]:
    """(has a change report, the release it was built on). The report can be hundreds of
    megabytes; ``previous_release_id`` is near its start, so the head is read first."""
    report = release / "reports" / "RELEASE_CHANGES.json"
    if not report.is_file():
        return False, None
    with report.open(encoding="utf-8") as handle:
        head = handle.read(65536)
    match = PREVIOUS.search(head)
    if match:
        return True, json.loads(match.group(1))
    return True, read_json(report).get("previous_release_id")


def _stamp(path: Path) -> float:
    found = list(STAMP.finditer(path.name))
    if found:
        whole, fraction = found[-1].groups()
        moment = datetime.strptime(whole, "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc).timestamp()
        return moment + (float(f"0.{fraction}") if fraction else 0.0)
    return path.stat().st_mtime


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:g} hours"


def plan(project_root: Path, config: dict[str, Any], library_root: Path, now: float | None = None) -> dict[str, Any]:
    """What pruning would keep and remove, with sizes. Reads only."""
    options = settings(config)
    state = state_directory(project_root, config)
    pointer_path = library_root / POINTER
    if not pointer_path.is_file():
        raise ValueError(f"no release pointer in the library, so the current release is unknown: {pointer_path}")
    pointer = read_json(pointer_path)
    current = pointer.get("release_id")
    if not isinstance(current, str) or not current:
        raise ValueError("the library's release pointer names no release")
    current_snapshot = Path(str(pointer.get("rollback_snapshot") or "")).name
    moment = time.time() if now is None else now
    grace = float(options["grace_hours"]) * 3600
    recent = f"written in the last {_hours(grace)}; a run may be using it"
    keep: list[dict[str, Any]] = []
    removals: list[dict[str, Any]] = []

    def drop(kind: str, path: Path, reason: str, **extra: Any) -> None:
        removals.append({"kind": kind, "path": str(path), "reason": reason, **extra, **measure(path)})

    releases = state / "releases"
    for release in sorted(releases.iterdir()) if releases.is_dir() else []:
        if not release.is_dir() or _path_is_link(release):
            continue
        bulky = sorted(child.name for child in release.iterdir()
                       if child.is_dir() and child.name not in KEPT_IN_EVERY_RELEASE)
        if not bulky:
            continue  # already pruned, or never built
        has_report, previous = _previous_release(release)
        if release.name == current:
            keep.append({"kind": "release", "release_id": release.name, "reason": "the current release"})
        elif moment - _newest(release) < grace:
            keep.append({"kind": "release", "release_id": release.name, "reason": recent})
        elif has_report and previous == current:
            keep.append({"kind": "release", "release_id": release.name, "reason": "a candidate built on the current release; it can still be published"})
        else:
            reason = ("superseded: built on " + (previous or "no release") + ", the library is now at " + current) if has_report \
                else "no change report, so it cannot be published"
            sizes = [measure(release / name) for name in bulky]
            removals.append({"kind": "release", "path": str(release), "release_id": release.name, "remove": bulky,
                             "reason": reason, "keeps": "reports/ and the top-level receipts",
                             "files": sum(s["files"] for s in sizes), "bytes": sum(s["bytes"] for s in sizes),
                             "freed_bytes": sum(s["freed_bytes"] for s in sizes)})

    rollback = state / "rollback"
    snapshots = sorted((p for p in rollback.iterdir() if p.is_dir() and not _path_is_link(p)) if rollback.is_dir() else [],
                       key=_stamp, reverse=True)
    for index, snapshot in enumerate(snapshots):
        if index < options["rollback_keep"]:
            keep.append({"kind": "rollback", "name": snapshot.name, "reason": f"one of the newest {options['rollback_keep']}"})
        elif snapshot.name == current_snapshot:
            keep.append({"kind": "rollback", "name": snapshot.name, "reason": "the current release's rollback"})
        elif moment - _newest(snapshot) < grace:
            keep.append({"kind": "rollback", "name": snapshot.name, "reason": recent})
        else:
            drop("rollback", snapshot, f"older than the newest {options['rollback_keep']} snapshots")

    removals.extend(_staging_removals(state, moment, grace, keep))

    incoming = state / "incoming"
    packets: dict[str, list[Path]] = {}
    for packet in incoming.rglob("events-*.json") if incoming.is_dir() else []:
        match = PACKET.fullmatch(packet.name)
        if match and packet.is_file():
            packets.setdefault(match.group(1), []).append(packet)
    for consumer, paths in sorted(packets.items()):
        paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        keep.append({"kind": "event_packet", "path": str(paths[0]), "reason": f"the newest {consumer} packet"})
        for packet in paths[1:]:
            if moment - packet.stat().st_mtime < grace:
                keep.append({"kind": "event_packet", "path": str(packet), "reason": recent})
            else:
                drop("event_packet", packet, f"superseded by a newer {consumer} packet; `events --output` writes a current one")

    totals: dict[str, Any] = {"bytes": 0, "freed_bytes": 0, "by_kind": {}}
    for item in removals:
        kind = totals["by_kind"].setdefault(item["kind"], {"count": 0, "bytes": 0, "freed_bytes": 0})
        kind["count"] += 1
        for field in ("bytes", "freed_bytes"):
            kind[field] += item[field]
            totals[field] += item[field]
    return {"schema_version": "1.0", "state_directory": str(state), "library_root": str(library_root),
            "current_release": current, "settings": options, "planned_utc": utc_now(),
            "remove": removals, "keep": keep, "totals": totals}


def _staging_removals(state: Path, moment: float, grace: float, keep: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    removals = []
    for staging in sorted(state.glob("intake-*")) if state.is_dir() else []:
        if not staging.is_dir() or _path_is_link(staging):
            continue
        owner = staging / OWNER
        if owner.is_file():
            try:
                pid = read_json(owner).get("pid")
            except (OSError, ValueError):
                pid = None
            if process_alive(pid):
                if keep is not None:
                    keep.append({"kind": "staging", "name": staging.name, "reason": f"its build (process {pid}) is running"})
                continue
            reason = f"its build (process {pid}) has ended"
        elif moment - staging.stat().st_mtime < grace:
            if keep is not None:
                keep.append({"kind": "staging", "name": staging.name,
                             "reason": f"written in the last {_hours(grace)}; a run may be using it"})
            continue
        else:
            reason = "left by a build that did not finish"
        removals.append({"kind": "staging", "path": str(staging), "reason": reason, **measure(staging)})
    return removals


# --- doing it --------------------------------------------------------------------

def apply(found: dict[str, Any], library_root: Path | None) -> dict[str, Any]:
    """Remove what ``plan`` listed. Each item is checked against the state directory again."""
    state = Path(found["state_directory"])
    done: dict[str, Any] = {"bytes": 0, "freed_bytes": 0, "files": 0, "left": [], "by_kind": {}}
    for item in found["remove"]:
        path = Path(item["path"])
        if item["kind"] == "release":
            results = [remove(path / name, state, library_root) for name in item["remove"]]
            write_json(path / PRUNED, {
                "schema_version": "1.0", "pruned_utc": utc_now(), "removed": item["remove"], "reason": item["reason"],
                "bytes": sum(r["bytes"] for r in results),
                "note": "reports/ and the top-level receipts are kept; the library holds what this release published"})
        else:
            results = [remove(path, state, library_root)]
        kind = done["by_kind"].setdefault(item["kind"], {"count": 0, "bytes": 0, "freed_bytes": 0})
        kind["count"] += 1
        for result in results:
            for field in ("bytes", "freed_bytes"):
                kind[field] += result[field]
                done[field] += result[field]
            done["files"] += result["files"]
            done["left"].extend(result["left"])
    return done


def prune(project_root: Path, config: dict[str, Any], library_root: Path, apply_changes: bool = False,
          now: float | None = None) -> dict[str, Any]:
    """Plan, and with ``apply_changes`` remove at once what the fresh plan lists."""
    found = plan(project_root, config, library_root, now)
    if not apply_changes:
        return {**found, "dry_run": True}
    return {**found, "dry_run": False, "result": apply(found, library_root)}


def summary(result: dict[str, Any]) -> dict[str, Any]:
    """The short form a run report keeps."""
    done = result.get("result") or {}
    return {"dry_run": result.get("dry_run"), "current_release": result.get("current_release"),
            "removed": {kind: values["count"] for kind, values in (done.get("by_kind") or {}).items()},
            "bytes": done.get("bytes", 0), "freed_bytes": done.get("freed_bytes", 0), "left": (done.get("left") or [])[:20]}


def after_publication(project_root: Path, config: dict[str, Any], library_root: Path) -> dict[str, Any]:
    """Prune once a publication is installed and verified. It never fails the publication:
    the library is already right, so a problem here is reported and the next run retries."""
    try:
        if not settings(config)["auto_prune"]:
            return {"skipped": "retention.auto_prune is false"}
        return summary(prune(project_root, config, library_root, apply_changes=True))
    except FAILURES as error:
        print(f"WARNING: pruning the state directory after publication failed: {error}", file=sys.stderr)
        return {"error": str(error)}


def sweep_staging(project_root: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Before a build stages: remove intake staging whose build has ended. Never fails the build."""
    try:
        state = state_directory(project_root, config)
        grace = float(settings(config)["grace_hours"]) * 3600
        removed = [remove(Path(item["path"]), state, None) for item in _staging_removals(state, time.time(), grace)]
        return {"removed": [r["path"] for r in removed], "freed_bytes": sum(r["freed_bytes"] for r in removed),
                "left": [line for r in removed for line in r["left"]][:20]}
    except FAILURES as error:
        print(f"WARNING: removing stale intake staging failed: {error}", file=sys.stderr)
        return {"error": str(error)}
