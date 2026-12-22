#!/usr/bin/env python3
"""Multi-agency Staging Private Beta source catalog and verified state loader.

Two-key trust boundary:
  Key 1 (Code SoT): beta_source_catalog_staging_v1.yaml validated against
      taxonomy.yaml (supports BD, FSD, DSD, LandsD, LabD, etc.).
  Key 2 (Staging Runtime State): owner-private JSON under
      /var/lib/jason-os/private-beta-staging/sources/<source_id>.json, written
      only after guarded Staging ingestion and DB integrity verification.

No network access, no database writes, no Production paths, no external models.
"""

import json
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from run_multimodal_canary_v2 import (
    PRODUCTION_DB_CONTAINER,
    STAGING_DB_CONTAINER,
    STAGING_DB_WRITER_ROLE,
)

SCHEMA_VERSION = "beta-source-catalog-staging-v1"
STATE_SCHEMA_VERSION = "beta-source-state-staging-v1"
INGESTION_VERSION = "beta-catalog-staging-v1"
SOURCE_TYPE = "beta-catalog-official-pdf"

REPO_ROOT = Path(__file__).resolve().parent
CATALOG_PATH = REPO_ROOT / "beta_source_catalog_staging_v1.yaml"
TAXONOMY_PATH = REPO_ROOT / "taxonomy.yaml"
STATE_DIR = Path("/var/lib/jason-os/private-beta-staging/sources")
MAX_STATE_BYTES = 64 * 1024

SOURCE_ID_RE = re.compile(r"^[A-Z][A-Z0-9_]{3,63}$")
TOPIC_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
PDF_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.pdf$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
OCR_LANG_RE = re.compile(r"^[a-z_]{2,16}(?:\+[a-z_]{2,16})*$")

AUTHORITY_ZH_LABELS = {
    "BD": "屋宇署",
    "FSD": "消防處",
    "DSD": "渠務署",
    "LandsD": "地政總署",
    "LabD": "勞工處",
    "EMSD": "機電工程署",
    "EPD": "環境保護署",
    "WSD": "水務署",
    "HyD": "路政署",
    "PlanD": "規劃署",
    "ArchSD": "建築署",
    "DevB": "發展局",
    "CEDD": "土木工程拓展署",
    "GEO": "土力工程處",
    "HA": "香港房屋委員會",
    "HD": "房屋署",
    "URA": "市區重建局",
    "TD": "運輸署",
    "FEHD": "食物環境衞生署",
}


class CatalogRefused(ValueError):
    """Fail-closed catalog or verified-state error (stable reason codes only)."""


def _require(condition, reason):
    if not condition:
        raise CatalogRefused(reason)


def load_taxonomy(path=None):
    path = Path(TAXONOMY_PATH if path is None else path)
    _require(path.is_file() and not path.is_symlink(), "taxonomy_unavailable")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    _require(isinstance(data, dict), "taxonomy_invalid")
    authorities = data.get("authorities")
    domains = data.get("domains")
    doc_types = data.get("document_types")
    topic_rules = data.get("topic_rules") or {}
    _require(
        isinstance(authorities, dict)
        and isinstance(domains, list)
        and isinstance(doc_types, list),
        "taxonomy_incomplete",
    )
    return {
        "authorities": dict(authorities),
        "domains": frozenset(str(x) for x in domains),
        "document_types": frozenset(str(x) for x in doc_types),
        "prohibited_topics": frozenset(
            str(x) for x in (topic_rules.get("prohibited") or [])
        ),
    }


def authority_display_name(authority_code, taxonomy=None):
    zh = AUTHORITY_ZH_LABELS.get(authority_code)
    en = None
    if isinstance(taxonomy, dict):
        en = (taxonomy.get("authorities") or {}).get(authority_code)
    if zh and en:
        return f"{authority_code} · {zh} ({en})"
    if zh:
        return f"{authority_code} · {zh}"
    if en:
        return f"{authority_code} · {en}"
    return str(authority_code)


