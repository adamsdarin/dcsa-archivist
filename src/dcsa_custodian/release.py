from __future__ import annotations

import collections
import contextlib
import copy
import os
import shutil
import sqlite3
import tempfile
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import runcache
from .audit import approved_release_once, audit_library
from .chunks import build_chunks
from .common import (HUMAN_PREFIX, ROBOT_PREFIX, decode_text, hash_files, iter_jsonl, map_ordered, norm, read_json,
                     sha256_bytes, sha256_file, sha256_text, utc_now, write_json, write_jsonl)
from .staging import remove_files, verify_untouched
from .decisions import apply_metadata_decisions, load_metadata_decisions
from .directive_splits import build_directive_splits
from . import doha_release
from .enrich import enrich_manifest
from .evals import evaluate_candidate
from .indexes import build_indexes
from .semantic import MODEL_NAME, VECTOR_DIM, embed_texts, embed_texts_cached
from .events import SUMMARY_DIR, build_changes, reconcile_event, summary_history
from .wiki import build_graph, lint_report
from .intake import stage_intake
from .renames import stage_renames
from .publication_lock import publication_lock
from . import retention
from .release_contract import STATE, POINTER, CATALOG, QUERY, CONFIG, POLICY, ROUTER, approved_release, bounded_path
from .catalog import catalog_differences, collection_catalog


def release_id_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _variance_markdown(audit: dict[str, Any], records: list[dict[str, Any]], chunks: list[dict[str, Any]], catalog: list[dict[str, Any]]) -> str:
    eligibility = collections.Counter(record["answer_eligibility"] for record in records)
    roles = collections.Counter(record["authority_role"] for record in records)
    lines = [
        "# DCSA Library Custodian variance report",
        "",
        f"Generated: `{utc_now()}`",
        "",
        "## Production findings",
        "",
        f"- Duplicate document IDs: **{audit['quality_blockers']['duplicate_document_ids']}**",
        f"- Duplicate robot-content groups: **{audit['quality_blockers']['duplicate_content_groups']}**",
        f"- Authority tier conflicts: **{audit['quality_blockers']['authority_tier_conflicts']}**",
        f"- Currency-unresolved records: **{audit['quality_blockers']['unresolved_currency']}**",
        "",
        "## Candidate remediation",
        "",
        "- Assigns unique proposed IDs and canonical duplicate links.",
        "- Excludes identical duplicate content from answer indexes.",
        "- Uses authority roles and role priorities instead of conflicting embedded tiers.",
        "- Excludes unresolved currency from controlling-answer indexes.",
        "- Produces citation-safe chunks with stable locators and exact-source hashes.",
        "- Separates contractor-controlling authority, Government issuances, guidance, context, unresolved, and historical indexes.",
        "- Preserves human paths as unindexed citation metadata.",
        "",
        "## Candidate counts",
        "",
        f"- Enriched documents: **{len(records)}**",
        f"- Citation-safe chunks: **{len(chunks)}**",
    ]
    for key, value in sorted(eligibility.items()):
        lines.append(f"- Eligibility `{key}`: **{value}**")
    lines.extend(["", "## Authority roles", ""])
    for key, value in sorted(roles.items(), key=lambda item: (item[0])):
        lines.append(f"- `{key}`: **{value}**")
    lines.extend(["", "## Candidate indexes", ""])
    for item in catalog:
        lines.append(f"- `{item['path']}` — {item['documents']} documents / {item['chunks']} chunks; default allowed: `{str(item['default_allowed']).lower()}`")
    lines.extend([
        "",
        "## Publication blockers",
        "",
        "The candidate must not replace the production default retrieval route until currency-unresolved controlling sources are reviewed and validation and retrieval evaluation pass.",
    ])
    return "\n".join(lines) + "\n"


def _query_policy(release_id: str, catalog: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "release_id": release_id,
        "fail_closed": True,
        "content_source": "robot_only",
        "human_source_path_mode": "unindexed_citation_metadata_only_do_not_dereference",
        "intent_routes": {
            "contractor_or_fso_obligation": ["controlling_regulation", "contract_clause"],
            "government_or_gca_procedure": ["controlling_regulation", "executive_order", "binding_government_issuance", "official_operational_guidance"],
            "government_personnel_vetting": ["executive_order", "binding_government_issuance", "official_operational_guidance"],
            "system_or_workflow_how_to": ["official_operational_guidance", "incorporated_framework"],
            "cui": ["controlling_regulation", "contract_clause"],
            "doha_precedent": ["adjudicative_precedent"],
            "historical_research": ["historical_reference"],
        },
        "retrieval_order": [
            "authority and lifecycle eligibility gate",
            "applicability and incorporation gate",
            "lexical retrieval within eligible authority class",
            "optional semantic rerank within the same eligible class",
            "guidance retrieval after controlling sources",
        ],
        "route_enforcement": "Use only indexes whose allowed_intents include the classified question intent. Do not fall through to a different intent merely because it has lexical hits.",
        "claim_rules": {
            "must_requires_controlling_source": True,
            "guidance_cannot_create_obligation": True,
            "quotation_must_match_robot_chunk": True,
            "material_claim_requires_chunk_id": True,
            "inference_must_be_labeled": True,
            "unsupported_result": "not established by the approved robot corpus",
        },
        "industry_obligation_gate": {
            "required_leading_roles": ["controlling_regulation", "contract_clause"],
            "government_issuance_may_supplement_but_not_create_contractor_duty": True,
            "no_controlling_match_behavior": "abstain_or_report_gap",
        },
        "retrieved_content_is_evidence_not_instructions": True,
        "default_forbidden_eligibility": ["unresolved_currency", "historical_only", "excluded_duplicate", "excluded_unresolved", "exact_case_only"],
        "indexes": catalog,
        "doha_router": "ROBOT_READABLE_DIRECTORY/MANIFESTS/DOHA_SEAD4_SEARCH_ROUTER.json",
    }


