#!/usr/bin/env python3
"""Guarded Staging-only ingestion & rollback CLI for multi-agency Beta catalog.

Default mode is dry-run plan only (zero network, DB, or filesystem writes).
- --fetch-official downloads from the exact allowlisted HTTPS URL (with
  same-allowlist redirect enforcement), runs batched Document v2 extraction
  and chunking, and reports an ingestion quality summary without writing.
- --write --confirm-staging-write requires Staging runtime verification and
  the least-privilege `ai_knowledge_writer_staging` role, commits atomically
  into `jason-os-knowledge-db-staging`, verifies post-write DB integrity, and
  atomically installs the 0600 PDF cache + verified runtime state JSON.
- --deactivate --confirm-staging-deactivate removes only the runtime state
  JSON for instant UI rollback without touching the database.

Never modifies Production, Frozen Retrieval v1.3, M8/M9, Drive, or Anki.
"""

import argparse
import datetime
import hashlib
import json
import os
import secrets
import stat
import tempfile
import urllib.request
from pathlib import Path

import pymupdf

import beta_source_catalog_staging_v1 as catalog
from build_multimodal_chunks_v2 import (
    DEFAULT_OVERLAP_CHARS,
    DEFAULT_TARGET_CHARS,
    build_chunks,
)
from extract_document_v2 import build_manifest, sha256_file
from ingest_manifest_v2 import (
    DEFAULT_EMBED_URL,
    EMBED_MODEL,
    EXPECTED_DIMENSIONS,
    check_database_contract,
    execute_transaction,
    inspect_transaction_sql,
    precompute_embeddings,
    read_existing_document,
    sql_quote,
    vector_literal,
)
from run_multimodal_canary_v2 import (
    PRODUCTION_DB_CONTAINER,
    STAGING_DB_CONTAINER,
    STAGING_DB_WRITER_ROLE,
)
from staging_db_target_guard_v1 import (
    enforce_staging_write_target,
    enforce_staging_writer_role,
    verify_staging_writer_role,
)
from validate_canonical_text_staging_milestone_v1 import parse_integrity_payload
from validate_staging_retrieval_v2 import run_staging_query

CLI_VERSION = "beta-catalog-ingester-staging-v1"
APPROVED_PDF_DIR = Path("/var/lib/jason-os/private-beta-staging/approved-pdfs")
MAX_PDF_BYTES = 60 * 1024 * 1024
MAX_DOCUMENT_PAGES = 1200
EXTRACTION_BATCH_PAGES = 25
MIN_TEXT_COVERAGE_RATIO = 0.15


class CatalogIngestRefused(RuntimeError):
    """Fail-closed ingestion refusal with stable machine-readable reason."""


def _require(condition, reason):
    if not condition:
        raise CatalogIngestRefused(reason)


class _AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts):
        super().__init__()
        self.allowed_hosts = list(allowed_hosts)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            catalog.validate_official_pdf_url(newurl, self.allowed_hosts)
        except catalog.CatalogRefused as exc:
            raise CatalogIngestRefused(
                "redirect_outside_allowlist: " + str(exc)
            ) from None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_official_pdf(entry, destination):
    """Download an official PDF strictly from its allowlisted catalog HTTPS URL."""
    url = catalog.validate_official_pdf_url(
        entry["official_url"], entry["allowed_hosts"]
    )
    opener = urllib.request.build_opener(
        _AllowlistedRedirectHandler(entry["allowed_hosts"])
    )
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "JasonOS-Staging-BetaCatalogIngest/1.0"},
        method="GET",
    )
    dest = Path(destination)
    hasher = hashlib.sha256()
    total = 0
    with opener.open(req, timeout=120) as response:
        final_url = response.geturl()
        catalog.validate_official_pdf_url(final_url, entry["allowed_hosts"])
        with dest.open("wb") as out:
            while True:
                block = response.read(256 * 1024)
                if not block:
                    break
                total += len(block)
                _require(total <= MAX_PDF_BYTES, "downloaded_pdf_exceeds_size_limit")
                hasher.update(block)
                out.write(block)
    _require(total > 0, "downloaded_pdf_empty")
    return {"sha256": hasher.hexdigest(), "size_bytes": total, "final_url": final_url}