def validate_official_pdf_url(url, allowed_hosts):
    _require(isinstance(url, str) and bool(url.strip()), "invalid_official_url")
    _require(
        isinstance(allowed_hosts, list)
        and bool(allowed_hosts)
        and all(isinstance(h, str) and HOST_RE.fullmatch(h) for h in allowed_hosts),
        "invalid_allowed_hosts",
    )
    parsed = urlsplit(url)
    _require(
        parsed.scheme == "https"
        and parsed.netloc in allowed_hosts
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment
        and parsed.path.startswith("/")
        and ".." not in parsed.path.split("/")
        and parsed.path.lower().endswith(".pdf"),
        "invalid_official_url",
    )
    return url


def validate_pdf_filename(name):
    _require(
        isinstance(name, str)
        and PDF_FILENAME_RE.fullmatch(name) is not None
        and ".." not in name
        and "/" not in name
        and "\\" not in name,
        "invalid_pdf_filename",
    )
    return name


def validate_catalog_entry(source_id, entry, taxonomy):
    _require(
        isinstance(source_id, str)
        and SOURCE_ID_RE.fullmatch(source_id) is not None
        and source_id != "AUTO_APPROVED"
        and not source_id.startswith("AUTHORITY"),
        "invalid_catalog_source_id",
    )
    _require(isinstance(entry, dict), "invalid_catalog_entry")
    _require(isinstance(entry.get("enabled"), bool), "invalid_catalog_enabled_flag")

    authority_code = entry.get("authority_code")
    _require(
        isinstance(authority_code, str)
        and authority_code in taxonomy["authorities"],
        "unknown_authority_code",
    )
    domain = entry.get("domain")
    _require(isinstance(domain, str) and domain in taxonomy["domains"], "unknown_domain")
    doc_type = entry.get("document_type")
    _require(
        isinstance(doc_type, str) and doc_type in taxonomy["document_types"],
        "unknown_document_type",
    )
    topic = entry.get("topic")
    _require(
        isinstance(topic, str)
        and TOPIC_RE.fullmatch(topic) is not None
        and topic not in taxonomy["prohibited_topics"],
        "invalid_topic",
    )

    title = entry.get("title")
    edition_label = entry.get("edition_label")
    warning = entry.get("applicability_warning")
    language = entry.get("language", "en")
    _require(isinstance(title, str) and 3 <= len(title.strip()) <= 300, "invalid_title")
    _require(
        isinstance(edition_label, str) and 2 <= len(edition_label.strip()) <= 120,
        "invalid_edition_label",
    )
    _require(
        isinstance(warning, str) and 5 <= len(warning.strip()) <= 400,
        "invalid_applicability_warning",
    )
    _require(
        isinstance(language, str) and language in ("en", "zh", "zh-Hant", "bilingual"),
        "invalid_language",
    )

    allowed_hosts = entry.get("allowed_hosts")
    url = validate_official_pdf_url(entry.get("official_url"), allowed_hosts)
    pdf_filename = validate_pdf_filename(entry.get("pdf_filename"))

    ocr_allowed = entry.get("ocr_allowed", False)
    _require(isinstance(ocr_allowed, bool), "invalid_ocr_allowed_flag")
    ocr_languages = entry.get("ocr_languages", "eng")
    _require(
        isinstance(ocr_languages, str)
        and OCR_LANG_RE.fullmatch(ocr_languages) is not None,
        "invalid_ocr_languages",
    )

    return {
        "source_id": source_id,
        "enabled": entry["enabled"],
        "authority_code": authority_code,
        "authority_name": taxonomy["authorities"][authority_code],
        "domain": domain,
        "topic": topic,
        "document_type": doc_type,
        "title": title.strip(),
        "edition_label": edition_label.strip(),
        "official_url": url,
        "allowed_hosts": list(allowed_hosts),
        "pdf_filename": pdf_filename,
        "language": language,
        "ocr_allowed": ocr_allowed,
        "ocr_languages": ocr_languages,
        "applicability_warning": warning.strip(),
        "canonical_source": f"StagingCatalog/{authority_code}/{pdf_filename}",
    }