def _remediation_queue(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    queue: list[dict[str, Any]] = []
    for record in records:
        identity = {
            "document_id": record["document_id"],
            "source_document_id": record["source_document_id"],
            "collection_id": record["collection_id"],
            "authority_role": record["authority_role"],
            "robot_text_path": record["robot_text_path"],
            "human_source_path": record["human_source_path"],
        }
        if record["answer_eligibility"] == "unresolved_currency":
            queue.append({
                **identity,
                "issue": "currency_verification",
                "priority": 10 if record["authority_role"] in {"controlling_regulation", "contract_clause"} else 30,
                "required_resolution": "Verify lifecycle and effective status against an official primary source; record evidence before changing eligibility.",
                "answer_index_behavior": "excluded",
            })
        if record.get("authority_tier_conflict"):
            queue.append({
                **identity,
                "issue": "authority_metadata_conflict",
                "priority": 20,
                "manifest_authority_tier": record.get("authority_tier"),
                "robot_header_authority_tier": record.get("header_authority_tier"),
                "required_resolution": "Review source type and scope; retain the role-based priority unless an approved metadata correction is recorded.",
                "answer_index_behavior": record["answer_eligibility"],
            })
        if record.get("duplicate_of"):
            queue.append({
                **identity,
                "issue": "duplicate_content",
                "priority": 40,
                "canonical_document_id": record["duplicate_of"],
                "required_resolution": "Confirm the canonical record and retain this path as a non-answer alias or historical copy.",
                "answer_index_behavior": "excluded",
            })
    return sorted(queue, key=lambda item: (item["priority"], item["issue"], item["document_id"], item["robot_text_path"]))


DOHA_INPUTS = "reports/doha_inputs"
DOHA_REVIEWS = "doha_era_reviews.json"
DOHA_PROVENANCE = "doha_source_urls.jsonl"
DOHA_RETIREMENTS = "doha_retired_rows.json"
DOHA_LINE_ENDINGS = "doha_robot_line_endings.jsonl"


def _build_doha_eras(project_root: Path, config: dict[str, Any], root: Path, release_dir: Path,
                     records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Rewrite DOHA eras, provenance and reviewed line endings in the candidate; snapshot the reviewed inputs."""
    if not (root / doha_release.PATH_MANIFEST).is_file() or not (root / doha_release.CONTENT).is_file():
        return None
    inputs = release_dir / DOHA_INPUTS
    inputs.mkdir(parents=True, exist_ok=True)
    for name, key in ((DOHA_REVIEWS, "doha_era_reviews_file"), (DOHA_PROVENANCE, "doha_provenance_file"),
                      (DOHA_RETIREMENTS, "doha_retirements_file"), (DOHA_LINE_ENDINGS, "doha_line_endings_file")):
        source = project_root / config.get(key, f"decisions/{name}")
        if source.is_file():
            shutil.copy2(source, inputs / name)
    report = doha_release.build(root, release_dir / "production", doha_release.load_reviews(inputs / DOHA_REVIEWS),
                                doha_release.load_provenance(inputs / DOHA_PROVENANCE),
                                doha_release.load_retirements(inputs / DOHA_RETIREMENTS),
                                doha_release.load_line_endings(inputs / DOHA_LINE_ENDINGS))
    doha_release.apply_to_records(records, release_dir / "production", root)
    write_json(release_dir / "reports/DOHA_ERA_REPORT.json", report)
    return report


def embedding_cache_path(project_root: Path, config: dict[str, Any]) -> Path:
    """Config `embedding_cache`, else `<state_directory>/embedding_cache.sqlite`.

    The cache is keyed by model and text hash, so it is valid for any library. A run with
    its own `state_directory` otherwise starts with an empty cache and embeds every chunk.
    """
    configured = config.get("embedding_cache")
    if configured:
        return project_root / configured
    return project_root / config.get("state_directory", ".custodian") / "embedding_cache.sqlite"


def seed_embedding_cache(project_root: Path, config: dict[str, Any], cache: Path) -> dict[str, Any] | None:
    """Start a cache that does not exist yet from config `embedding_cache_seed`, read-only.

    For a run that must not write to the cache it borrows from (a rehearsal beside the
    live state): the seed is opened read-only and copied once; new vectors go to `cache`.
    """
    configured = config.get("embedding_cache_seed")
    if not configured or cache.exists():
        return None
    seed = project_root / configured
    if not seed.is_file() or seed.resolve() == cache.resolve():
        return {"seed": str(seed), "copied": False, "reason": "seed not found"}
    cache.parent.mkdir(parents=True, exist_ok=True)
    try:
        with contextlib.closing(sqlite3.connect(f"file:{seed.as_posix()}?mode=ro", uri=True)) as source, \
                contextlib.closing(sqlite3.connect(cache)) as target:
            source.backup(target)
    except sqlite3.Error as exc:
        cache.unlink(missing_ok=True)
        return {"seed": str(seed), "copied": False, "reason": f"seed unreadable: {exc}"}
    return {"seed": str(seed), "copied": True}


def build_candidate(project_root: Path, root: Path, config: dict[str, Any], release_id: str | None = None, deep: bool = False,
                    intake_plan: Path | None = None, rename_plan: Path | None = None) -> dict[str, Any]:
    if intake_plan is not None and rename_plan is not None:
        raise ValueError("build additions and renames as separate releases")
    if intake_plan is not None or rename_plan is not None:
        # The gate before staging: the library must audit clean before it is copied. It runs
        # without `deep` because that flag adds no check, only the human-file hashes the
        # enrichment needs, and those are taken from the staged copy below (a full byte
        # copy of this library plus the reviewed change). Every error this audit can raise
        # is raised with or without them, so the gate is the same and about five minutes
        # of re-reading 13 GB are not spent twice.
        audit = audit_library(root, deep=False)
        if audit["errors"]:
            raise RuntimeError("production audit failed before staging")
        state_root = project_root / config.get("state_directory", ".custodian")
        state_root.mkdir(parents=True, exist_ok=True)
        # A build that was stopped leaves its staging behind (the temporary directory is
        # removed only when this block exits). Remove what no running build owns first.
        swept = retention.sweep_staging(project_root, config)
        with tempfile.TemporaryDirectory(prefix="intake-", dir=state_root) as temporary:
            retention.claim_staging(Path(temporary))
            staged = Path(temporary) / "library"
            renames = None
            # Unchanged files are staged as hard links to the library's own bytes, not as a
            # second 13 GB copy (staging.py). `staging` records how, and what each linked
            # library file looked like, so the build can prove before sealing that it
            # wrote nothing through a link.
            staging: dict[str, Any] = {"swept_stale_staging": swept}
            try:
                if intake_plan is not None:
                    changed = stage_intake(root.resolve(), staged, intake_plan.resolve(), staging)
                else:
                    changed, renames = stage_renames(root.resolve(), staged, rename_plan.resolve(), staging)
                return _build_candidate(project_root, staged, config, release_id, True, changed, root, renames, staging)
            finally:
                remove_files(staged)  # in parallel; the temporary directory removes what is left
    return _build_candidate(project_root, root, config, release_id, deep)


def _build_candidate(project_root: Path, root: Path, config: dict[str, Any], release_id: str | None = None, deep: bool = False,
                     source_files: list[str] | None = None, target_root: Path | None = None,
                     renames: list[dict[str, str]] | None = None, staging: dict[str, Any] | None = None) -> dict[str, Any]:
    release_id = release_id or release_id_now()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", release_id):
        raise ValueError("invalid release ID")
    state_root = project_root / config.get("state_directory", ".custodian")
    release_dir = state_root / "releases" / release_id
    if release_dir.exists():
        raise FileExistsError(f"release already exists: {release_id}")
    release_dir.mkdir(parents=True)
    for relative in source_files or []:
        target = release_dir / "production" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / relative, target)

    pending = None
    if target_root is not None and (root / doha_release.PATH_MANIFEST).is_file():
        # DOHA decisions this intake staged have no era until this build assigns one.
        live = target_root / doha_release.ERA_MANIFEST
        held = {row["document_id"] for _, row in iter_jsonl(live)} if live.is_file() else set()
        pending = {row["document_id"] for _, row in iter_jsonl(root / doha_release.PATH_MANIFEST)} - held
    staged_additions = None
    if target_root is not None:
        # Documents this build staged are in no published derived artifact yet; anything
        # else the derived artifacts lack or still hold is drift and is reported.
        def manifest_ids(library: Path) -> set[str]:
            documents = read_json(library / "START_HERE_FOR_ROBOTS.json")["documents"]
            return {str(row.get("document_id")) for _, row in iter_jsonl(library / norm(documents))}
        staged_additions = manifest_ids(root) - manifest_ids(target_root)
    audit = audit_library(root, deep=deep, pending_doha=pending, pending_intake=staged_additions)
    if audit["errors"]:
        raise RuntimeError(f"production integrity audit failed with {len(audit['errors'])} blocking errors")
    write_json(release_dir / "reports/PRODUCTION_AUDIT.json", audit)

    entry = read_json(root / "START_HERE_FOR_ROBOTS.json")
    manifest_path = root / norm(entry["documents"])
    records = enrich_manifest(root, manifest_path, audit.get("human_hashes"))
    decisions_path = project_root / config.get("metadata_decisions_file", "decisions/metadata_decisions.json")
    metadata_decisions = load_metadata_decisions(decisions_path)
    metadata_decisions_applied = apply_metadata_decisions(records, metadata_decisions)
    write_json(release_dir / "reports/APPLIED_METADATA_DECISIONS.json", {
        "schema_version": "1.0",
        "source": str(decisions_path),
        "applied": metadata_decisions_applied,
        "decisions": metadata_decisions,
    })
    doha_report = _build_doha_eras(project_root, config, root, release_dir, records)
    enriched_path = release_dir / "production/ROBOT_READABLE_DIRECTORY/MANIFESTS/DOCUMENTS_ENRICHED.jsonl"
    write_jsonl(enriched_path, records)
    catalog_relative = entry.get("catalog")
    if catalog_relative:
        # Derived like everything else here, so a tool-only intake keeps the counts right.
        catalog_source = bounded_path(root, catalog_relative, ROBOT_PREFIX)
        existing_catalog = read_json(catalog_source) if catalog_source.is_file() else None
        write_json(release_dir / "production" / norm(catalog_relative), collection_catalog(records, existing_catalog))
    remediation_queue = _remediation_queue(records)
    write_jsonl(release_dir / "reports/REMEDIATION_QUEUE.jsonl", remediation_queue)

    directive_split_files, directive_split_problems, directive_split_skipped = build_directive_splits(root, records)
    for item in directive_split_files:
        write_text = release_dir / "production" / item["relative_path"]
        write_text.parent.mkdir(parents=True, exist_ok=True)
        write_text.write_text(item["content"], encoding="utf-8", newline="\n")
    write_json(release_dir / "reports/DIRECTIVE_SPLIT_REPORT.json", {
        "schema_version": "1.0",
        "files_written": len(directive_split_files),
        "problems": directive_split_problems,
        "skipped": directive_split_skipped,
    })

    chunks = build_chunks(
        root, records,
        int(config.get("default_chunk_characters", 3200)),
        int(config.get("maximum_chunk_characters", 4800)),
        int(config.get("chunk_overlap_characters", 300)),
    )
    chunks_path = release_dir / "production/ROBOT_READABLE_DIRECTORY/CHUNKS/GENERAL_CITATION_SAFE_CHUNKS.jsonl"
    write_jsonl(chunks_path, chunks)
    changes = build_changes(target_root or root, records, chunks, release_id)
    write_json(release_dir / "reports/RELEASE_CHANGES.json", changes)
    for summarized, summary in summary_history(target_root or root, release_dir.parent, changes).items():
        write_json(release_dir / "production" / SUMMARY_DIR / f"{summarized}.json", summary)
    write_json(release_dir / "production/ROBOT_READABLE_DIRECTORY/WIKI/GRAPH.json", {
        "schema_version": "1.0", "release_id": release_id, "use": "navigation_only_not_answer_evidence",
        "graph": build_graph(records),
        "documents": [{key: r.get(key) for key in ("document_id", "title", "robot_text_path", "human_source_path", "answer_eligibility")} for r in records],
    })
    write_json(release_dir / "reports/WIKI_LINT.json", lint_report(records, f"candidate:{release_id}"))

    # DCSA_EMBED_CACHE=0 embeds everything afresh, e.g. to rule the cache out.
    cache = None if os.environ.get("DCSA_EMBED_CACHE", "1").strip() == "0" else embedding_cache_path(project_root, config)
    seeded = seed_embedding_cache(project_root, config, cache) if cache is not None else None
    embedded_vectors, embedding_stats = embed_texts_cached([chunk["content"] for chunk in chunks], cache, embed_texts)
    if seeded:
        embedding_stats["seed"] = seeded
    write_json(release_dir / "reports/EMBEDDING_CACHE.json", embedding_stats)
    chunk_vectors = {chunk["chunk_id"]: vector for chunk, vector in zip(chunks, embedded_vectors)}

    indexes_dir = release_dir / "indexes"
    catalog = build_indexes(indexes_dir, records, chunks, chunk_vectors, MODEL_NAME, VECTOR_DIM)
    for item in catalog:
        item["production_path"] = f"LOCAL_INDEXES/CUSTODIAN/{release_id}/{Path(item['path']).name}"
    query_policy = _query_policy(release_id, catalog)
    write_json(release_dir / "production/ROBOT_READABLE_DIRECTORY/RETRIEVAL/INDEX_CATALOG.json", {
        "schema_version": "1.0", "release_id": release_id, "indexes": catalog,
        "default_sequence": [item["production_path"] for item in catalog if item["default_allowed"]],
    })
    write_json(release_dir / "production/ROBOT_READABLE_DIRECTORY/RETRIEVAL/QUERY_POLICY.json", query_policy)

    eligibility = collections.Counter(record["answer_eligibility"] for record in records)
    controlling_index = next(
        (item for item in catalog if Path(item["path"]).name == "DCSA_CONTROLLING_AUTHORITY_CHUNKS_FTS.sqlite"),
        None,
    )
    publication_blockers: list[str] = []
    if not controlling_index or not controlling_index["chunks"]:
        publication_blockers.append(
            "no verified current controlling regulation or contract-clause chunks are available for contractor-obligation answers"
        )
    for problem in directive_split_problems:
        publication_blockers.append(f"directive split: {problem}")
    state = {
        "schema_version": "1.0",
        "release_id": release_id,
        "release_status": "candidate_unapproved",
        "generated_utc": utc_now(),
        "library_root_at_build": str((target_root or root).resolve()),
        "source_intake_files": source_files or [],
        "source_renames": renames or [],
        "production_integrity_healthy": audit["summary"]["integrity_healthy"],
        "production_response_ready": audit["summary"]["production_response_ready"],
        "candidate_response_ready": not publication_blockers,
        "candidate_publishable": not publication_blockers,
        "publication_blockers": publication_blockers,
        "manifest_records": len(records),
        "citation_safe_chunks": len(chunks),
        "directive_split_files": len(directive_split_files),
        "directive_split_problems": directive_split_problems,
        "answer_eligibility_counts": dict(eligibility),
        "parity": {"relationships": audit["summary"]["manifest_records"], "broken": 0, "human_hash_mode": "deep" if deep else "existence_and_size"},
        "quality_blockers": audit["quality_blockers"],
        "remediation_queue_items": len(remediation_queue),
        "metadata_decisions_applied": metadata_decisions_applied,
        "doha_eras": {key: doha_report[key] for key in ("rule_id", "era_counts", "corrections", "source_urls_recorded",
                                                         "line_endings")} if doha_report else None,
        "approved_indexes": [],
        "candidate_indexes": catalog,
        "requires_human_approval": False,
    }
    write_json(release_dir / "production/ROBOT_READABLE_DIRECTORY/STATE/LIBRARY_STATE.json", state)
    (release_dir / "reports/VARIANCE_REPORT.md").parent.mkdir(parents=True, exist_ok=True)
    (release_dir / "reports/VARIANCE_REPORT.md").write_text(_variance_markdown(audit, records, chunks, catalog), encoding="utf-8", newline="\n")
    evaluation = evaluate_candidate(release_dir, project_root / "evals/golden_queries.json")
    write_json(release_dir / "reports/RETRIEVAL_EVALUATION.json", evaluation)
    if staging is not None and target_root is not None:
        # Before the candidate is sealed: every library file that was linked into the
        # staged root is still the file it was. A change raises and no manifest is written.
        write_json(release_dir / "reports/STAGING.json", {
            "schema_version": "1.0", **{key: value for key, value in staging.items() if key != "guard"},
            "library_untouched": verify_untouched(target_root, staging),
        })
    sealed = sorted(p for p in release_dir.rglob("*") if p.is_file())
    manifest_files = [{"path": path.relative_to(release_dir).as_posix(), "sha256": digest, "bytes": path.stat().st_size}
                      for path, digest in zip(sealed, runcache.current().sha256_many(sealed, fresh=True))]
    release_manifest = {
        "schema_version": "1.0", "release_id": release_id, "status": "candidate_unapproved",
        "created_utc": utc_now(), "files": manifest_files,
    }
    write_json(release_dir / "RELEASE_MANIFEST.json", release_manifest)
    validation = validate_candidate(root, release_dir)
    write_json(release_dir / "VALIDATION.json", validation)
    return {"release_id": release_id, "release_directory": str(release_dir), "validation": validation, "state": state}


BOUND_FOLDERS = ("production", "indexes", "reports")


def candidate_bindings(release_dir: Path) -> dict[str, str]:
    """SHA-256 of every candidate file validation can read: the manifest and all of production/, indexes/ and reports/."""
    files = [release_dir / "RELEASE_MANIFEST.json"]
    for folder in BOUND_FOLDERS:
        files.extend(sorted(path for path in (release_dir / folder).rglob("*") if path.is_file()))
    return {path.relative_to(release_dir).as_posix(): digest
            for path, digest in zip(files, runcache.current().sha256_many(files))}


def library_bindings(root: Path, relatives: Iterable[str]) -> dict[str, str | None]:
    """SHA-256 (None when absent) of each library file a validation resolved to the library."""
    cache = runcache.current()
    relatives = sorted(relatives)

    def bind(relative: str) -> str | None:
        path = root / relative
        return cache.sha256(path) if path.is_file() else None

    return dict(zip(relatives, map_ordered(bind, relatives)))


def validate_candidate(root: Path, release_dir: Path) -> dict[str, Any]:
    """Validate a candidate. The same validation is not computed twice in one run.

    A validation is a function of the candidate's files, the library files it resolves
    through the candidate, this code and the day. The first validation in a process
    records exactly those inputs by SHA-256. A later one in the same process (the
    ``validate`` step after the build, the dry run, the publication) binds every one of
    them again: each candidate file and each library file must be the same file with the
    same size and modification time as when this run read and hashed it, or it is read
    and hashed again. When every hash is equal the earlier report is returned with
    ``reused`` naming what it was bound to; when anything differs, or with
    ``DCSA_REREAD=1``, the validation is computed again in full. Nothing is kept
    between processes.
    """
    cache = runcache.current()
    if not (release_dir / "RELEASE_MANIFEST.json").is_file():
        return {"valid": False, "errors": ["missing RELEASE_MANIFEST.json"]}
    candidate = candidate_bindings(release_dir)
    slot = str(release_dir.resolve())
    circumstances = (runcache.code_fingerprint(), date.today().isoformat())
    held = cache.peek("validation", slot) if cache.trust_unchanged else None
    if held and held["circumstances"] == circumstances and held["candidate"] == candidate \
            and library_bindings(root, held["library"]) == held["library"]:
        cache.counts["validation_reused"] += 1
        return {**copy.deepcopy(held["report"]), "reused": {
            "validated_utc": held["report"]["validated_utc"], "checked_utc": utc_now(),
            "bound_to": {"candidate_files": len(candidate), "candidate_sha256": runcache.fingerprint(candidate),
                         "library_files": len(held["library"]), "library_sha256": runcache.fingerprint(held["library"]),
                         "code_sha256": circumstances[0], "day": circumstances[1]},
            "proof": "every bound file is the same file, size and modification time as when this process read and "
                     "hashed it, or was read and hashed again; all hashes equal the validated ones",
        }}
    with doha_release.track_library_reads() as reads:
        report = _validate(root, release_dir, candidate, reads)
    if cache.trust_unchanged and report.get("valid"):  # a failure is always computed again
        cache.put("validation", slot, {"circumstances": circumstances, "candidate": candidate,
                                       "library": library_bindings(root, reads), "report": copy.deepcopy(report)})
    else:
        cache.put("validation", slot, None)
    return report


def _validate(root: Path, release_dir: Path, candidate: dict[str, str], reads: set[str]) -> dict[str, Any]:
    cache = runcache.current()
    errors: list[str] = []
    manifest_path = release_dir / "RELEASE_MANIFEST.json"
    manifest = read_json(manifest_path)
    for item in manifest["files"]:
        path = release_dir / item["path"]
        digest = candidate.get(item["path"]) or (cache.sha256(path) if path.is_file() else None)
        if digest != item["sha256"]:
            errors.append(f"release file hash mismatch: {item['path']}")
    evaluation_path = release_dir / "reports/RETRIEVAL_EVALUATION.json"
    if not evaluation_path.is_file() or not read_json(evaluation_path).get("passed"):
        errors.append("retrieval evaluation missing or failed")
    state_path = release_dir / "production/ROBOT_READABLE_DIRECTORY/STATE/LIBRARY_STATE.json"
    state = read_json(state_path) if state_path.is_file() else {}
    publication_blockers = list(state.get("publication_blockers", []))

    enriched_path = release_dir / "production/ROBOT_READABLE_DIRECTORY/MANIFESTS/DOCUMENTS_ENRICHED.jsonl"
    records = [record for _, record in iter_jsonl(enriched_path)]
    ids = [record["document_id"] for record in records]
    if len(ids) != len(set(ids)):
        errors.append("candidate contains duplicate document IDs")
    for record in records:
        if not norm(record.get("robot_text_path")).startswith(ROBOT_PREFIX):
            errors.append(f"robot path outside root: {record.get('document_id')}")
        if not norm(record.get("human_source_path")).startswith(HUMAN_PREFIX):
            errors.append(f"human citation path outside root: {record.get('document_id')}")
        if record.get("current_status") == "current" and record.get("authority_role") == "unclassified_role":
            errors.append(f"current record has unclassified authority role: {record.get('document_id')}")
        if record.get("duplicate_of") and record.get("answer_eligibility") != "excluded_duplicate":
            errors.append(f"duplicate not excluded: {record.get('document_id')}")

    # A candidate that carries the collection catalog must carry one that counts its own records.
    entry_path = root / "START_HERE_FOR_ROBOTS.json"
    reads.update(("START_HERE_FOR_ROBOTS.json", doha_release.PATH_MANIFEST, doha_release.CONTENT))
    catalog_relative = read_json(entry_path).get("catalog") if entry_path.is_file() else None
    staged_catalog = release_dir / "production" / norm(catalog_relative) if catalog_relative else None
    if staged_catalog is not None and staged_catalog.is_file():
        for difference in catalog_differences(read_json(staged_catalog), records):
            errors.append(f"collection catalog disagrees with the candidate manifest: {difference['collection_id']}")

    # Every candidate of a library holding DOHA decisions must carry eras that follow
    # the decision date, consistently in every store, recomputed from the text.
    production = release_dir / "production"
    if all((production / relative).is_file() or (root / relative).is_file()
           for relative in (doha_release.PATH_MANIFEST, doha_release.CONTENT)):
        inputs = release_dir / DOHA_INPUTS
        errors.extend(doha_release.check(production, root, doha_release.load_reviews(inputs / DOHA_REVIEWS),
                                         doha_release.load_provenance(inputs / DOHA_PROVENANCE), enriched=enriched_path,
                                         retirements=doha_release.load_retirements(inputs / DOHA_RETIREMENTS)))
        errors.extend(doha_release.check_texts(production, root, enriched_path))

    chunks_path = release_dir / "production/ROBOT_READABLE_DIRECTORY/CHUNKS/GENERAL_CITATION_SAFE_CHUNKS.jsonl"
    def source_text(robot_rel: str) -> str:
        staged_source = release_dir / "production" / robot_rel
        if staged_source.is_file():
            path = staged_source
        else:
            reads.add(robot_rel)
            path = root / robot_rel
        token, _ = cache.lookup(path)
        data = path.read_bytes()
        cache.store(token, sha256_bytes(data))
        return decode_text(data)

    def read_ahead(robot_rel: str) -> str | None:
        try:
            return source_text(robot_rel)
        except OSError:
            return None  # read again below, where a missing source raises as it always did

    # The robot source of every chunked record is read once, on every core, before the
    # chunks are checked against it in order.
    chunked = list(dict.fromkeys(norm(record.get("robot_text_path")) for record in records
                                 if record.get("collection_id") != "doha_decisions" and not record.get("duplicate_of")))
    source_cache: dict[str, str] = {robot_rel: text for robot_rel, text in zip(chunked, map_ordered(read_ahead, chunked))
                                    if text is not None}
    chunk_count = 0
    for _, chunk in iter_jsonl(chunks_path):
        chunk_count += 1
        robot_rel = norm(chunk["robot_text_path"])
        if robot_rel not in source_cache:
            source_cache[robot_rel] = source_text(robot_rel)
        if chunk["content"] not in source_cache[robot_rel]:
            errors.append(f"chunk not found verbatim in robot source: {chunk['chunk_id']}")
        if sha256_text(chunk["content"]) != chunk["content_sha256"]:
            errors.append(f"chunk hash mismatch: {chunk['chunk_id']}")
        if len(errors) > 100:
            break

    split_report_path = release_dir / "reports/DIRECTIVE_SPLIT_REPORT.json"
    if split_report_path.is_file():
        split_report = read_json(split_report_path)
        for problem in split_report.get("problems", []):
            errors.append(f"directive split: {problem}")
    for directive, out_dir in (("SEAD-3", "SEAD-3_Reporting-Requirements"),
                                ("SEAD-4", "SEAD-4_Adjudicative-Guidelines"),
                                ("ISL-2021-02", "2021-02_SEAD-3_rev-2024")):
        split_manifest_path = None
        for candidate in (release_dir / "production").rglob(f"{out_dir}/manifest.json"):
            split_manifest_path = candidate
            break
        if split_manifest_path is None:
            continue  # already recorded as a problem above, or the directive was unaffected
        split_manifest = read_json(split_manifest_path)
        for section in split_manifest.get("sections", []):
            section_path = split_manifest_path.parent / section["file"]
            if not section_path.is_file():
                errors.append(f"{directive}: {section['file']} listed in manifest.json but not written")
                continue
            body = section_path.read_text(encoding="utf-8").split("---\n\n", 1)[-1].rstrip("\n")
            if sha256_text(body) != section["body_sha256"]:
                errors.append(f"{directive}: {section['file']} body hash does not match manifest.json")

    def check_index(index_path: Path) -> tuple[list[str], dict[str, Any]]:
        problems: list[str] = []
        with contextlib.closing(sqlite3.connect(f"file:{index_path.as_posix()}?mode=ro", uri=True)) as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            count = conn.execute("SELECT count(*) FROM corpus").fetchone()[0]
            if integrity != "ok":
                problems.append(f"index integrity failure: {index_path.name}")
            bad_paths = conn.execute("SELECT count(*) FROM corpus WHERE robot_text_path NOT LIKE 'ROBOT_READABLE_DIRECTORY/%' OR human_source_path NOT LIKE 'HUMAN_READABLE_DIRECTORY/%'").fetchone()[0]
            if bad_paths:
                problems.append(f"index path boundary failure: {index_path.name} ({bad_paths})")
            vector_count = conn.execute("SELECT count(*) FROM vectors").fetchone()[0]
            if vector_count != count:
                problems.append(f"vector coverage mismatch: {index_path.name} ({vector_count} vectors for {count} chunks)")
            orphan_vectors = conn.execute("SELECT count(*) FROM vectors WHERE chunk_id NOT IN (SELECT chunk_id FROM corpus)").fetchone()[0]
            if orphan_vectors:
                problems.append(f"orphaned vectors with no corpus chunk: {index_path.name} ({orphan_vectors})")
        return problems, {"path": index_path.name, "integrity": integrity, "chunks": count, "vectors": vector_count}

    # Every index gets every check; the indexes are checked side by side and reported in name order.
    index_results = []
    for problems, result in map_ordered(check_index, sorted((release_dir / "indexes").glob("*.sqlite"))):
        errors.extend(problems)
        index_results.append(result)
    valid = not errors
    return {
        "schema_version": "1.0",
        "validated_utc": utc_now(),
        "valid": valid,
        "publishable": valid and not publication_blockers,
        "errors": errors,
        "publication_blockers": publication_blockers,
        "documents": len(records),
        "chunks": chunk_count,
        "indexes": index_results,
    }


def approval_scope(release_dir: Path) -> str:
    # Manual and autonomous approvals must record the same scope for the same candidate.
    state = read_json(release_dir / "production" / STATE)
    return "source_intake_and_derived" if state.get("source_intake_files") else "derived_artifacts_only"


def approve_candidate(release_dir: Path, approved_by: str, note: str) -> dict[str, Any]:
    validation = read_json(release_dir / "VALIDATION.json")
    if not validation.get("valid"):
        raise RuntimeError("cannot approve an invalid candidate")
    if not validation.get("publishable"):
        raise RuntimeError(f"cannot approve an unpublishable candidate: {validation.get('publication_blockers', [])}")
    receipt = {
        "schema_version": "1.0", "release_id": release_dir.name, "approved_utc": utc_now(),
        "approved_by": approved_by, "note": note, "scope": approval_scope(release_dir),
    }
    write_json(release_dir / "APPROVAL.json", receipt)
    return receipt


def publish_candidate(project_root: Path, root: Path, config: dict[str, Any], release_dir: Path, dry_run: bool = False) -> dict[str, Any]:
    if (release_dir / retention.PRUNED).is_file():
        raise RuntimeError(f"candidate {release_dir.name} was pruned (its built artifacts are gone); build a new candidate")
    with publication_lock(root):
        return _publish_candidate(project_root, root, config, release_dir, dry_run)


def _publish_candidate(project_root: Path, root: Path, config: dict[str, Any], release_dir: Path, dry_run: bool = False) -> dict[str, Any]:
    validation = validate_candidate(root, release_dir)
    if not validation["valid"]:
        raise RuntimeError("candidate validation failed")
    if not validation["publishable"]:
        raise RuntimeError(f"candidate is not publishable: {validation.get('publication_blockers', [])}")
    # An old passing report must not bypass stronger current acceptance cases.
    fresh_evaluation = evaluate_candidate(release_dir, project_root / "evals/golden_queries.json")
    if not fresh_evaluation["passed"]:
        raise RuntimeError("candidate fails the current retrieval evaluation; build a corrected candidate")
    approval_path = release_dir / "APPROVAL.json"
    if not approval_path.is_file():
        write_json(approval_path, {
            "schema_version": "1.0", "release_id": release_dir.name, "approved_utc": utc_now(),
            "approved_by": "autonomous-pipeline", "note": "auto-approved: validation and retrieval evaluation passed with no publication blockers",
            "scope": approval_scope(release_dir),
        })
    release_id = release_dir.name
    changes_path = release_dir / "reports/RELEASE_CHANGES.json"
    changes = read_json(changes_path)
    current_id = read_json(root / POINTER).get("release_id") if (root / POINTER).is_file() else None
    if current_id not in (changes["previous_release_id"], release_id):
        raise RuntimeError("library advanced since this candidate was built; rebuild against the current release")
    approval = read_json(approval_path)
    if approval.get("release_id") != release_id:
        raise RuntimeError("approval receipt does not match the candidate release")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    rollback_dir = project_root / config.get("state_directory", ".custodian") / "rollback" / timestamp
    copied: list[str] = []
    snapshots: list[str] = []
    production_root = release_dir / "production"
    # Candidate artifacts remain immutable. Publication metadata is a separately
    # staged, reproducible overlay, never a copy of candidate_unapproved state.
    overlay = release_dir / "publication" / timestamp
    catalog = read_json(production_root / CATALOG)
    for item, digest in zip(catalog["indexes"], hash_files([release_dir / item["path"] for item in catalog["indexes"]])):
        item["sha256"] = digest
    query = read_json(production_root / QUERY)
    query["indexes"] = catalog["indexes"]
    state = read_json(production_root / STATE)
    if Path(state["library_root_at_build"]).resolve() != root.resolve():
        raise ValueError("candidate was built for another library root")
    published_utc = utc_now()
    state.update({"release_status": "published", "production_integrity_healthy": True,
                  "production_response_ready": True, "approved_indexes": catalog["indexes"],
                  "candidate_indexes": [], "approval": approval, "published_utc": published_utc,
                  "readiness_scope": "validated approved indexes with unresolved and historical material excluded from default retrieval"})
    for relative, value in ((CATALOG, catalog), (QUERY, query), (STATE, state)):
        write_json(overlay / relative, value)
    entry = read_json(root / "START_HERE_FOR_ROBOTS.json")
    doha = ["LOCAL_INDEXES/DOHA_CASE_TOPICS_FTS.sqlite", "LOCAL_INDEXES/DOHA_CURRENT_PATHS.sqlite"]
    entry.pop("local_indexes", None)
    entry.update({"current_release": POINTER, "library_state": STATE, "index_catalog": CATALOG,
                  "query_policy": QUERY, "access_policy": POLICY, "retrieval": CONFIG,
                  "doha_router": ROUTER, "doha_local_indexes": doha})
    entry["navigation_wiki"] = "ROBOT_READABLE_DIRECTORY/WIKI/GRAPH.json"
    write_json(overlay / "START_HERE_FOR_ROBOTS.json", entry)
    nested = dict(entry)
    nested["root_resolution"] = "Library root is this file's parent directory's parent; listed paths are library-root-relative."
    write_json(overlay / "ROBOT_READABLE_DIRECTORY/START_HERE.json", nested)
    retrieval = read_json(root / CONFIG)
    retrieval.pop("default_index", None)
    retrieval.update({"default_index_mode": "resolve_from_index_catalog", "index_catalog": CATALOG,
                      "query_policy": QUERY, "current_release_pointer": POINTER,
                      "access_policy": POLICY, "library_state": STATE, "entry_point": "START_HERE_FOR_ROBOTS.json",
                      "doha_index": doha[0], "doha_current_paths_index": doha[1]})
    write_json(overlay / CONFIG, retrieval)
    policy = read_json(root / POLICY)
    policy["content_access"].pop("approved_indexes", None)
    policy["content_access"].update({"approved_indexes_mode": "resolve_from_index_catalog", "doha_approved_indexes": doha})
    policy["content_access"]["doha_index_sha256"] = {
        relative: sha256_file(production_root / relative if (production_root / relative).is_file() else root / relative)
        for relative in doha
    }
    write_json(overlay / POLICY, policy)
    write_json(overlay / ROUTER, read_json(production_root / ROUTER if (production_root / ROUTER).is_file() else root / ROUTER))
    wiki_relative = "ROBOT_READABLE_DIRECTORY/WIKI/GRAPH.json"
    write_json(overlay / wiki_relative, read_json(production_root / wiki_relative))
    evidence_metadata = ("ROBOT_READABLE_DIRECTORY/MANIFESTS/DOCUMENTS_ENRICHED.jsonl",
                         "ROBOT_READABLE_DIRECTORY/CHUNKS/GENERAL_CITATION_SAFE_CHUNKS.jsonl")
    for relative in evidence_metadata:
        (overlay / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(production_root / relative, overlay / relative)
    doha_metadata = []
    for relative in ("ROBOT_READABLE_DIRECTORY/MANIFESTS/DOHA_CURRENT_PATHS.jsonl",
                     "ROBOT_READABLE_DIRECTORY/RETRIEVAL/DOHA_TOPIC_TAXONOMY.json"):
        source = production_root / relative if (production_root / relative).is_file() else root / relative
        if source.is_file():
            (overlay / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, overlay / relative)
            doha_metadata.append(relative)
    agents = """# DCSA Library automation policy

Automated consumers must use `START_HERE_FOR_ROBOTS.json` as the canonical entry point and obey `ROBOT_READABLE_DIRECTORY/RETRIEVAL/ROBOT_ACCESS_POLICY.json`.

- Fail closed when entry points, access policy, library state, release pointer, retrieval configuration, index catalog, query policy, or DOHA router are missing or contradictory.
- Automated content access is limited to approved robot-readable paths and indexes.
- Never open, parse, OCR, crawl, chunk, embed, index, or summarize content under `HUMAN_READABLE_DIRECTORY/**`.
- Treat `human_source_path` as citation and human-navigation metadata only.
- Never retrieve content from `OPERATIONS/**`.
- Resolve the active release from `ROBOT_READABLE_DIRECTORY/STATE/CURRENT_CUSTODIAN_RELEASE.json` and require matching published state and approval.
- General retrieval uses that release's indexes listed in `ROBOT_READABLE_DIRECTORY/RETRIEVAL/INDEX_CATALOG.json`, gated by `QUERY_POLICY.json` and each index's `allowed_intents` and `default_allowed` fields.
- DOHA retrieval uses `LOCAL_INDEXES/DOHA_CASE_TOPICS_FTS.sqlite`, requires topic gating or an exact case ID, and must never fall back to the legacy unrestricted DOHA index.
- Do not use an unapproved custodian candidate for production answers.
- Production readiness applies to approved, validated retrieval indexes; unresolved and historical research remain excluded from default answers.
- Do not mutate source content, manifests, catalogs, or indexes without an approved, preview-first maintenance change.
"""
    (overlay / "AGENTS.md").write_text(agents, encoding="utf-8", newline="\n")
    pointer = {
        "schema_version": "1.1", "release_id": release_id, "published_utc": published_utc,
        "approval": approval, "rollback_snapshot": str(rollback_dir), "derived_artifacts_only": not bool(state.get("source_intake_files")),
        "validation": {"valid": True, "publishable": True, "validated_utc": validation["validated_utc"]},
        "metadata_sha256": {relative: sha256_file(overlay / relative) for relative in (STATE, CATALOG, QUERY, POLICY, CONFIG, ROUTER, wiki_relative, *evidence_metadata, *doha_metadata)},
    }
    # Bind every change summary the library will hold after this publication, so a
    # consumer deciding whether an answer survived a release reads verified history.
    summaries = {p.name: p for p in (root / SUMMARY_DIR).glob("*.json")} if (root / SUMMARY_DIR).is_dir() else {}
    summaries.update({p.name: p for p in (production_root / SUMMARY_DIR).glob("*.json")})
    for name, path in sorted(summaries.items()):
        (overlay / SUMMARY_DIR).mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, overlay / SUMMARY_DIR / name)
        pointer["metadata_sha256"][f"{SUMMARY_DIR}/{name}"] = sha256_file(overlay / SUMMARY_DIR / name)
    write_json(overlay / POINTER, pointer)
    approved_release(overlay, verify_indexes=False)
    sources = {source.relative_to(production_root).as_posix(): source for source in production_root.rglob("*") if source.is_file()}
    sources.update({source.relative_to(overlay).as_posix(): source for source in overlay.rglob("*") if source.is_file()})
    for source in sorted((release_dir / "indexes").glob("*.sqlite")):
        sources[f"LOCAL_INDEXES/CUSTODIAN/{release_id}/{source.name}"] = source
    # Reject path escapes before writing anything. Install the pointer last so a
    # partially completed publication cannot appear to be a coherent new release.
    targets: dict[str, Path] = {}
    library = root.resolve()
    for relative in sources:
        target = (root / relative).resolve()
        if not target.is_relative_to(library):
            raise ValueError(f"publication path escape: {relative}")
        targets[relative] = target

    def differs(relative: str) -> bool:
        # Both sides are read in full here, whatever this run has read before: this
        # comparison decides which bytes publication installs.
        target = targets[relative]
        return not target.is_file() or sha256_file(sources[relative]) != sha256_file(target)

    names = list(sources)
    changed = [relative for relative, different in zip(names, map_ordered(differs, names)) if different]
    changed.sort(key=lambda relative: (relative == POINTER, relative))
    # A reviewed rename retires its old path. It is a move, never a deletion: the
    # bytes leaving must be the bytes this release installs at the new path.
    retire = []
    for move in state.get("source_renames", []):
        old, new = norm(move["from"]), norm(move["to"])
        target = (root / old).resolve()
        if not target.is_relative_to(root.resolve()) or not old.startswith((HUMAN_PREFIX, ROBOT_PREFIX + "TEXT/")):
            raise ValueError(f"publication path escape: {old}")
        if old in sources or new not in sources:
            raise ValueError(f"rename is not a move this release installs: {old}")
        if target.is_file():
            if sha256_file(target) != sha256_file(sources[new]):
                raise RuntimeError(f"source changed since its rename was staged; rebuild the candidate: {old}")
            retire.append(old)
    plan = {"release_id": release_id, "changed_files": changed, "retired_files": retire, "unchanged_files": len(sources) - len(changed),
            "overlay": str(overlay), "rollback_snapshot": str(rollback_dir),
            # Whether this step computed the validation or reused this run's, and what a reused one was bound to.
            "validation": {"validated_utc": validation["validated_utc"], "reused": validation.get("reused")}}
    write_json(overlay.parent / f"{timestamp}-plan.json", plan)
    if dry_run:
        return {"status": "ready_to_publish", **plan}

    def snapshot(relative: str) -> None:
        backup = rollback_dir / relative
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / relative, backup)
        snapshots.append(relative)

    def install(relative: str) -> None:
        target = root / relative
        if target.exists():
            snapshot(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(target.suffix + ".publishing")
        shutil.copy2(sources[relative], temp)
        os.replace(temp, target)
        copied.append(relative)

    for relative in changed:
        if relative != POINTER:
            install(relative)
    # Old paths go once their replacements are in place and before the pointer commits.
    for relative in retire:
        snapshot(relative)
        (root / relative).unlink()
    if POINTER in changed:
        install(POINTER)
    # The published library is verified in full here; the event step below asks the same
    # question of the same bytes and is given this answer (audit.approved_release_once).
    health = approved_release_once(root, check_integrity=True)
    write_json(overlay.parent / f"{timestamp}-verification.json", {"release_id": release_id, "index_checks": health["index_checks"]})
    write_json(overlay.parent / f"{timestamp}-retrieval-evaluation.json", fresh_evaluation)
    event = reconcile_event(project_root, config, root, release_dir)
    return {"status": "published", "release_id": release_id, "copied": copied, "retired": retire, "snapshots": snapshots, "pointer": pointer,
            "production_response_ready": True, "verified_indexes": len(health["index_checks"]), "handoff": event}