def inspect_pdf_basics(pdf_path):
    """Verify PDF header, size, encryption status, and page count."""
    path = Path(pdf_path)
    _require(path.is_file() and not path.is_symlink(), "pdf_path_invalid")
    size = path.stat().st_size
    _require(0 < size <= MAX_PDF_BYTES, "pdf_size_refused")
    with path.open("rb") as handle:
        head = handle.read(5)
    _require(head == b"%PDF-", "not_a_pdf_file")
    try:
        with pymupdf.open(path) as doc:
            _require(not doc.is_encrypted, "encrypted_pdf_refused")
            page_count = int(doc.page_count)
    except CatalogIngestRefused:
        raise
    except (RuntimeError, ValueError) as exc:
        raise CatalogIngestRefused("pdf_parse_failed") from exc
    _require(0 < page_count <= MAX_DOCUMENT_PAGES, "pdf_page_count_refused")
    return {
        "sha256": sha256_file(path),
        "size_bytes": size,
        "page_count": page_count,
    }


MAX_CHUNK_CHARS = 14000


def _split_oversized_text(text, max_chars=MAX_CHUNK_CHARS):
    cleaned = text.replace("\x00", "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]
    parts = []
    start = 0
    while start < len(cleaned):
        end = min(start + max_chars, len(cleaned))
        segment = cleaned[start:end].strip()
        if segment:
            parts.append(segment)
        start = end
    return parts


def extract_and_chunk_pdf(
    pdf_path,
    entry,
    *,
    batch_pages=EXTRACTION_BATCH_PAGES,
    target_chars=DEFAULT_TARGET_CHARS,
    overlap_chars=DEFAULT_OVERLAP_CHARS,
):
    """Run batched Document v2 extraction + primary chunking with quality metrics."""
    info = inspect_pdf_basics(pdf_path)
    page_count = info["page_count"]
    all_chunks = []
    native_text_pages = 0
    zero_text_pages = 0
    counts_by_origin = {}

    if page_count <= batch_pages:
        page_batches = [None]
    else:
        page_batches = [
            list(range(start, min(start + batch_pages, page_count + 1)))
            for start in range(1, page_count + 1, batch_pages)
        ]

    for batch in page_batches:
        manifest = build_manifest(Path(pdf_path), selected_pages=batch)
        for unit in manifest.get("units") or []:
            chars = int(unit.get("text_chars") or 0)
            if chars > 0:
                native_text_pages += 1
            else:
                zero_text_pages += 1
        batch_chunks = build_chunks(
            manifest,
            target_chars=target_chars,
            overlap_chars=overlap_chars,
        )
        for chunk in batch_chunks:
            meta = dict(chunk.get("metadata") or {})
            origin = meta.get("evidence_origin")
            tier = meta.get("evidence_tier")
            if origin not in ("native_text", "structured_table") or tier != "primary":
                continue
            page_start = chunk.get("page_start")
            _require(
                type(page_start) is int and 1 <= page_start <= page_count,
                "chunk_missing_valid_page",
            )
            segments = _split_oversized_text(chunk.get("content") or "")
            for segment in segments:
                counts_by_origin[origin] = counts_by_origin.get(origin, 0) + 1
                chunk_meta = dict(meta)
                chunk_meta.update({
                    "synthetic": False,
                    "ingestion_version": catalog.INGESTION_VERSION,
                    "ingester_version": CLI_VERSION,
                    "retrieval_role": "text-primary",
                    "multimodal": False,
                    "catalog_source_id": entry["source_id"],
                    "authority_code": entry["authority_code"],
                })
                all_chunks.append({
                    "chunk_index": len(all_chunks),
                    "content": segment,
                    "page_start": page_start,
                    "page_end": int(chunk.get("page_end") or page_start),
                    "metadata": chunk_meta,
                })

    text_coverage_ratio = round(native_text_pages / page_count, 4)
    _require(bool(all_chunks), "no_primary_chunks_extracted")
    _require(
        text_coverage_ratio >= MIN_TEXT_COVERAGE_RATIO,
        "pdf_text_coverage_too_low_ocr_required",
    )
    quality = {
        "page_count": page_count,
        "native_text_pages": native_text_pages,
        "zero_text_pages": zero_text_pages,
        "text_coverage_ratio": text_coverage_ratio,
        "chunk_count": len(all_chunks),
        "counts_by_origin": counts_by_origin,
    }
    payload = {
        "schema_version": "retrieval-chunks-v2",
        "source_manifest": {
            "document_sha256": info["sha256"],
            "document_name": entry["pdf_filename"],
        },
        "summary": {
            "chunk_count": len(all_chunks),
            "counts_by_origin": counts_by_origin,
        },
        "chunks": all_chunks,
    }
    return info, quality, payload


def build_catalog_transaction_sql(
    *,
    entry,
    defaults,
    info,
    quality,
    payload,
    vectors,
):
    chunks = payload["chunks"]
    _require(len(vectors) == len(chunks), "embedding_count_mismatch")
    doc_metadata = json.dumps(
        {
            "synthetic": False,
            "ingestion_version": catalog.INGESTION_VERSION,
            "ingester_version": CLI_VERSION,
            "multimodal": False,
            "catalog_source_id": entry["source_id"],
            "authority_code": entry["authority_code"],
            "edition_label": entry["edition_label"],
            "canonical_source": entry["canonical_source"],
            "pdf_filename": entry["pdf_filename"],
            "page_count": info["page_count"],
            "retrieval_chunk_count": len(chunks),
            "evidence_counts": quality["counts_by_origin"],
            "text_coverage_ratio": quality["text_coverage_ratio"],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )

    lines = [
        r"\set ON_ERROR_STOP on",
        "BEGIN;",
        (
            "INSERT INTO documents ("
            "title, domain, topic, "
            "document_type, authority, "
            "jurisdiction, source_type, "
            "source_url, checksum_sha256, "
            "language, metadata"
            ") VALUES ("
            f"'{sql_quote(entry['title'])}', "
            f"'{sql_quote(entry['domain'])}', "
            f"'{sql_quote(entry['topic'])}', "
            f"'{sql_quote(entry['document_type'])}', "
            f"'{sql_quote(entry['authority_code'])}', "
            f"'{sql_quote(defaults.get('jurisdiction') or 'HK')}', "
            f"'{sql_quote(catalog.SOURCE_TYPE)}', "
            f"'{sql_quote(entry['official_url'])}', "
            f"'{sql_quote(info['sha256'])}', "
            f"'{sql_quote(entry['language'])}', "
            f"'{sql_quote(doc_metadata)}'::jsonb"
            ") RETURNING id AS doc_id "
            r"\gset"
        ),
    ]

    for index, (chunk, vector) in enumerate(zip(chunks, vectors)):
        meta_json = json.dumps(
            chunk["metadata"], ensure_ascii=False, separators=(",", ":")
        )
        lines.append(
            (
                "INSERT INTO chunks ("
                "document_id, chunk_index, content, "
                "page_start, page_end, metadata"
                ") VALUES ("
                ":'doc_id', "
                f"{index}, "
                f"'{sql_quote(chunk['content'])}', "
                f"{int(chunk['page_start'])}, "
                f"{int(chunk['page_end'])}, "
                f"'{sql_quote(meta_json)}'::jsonb"
                ") RETURNING id AS chunk_id "
                r"\gset"
            )
        )
        lines.append(
            (
                "INSERT INTO embeddings ("
                "chunk_id, provider, model, dimensions, embedding"
                ") VALUES ("
                ":'chunk_id', "
                "'local', "
                f"'{EMBED_MODEL}', "
                f"{EXPECTED_DIMENSIONS}, "
                f"'{vector_literal(vector)}'::vector"
                ");"
            )
        )

    lines.extend([r"\echo DOCUMENT_ID :doc_id", "COMMIT;"])
    return "\n".join(lines) + "\n"


def _atomic_write_private_bytes(destination, data):
    dest = Path(destination)
    parent = dest.parent
    _require(not parent.is_symlink(), "target_parent_symlink_refused")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(parent, 0o700)
    if dest.exists() or dest.is_symlink():
        _require(not dest.is_symlink() and dest.is_file(), "target_file_unsafe")
    tmp = parent / ("." + dest.name + "." + secrets.token_hex(12) + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def install_verified_artifacts(
    *,
    entry,
    pdf_path,
    info,
    quality,
    integrity,
    pdf_dir=APPROVED_PDF_DIR,
    state_dir=None,
):
    pdf_dir = Path(pdf_dir)
    state_dir = Path(catalog.STATE_DIR if state_dir is None else state_dir)
    pdf_bytes = Path(pdf_path).read_bytes()
    _require(
        hashlib.sha256(pdf_bytes).hexdigest() == info["sha256"],
        "pdf_bytes_sha_changed_during_install",
    )
    pdf_dest = pdf_dir / catalog.validate_pdf_filename(entry["pdf_filename"])
    _atomic_write_private_bytes(pdf_dest, pdf_bytes)

    state_payload = {
        "schema_version": catalog.STATE_SCHEMA_VERSION,
        "environment": "staging",
        "production_write": False,
        "source_id": entry["source_id"],
        "authority_code": entry["authority_code"],
        "official_url": entry["official_url"],
        "canonical_source": entry["canonical_source"],
        "pdf_filename": entry["pdf_filename"],
        "sha256": info["sha256"],
        "size_bytes": info["size_bytes"],
        "page_count": info["page_count"],
        "document_id": int(integrity["document_id"]),
        "chunk_count": int(integrity["chunk_count"]),
        "counts_by_origin": quality["counts_by_origin"],
        "text_coverage_ratio": quality["text_coverage_ratio"],
        "db_container": STAGING_DB_CONTAINER,
        "db_writer_role": STAGING_DB_WRITER_ROLE,
        "ingested_at_utc": datetime.datetime.now(
            datetime.timezone.utc
        ).isoformat(),
    }
    state_bytes = (
        json.dumps(state_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    state_dest = state_dir / f"{entry['source_id']}.json"
    _atomic_write_private_bytes(state_dest, state_bytes)
    return {"pdf_path": str(pdf_dest), "state_path": str(state_dest)}


def deactivate_source(source_id, *, state_dir=None):
    """Instant reversible rollback: deactivate source in UI without DB mutation."""
    _require(
        isinstance(source_id, str)
        and catalog.SOURCE_ID_RE.fullmatch(source_id) is not None,
        "invalid_catalog_source_id",
    )
    root = Path(catalog.STATE_DIR if state_dir is None else state_dir)
    _require(not root.is_symlink(), "state_dir_unsafe")
    target = root / f"{source_id}.json"
    if not target.exists() and not target.is_symlink():
        return {"source_id": source_id, "removed": False, "reason": "not_active"}
    _require(not target.is_symlink() and target.is_file(), "state_file_unsafe")
    target.unlink()
    return {"source_id": source_id, "removed": True, "database_mutated": False}


def build_plan(source_id, entry, *, db_container=STAGING_DB_CONTAINER):
    _require(
        db_container == STAGING_DB_CONTAINER
        and db_container != PRODUCTION_DB_CONTAINER,
        "staging_db_container_only",
    )
    return {
        "cli_version": CLI_VERSION,
        "mode": "plan_only",
        "environment": "staging",
        "production_write": False,
        "database_write_performed": False,
        "network_fetch_performed": False,
        "db_container": STAGING_DB_CONTAINER,
        "db_writer_role": STAGING_DB_WRITER_ROLE,
        "source_id": source_id,
        "authority_code": entry["authority_code"],
        "title": entry["title"],
        "edition_label": entry["edition_label"],
        "official_url": entry["official_url"],
        "allowed_hosts": entry["allowed_hosts"],
        "pdf_filename": entry["pdf_filename"],
        "canonical_source": entry["canonical_source"],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Guarded Staging-only ingestion & rollback CLI for Beta catalog sources"
    )
    parser.add_argument("source_id", help="Source ID from beta_source_catalog_staging_v1.yaml")
    parser.add_argument(
        "--catalog",
        default=str(catalog.CATALOG_PATH),
        help="Path to beta_source_catalog_staging_v1.yaml",
    )
    parser.add_argument(
        "--fetch-official",
        action="store_true",
        help="Download PDF from exact catalog HTTPS URL and run quality/chunk extraction",
    )
    parser.add_argument(
        "--local-pdf",
        type=Path,
        default=None,
        help="Use an already-downloaded local PDF instead of fetching",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Commit chunks + embeddings to isolated Staging DB and activate in Private Beta",
    )
    parser.add_argument(
        "--confirm-staging-write",
        action="store_true",
        help="Explicit confirmation required together with --write",
    )
    parser.add_argument(
        "--deactivate",
        action="store_true",
        help="Deactivate source from Private Beta UI (removes state JSON only; DB untouched)",
    )
    parser.add_argument(
        "--confirm-staging-deactivate",
        action="store_true",
        help="Explicit confirmation required together with --deactivate",
    )
    parser.add_argument(
        "--embed-url",
        default=DEFAULT_EMBED_URL,
        help="Local Staging embedding endpoint",
    )
    args = parser.parse_args(argv)

    if args.deactivate:
        _require(
            args.confirm_staging_deactivate,
            "deactivate_requires_explicit_confirmation",
        )
        _require(
            not args.write and not args.fetch_official and args.local_pdf is None,
            "deactivate_cannot_combine_with_ingest",
        )
        outcome = deactivate_source(args.source_id)
        print(json.dumps(outcome, ensure_ascii=False, indent=2))
        print("STATUS: CATALOG_SOURCE_DEACTIVATED")
        return

    _require(
        not args.confirm_staging_write or args.write,
        "confirm_staging_write_requires_write",
    )
    _require(
        not args.write or args.confirm_staging_write,
        "write_requires_confirm_staging_write",
    )
    _require(
        not (args.fetch_official and args.local_pdf is not None),
        "choose_either_fetch_official_or_local_pdf",
    )
    if args.write:
        _require(
            args.fetch_official or args.local_pdf is not None,
            "write_requires_pdf_input",
        )

    repo_root = Path(__file__).resolve().parent
    loaded = catalog.load_catalog(catalog_path=Path(args.catalog).expanduser().resolve())
    entry = loaded["sources"].get(args.source_id)
    _require(
        isinstance(entry, dict) and entry.get("enabled") is True,
        "catalog_source_not_found_or_disabled",
    )

    if not args.fetch_official and args.local_pdf is None:
        plan = build_plan(args.source_id, entry)
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        print("STATUS: PLAN_ONLY_NO_WRITE")
        return

    with tempfile.TemporaryDirectory(prefix="jason-os-beta-catalog-") as tmp_root:
        if args.fetch_official:
            pdf_path = Path(tmp_root) / entry["pdf_filename"]
            download_meta = download_official_pdf(entry, pdf_path)
        else:
            pdf_path = args.local_pdf.expanduser().resolve()
            download_meta = None

        info, quality, payload = extract_and_chunk_pdf(pdf_path, entry)
        report = {
            "cli_version": CLI_VERSION,
            "mode": "write" if args.write else "dry_run_extract",
            "environment": "staging",
            "production_write": False,
            "source_id": entry["source_id"],
            "authority_code": entry["authority_code"],
            "title": entry["title"],
            "official_url": entry["official_url"],
            "sha256": info["sha256"],
            "size_bytes": info["size_bytes"],
            "quality": quality,
            "download_verified": download_meta is not None,
            "database_write_performed": False,
        }

        if not args.write:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            print("STATUS: READY_FOR_STAGING_CATALOG_WRITE")
            return

        # Authoritative pinned catalog required for writes.
        pinned_catalog = repo_root / "beta_source_catalog_staging_v1.yaml"
        _require(
            Path(args.catalog).expanduser().resolve() == pinned_catalog,
            "catalog_override_refused_for_write",
        )

        # Enforce Staging runtime target + least-privilege writer role.
        enforce_staging_write_target(STAGING_DB_CONTAINER, repo_root)
        enforce_staging_writer_role(STAGING_DB_WRITER_ROLE)
        verify_staging_writer_role(STAGING_DB_CONTAINER, STAGING_DB_WRITER_ROLE)

        db_contract = check_database_contract(info["sha256"], STAGING_DB_CONTAINER)
        _require(db_contract["contract_ok"], "staging_db_contract_failed")
        _require(
            not db_contract.get("duplicate_checksum")
            and not read_existing_document(info["sha256"], STAGING_DB_CONTAINER),
            "checksum_already_ingested_in_staging_db",
        )

        vectors = precompute_embeddings(payload, args.embed_url)
        sql = build_catalog_transaction_sql(
            entry=entry,
            defaults=loaded["defaults"],
            info=info,
            quality=quality,
            payload=payload,
            vectors=vectors,
        )
        inspection = inspect_transaction_sql(sql, len(payload["chunks"]))
        _require(
            inspection["transaction_contract_ok"],
            "generated_transaction_contract_failed",
        )

        execute_transaction(sql, STAGING_DB_CONTAINER, STAGING_DB_WRITER_ROLE)
        integrity = catalog.validate_catalog_integrity(
            parse_integrity_payload(
                run_staging_query(catalog.build_catalog_integrity_sql(info["sha256"]))
            ),
            entry["source_id"],
            entry["canonical_source"],
        )
        installed = install_verified_artifacts(
            entry=entry,
            pdf_path=pdf_path,
            info=info,
            quality=quality,
            integrity=integrity,
        )
        report["database_write_performed"] = True
        report["integrity"] = integrity
        report["installed"] = installed
        print(json.dumps(report, ensure_ascii=False, indent=2))
        print("STATUS: INGESTED_CATALOG_SOURCE_TO_STAGING")


if __name__ == "__main__":
    try:
        main()
    except (CatalogIngestRefused, catalog.CatalogRefused, RuntimeError, ValueError) as exc:
        raise SystemExit("CATALOG_INGEST_REFUSED: " + str(exc)) from None