def load_catalog(catalog_path=None, taxonomy_path=None):
    taxonomy = load_taxonomy(taxonomy_path)
    path = Path(CATALOG_PATH if catalog_path is None else catalog_path)
    _require(path.is_file() and not path.is_symlink(), "catalog_unavailable")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    _require(isinstance(data, dict), "catalog_invalid")
    _require(data.get("schema_version") == SCHEMA_VERSION, "catalog_schema_invalid")
    _require(data.get("environment") == "staging", "catalog_environment_refused")
    _require(data.get("production_write") is False, "catalog_production_write_refused")

    defaults = data.get("defaults") or {}
    _require(isinstance(defaults, dict), "catalog_defaults_invalid")
    db_container = defaults.get("db_container")
    db_writer_role = defaults.get("db_writer_role")
    _require(
        db_container == STAGING_DB_CONTAINER
        and db_container != PRODUCTION_DB_CONTAINER,
        "catalog_db_container_refused",
    )
    _require(db_writer_role == STAGING_DB_WRITER_ROLE, "catalog_db_role_refused")

    raw_sources = data.get("sources")
    _require(isinstance(raw_sources, dict) and bool(raw_sources), "catalog_sources_empty")

    sources = {}
    seen_urls = set()
    seen_pdfs = set()
    for source_id, entry in raw_sources.items():
        validated = validate_catalog_entry(source_id, entry, taxonomy)
        _require(validated["official_url"] not in seen_urls, "duplicate_catalog_url")
        _require(validated["pdf_filename"] not in seen_pdfs, "duplicate_catalog_pdf_filename")
        seen_urls.add(validated["official_url"])
        seen_pdfs.add(validated["pdf_filename"])
        sources[source_id] = validated

    return {
        "schema_version": SCHEMA_VERSION,
        "environment": "staging",
        "production_write": False,
        "defaults": {
            "jurisdiction": str(defaults.get("jurisdiction") or "HK"),
            "language": str(defaults.get("language") or "en"),
            "db_container": db_container,
            "db_writer_role": db_writer_role,
        },
        "taxonomy": taxonomy,
        "sources": sources,
    }


def _read_bounded_json_file(path):
    path = Path(path)
    _require(not path.is_symlink(), "state_file_symlink_refused")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError:
        raise CatalogRefused("state_file_unavailable") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        _require(
            stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_STATE_BYTES,
            "state_file_invalid_size_or_type",
        )
        raw = handle.read(MAX_STATE_BYTES + 1)
    _require(0 < len(raw) <= MAX_STATE_BYTES, "state_file_invalid_size_or_type")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise CatalogRefused("state_file_json_invalid") from None
    _require(isinstance(payload, dict), "state_file_not_object")
    return payload


def load_verified_source_state(source_id, state_dir=None):
    _require(
        isinstance(source_id, str) and SOURCE_ID_RE.fullmatch(source_id) is not None,
        "invalid_catalog_source_id",
    )
    root = Path(STATE_DIR if state_dir is None else state_dir)
    if not root.exists():
        return None
    _require(not root.is_symlink() and root.is_dir(), "state_dir_unsafe")
    payload = _read_bounded_json_file(root / f"{source_id}.json")
    if payload is None:
        return None
    _require(
        payload.get("schema_version") == STATE_SCHEMA_VERSION,
        "state_schema_invalid",
    )
    _require(payload.get("environment") == "staging", "state_environment_refused")
    _require(payload.get("production_write") is False, "state_production_write_refused")
    _require(payload.get("source_id") == source_id, "state_source_id_mismatch")
    _require(
        payload.get("db_container") == STAGING_DB_CONTAINER,
        "state_db_container_refused",
    )
    sha256 = payload.get("sha256")
    _require(
        isinstance(sha256, str) and SHA256_RE.fullmatch(sha256) is not None,
        "state_sha256_invalid",
    )
    _require(
        type(payload.get("document_id")) is int and payload["document_id"] > 0,
        "state_document_id_invalid",
    )
    _require(
        type(payload.get("chunk_count")) is int and payload["chunk_count"] > 0,
        "state_chunk_count_invalid",
    )
    _require(
        type(payload.get("page_count")) is int and payload["page_count"] > 0,
        "state_page_count_invalid",
    )
    return payload


def resolve_verified_catalog_source(
    source_id,
    *,
    catalog_path=None,
    taxonomy_path=None,
    state_dir=None,
):
    """Return a trusted approved_source record only when BOTH keys verify."""
    catalog = load_catalog(catalog_path=catalog_path, taxonomy_path=taxonomy_path)
    entry = catalog["sources"].get(source_id)
    _require(
        isinstance(entry, dict) and entry.get("enabled") is True,
        "catalog_source_not_enabled",
    )
    state = load_verified_source_state(source_id, state_dir=state_dir)
    _require(state is not None, "catalog_source_not_ingested_in_staging")
    _require(
        state.get("official_url") == entry["official_url"],
        "state_official_url_mismatch",
    )
    _require(
        state.get("pdf_filename") == entry["pdf_filename"],
        "state_pdf_filename_mismatch",
    )
    _require(
        state.get("authority_code") == entry["authority_code"],
        "state_authority_mismatch",
    )
    _require(
        state.get("canonical_source") == entry["canonical_source"],
        "state_canonical_source_mismatch",
    )
    ocr_used = state.get("ocr_used", False)
    _require(isinstance(ocr_used, bool), "state_ocr_used_invalid")
    if ocr_used:
        _require(entry.get("ocr_allowed") is True, "state_ocr_not_allowed_by_catalog")
    return {
        "source_id": source_id,
        "title": entry["title"],
        "edition_label": entry["edition_label"],
        "authority_code": entry["authority_code"],
        "authority_label": authority_display_name(
            entry["authority_code"], catalog["taxonomy"]
        ),
        "domain": entry["domain"],
        "topic": entry["topic"],
        "document_type": entry["document_type"],
        "official_url": entry["official_url"],
        "allowed_hosts": list(entry["allowed_hosts"]),
        "pdf_filename": entry["pdf_filename"],
        "canonical_source": entry["canonical_source"],
        "applicability_warning": entry["applicability_warning"],
        "checksum": state["sha256"],
        "page_count": state["page_count"],
        "ocr_used": ocr_used,
        "approved_baseline": True,
        "catalog_managed": True,
        "revision_date": "NOT_VERIFIED",
        "currentness_verified": False,
    }


def list_active_catalog_sources(
    *,
    catalog_path=None,
    taxonomy_path=None,
    state_dir=None,
):
    """Return all catalog sources that have valid verified Staging runtime state."""
    root = Path(STATE_DIR if state_dir is None else state_dir)
    if not root.exists():
        return []
    _require(not root.is_symlink() and root.is_dir(), "state_dir_unsafe")
    catalog = load_catalog(catalog_path=catalog_path, taxonomy_path=taxonomy_path)
    active = []
    for source_id, entry in catalog["sources"].items():
        if not entry.get("enabled"):
            continue
        state_path = root / f"{source_id}.json"
        if not state_path.exists() and not state_path.is_symlink():
            continue
        active.append(
            resolve_verified_catalog_source(
                source_id,
                catalog_path=catalog_path,
                taxonomy_path=taxonomy_path,
                state_dir=root,
            )
        )
    return active


def build_catalog_integrity_sql(checksum, *, allow_ocr=False):
    _require(
        isinstance(checksum, str) and SHA256_RE.fullmatch(checksum) is not None,
        "invalid_checksum",
    )
    allowed_origins_sql = (
        "('native_text', 'structured_table', 'ocr_text', 'fused_text')"
        if allow_ocr
        else "('native_text', 'structured_table')"
    )
    return f"""
SELECT json_build_object(
    'document_count', (
        SELECT COUNT(*)
        FROM documents
        WHERE checksum_sha256 = '{checksum}'
    ),
    'document_id', (
        SELECT MIN(id)
        FROM documents
        WHERE checksum_sha256 = '{checksum}'
    ),
    'source_type', (
        SELECT MIN(source_type)
        FROM documents
        WHERE checksum_sha256 = '{checksum}'
    ),
    'ingestion_version', (
        SELECT MIN(metadata->>'ingestion_version')
        FROM documents
        WHERE checksum_sha256 = '{checksum}'
    ),
    'canonical_source', (
        SELECT MIN(metadata->>'canonical_source')
        FROM documents
        WHERE checksum_sha256 = '{checksum}'
    ),
    'source_id', (
        SELECT MIN(metadata->>'catalog_source_id')
        FROM documents
        WHERE checksum_sha256 = '{checksum}'
    ),
    'chunk_count', (
        SELECT COUNT(*)
        FROM chunks c
        JOIN documents d
          ON d.id = c.document_id
        WHERE d.checksum_sha256 = '{checksum}'
    ),
    'embedding_count', (
        SELECT COUNT(*)
        FROM embeddings e
        JOIN chunks c
          ON c.id = e.chunk_id
        JOIN documents d
          ON d.id = c.document_id
        WHERE d.checksum_sha256 = '{checksum}'
          AND e.provider = 'local'
          AND e.model = 'multilingual-e5-small'
    ),
    'bad_embedding_dimensions', (
        SELECT COUNT(*)
        FROM embeddings e
        JOIN chunks c
          ON c.id = e.chunk_id
        JOIN documents d
          ON d.id = c.document_id
        WHERE d.checksum_sha256 = '{checksum}'
          AND e.provider = 'local'
          AND e.model = 'multilingual-e5-small'
          AND COALESCE(e.dimensions, -1) <> 384
    ),
    'primary_origin_chunks', (
        SELECT COUNT(*)
        FROM chunks c
        JOIN documents d
          ON d.id = c.document_id
        WHERE d.checksum_sha256 = '{checksum}'
          AND c.metadata->>'evidence_origin' IN {allowed_origins_sql}
    ),
    'text_primary_chunks', (
        SELECT COUNT(*)
        FROM chunks c
        JOIN documents d
          ON d.id = c.document_id
        WHERE d.checksum_sha256 = '{checksum}'
          AND c.metadata->>'retrieval_role' = 'text-primary'
    ),
    'non_primary_tier_chunks', (
        SELECT COUNT(*)
        FROM chunks c
        JOIN documents d
          ON d.id = c.document_id
        WHERE d.checksum_sha256 = '{checksum}'
          AND COALESCE(c.metadata->>'evidence_tier', '') <> 'primary'
    )
)::text;
""".strip()


def validate_catalog_integrity(payload, expected_source_id, expected_canonical_source):
    errors = []
    document_count = int(payload.get("document_count") or 0)
    chunk_count = int(payload.get("chunk_count") or 0)
    embedding_count = int(payload.get("embedding_count") or 0)
    primary_origin_chunks = int(payload.get("primary_origin_chunks") or 0)
    text_primary_chunks = int(payload.get("text_primary_chunks") or 0)
    non_primary = int(payload.get("non_primary_tier_chunks") or 0)
    bad_dimensions = int(payload.get("bad_embedding_dimensions") or 0)

    if document_count != 1:
        errors.append(f"document_count must be 1, got {document_count}")
    if chunk_count <= 0:
        errors.append("chunk_count must be > 0")
    if embedding_count != chunk_count:
        errors.append(f"embedding_count {embedding_count} != chunk_count {chunk_count}")
    if primary_origin_chunks != chunk_count:
        errors.append(
            f"primary_origin_chunks {primary_origin_chunks} != chunk_count {chunk_count}"
        )
    if text_primary_chunks != chunk_count:
        errors.append(
            f"text_primary_chunks {text_primary_chunks} != chunk_count {chunk_count}"
        )
    if non_primary != 0:
        errors.append(f"non_primary_tier_chunks must be 0, got {non_primary}")
    if bad_dimensions != 0:
        errors.append(f"bad_embedding_dimensions must be 0, got {bad_dimensions}")
    if payload.get("source_type") != SOURCE_TYPE:
        errors.append(f"source_type must be {SOURCE_TYPE}")
    if payload.get("ingestion_version") != INGESTION_VERSION:
        errors.append(f"ingestion_version must be {INGESTION_VERSION}")
    if payload.get("canonical_source") != expected_canonical_source:
        errors.append("canonical_source mismatch")
    if payload.get("source_id") != expected_source_id:
        errors.append("catalog_source_id mismatch")

    if errors:
        raise CatalogRefused("; ".join(errors))

    return {
        "document_id": payload.get("document_id"),
        "document_count": document_count,
        "chunk_count": chunk_count,
        "embedding_count": embedding_count,
        "primary_origin_chunks": primary_origin_chunks,
        "text_primary_chunks": text_primary_chunks,
        "embedding_dimensions": 384,
        "integrity_ok": True,
    }
