#!/usr/bin/env python3
"""Offline security, multi-agency catalog, UI, ingestion & backup contracts.

All PDFs, packets, state files, and HTTP checks are synthetic and loopback-only.
No external network, no live Docker/DB calls, no Production/Drive/Anki mutation.
"""

import hashlib
import http.client
import json
import os
import stat
import subprocess
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import pymupdf

import beta_ask_staging_v1 as qa
import beta_private_ui_staging_v1 as ui
import beta_source_catalog_staging_v1 as catalog
import citation_integrity_staging_v1 as cite
import ingest_beta_catalog_source_staging_v1 as ingest
import kb02_extractive_review_staging_v1 as kb02
from ingest_manifest_v2 import inspect_transaction_sql

TOKEN = "multi-agency-catalog-test-token"
MOE_ID = "BD_COP_MOE_1996"
MOE_QUOTE = "Every building shall be provided with adequate means of escape in case of fire."
MOE_PAGE2 = "The minimum width of an exit route shall comply with Table 2."


def make_synthetic_pdf(path, pages_text):
    doc = pymupdf.open()
    for text in pages_text:
        page = doc.new_page()
        if text:
            page.insert_text((50, 70), text)
    raw = doc.tobytes()
    doc.close()
    Path(path).write_bytes(raw)
    return raw, hashlib.sha256(raw).hexdigest()


def write_valid_state(state_dir, entry, sha256, *, page_count=2, chunk_count=12, doc_id=77):
    state_dir = Path(state_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {
        "schema_version": catalog.STATE_SCHEMA_VERSION,
        "environment": "staging",
        "production_write": False,
        "source_id": entry["source_id"],
        "authority_code": entry["authority_code"],
        "official_url": entry["official_url"],
        "canonical_source": entry["canonical_source"],
        "pdf_filename": entry["pdf_filename"],
        "sha256": sha256,
        "page_count": page_count,
        "document_id": doc_id,
        "chunk_count": chunk_count,
        "db_container": "jason-os-knowledge-db-staging",
    }
    target = state_dir / f"{entry['source_id']}.json"
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    target.chmod(0o600)
    return target


def http_req(port, method, path, body=None, token=TOKEN):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {
        "Content-Type": "application/json",
        "X-Jason-OS-Beta-Token": token,
        "Origin": f"http://127.0.0.1:{port}",
    }
    raw = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    conn.request(method, path, body=raw, headers=headers)
    resp = conn.getresponse()
    status, resp_headers, data = resp.status, dict(resp.getheaders()), resp.read()
    conn.close()
    return status, resp_headers, data


def test_catalog_yaml_schema_and_batch1_bd_entries():
    loaded = catalog.load_catalog()
    assert loaded["environment"] == "staging"
    assert loaded["production_write"] is False
    assert loaded["defaults"]["db_container"] == "jason-os-knowledge-db-staging"
    assert loaded["defaults"]["db_writer_role"] == "ai_knowledge_writer_staging"

    expected_ids = {
        "BD_COP_FS_2011_2024",
        "BD_COP_MOE_1996",
        "BD_COP_MBIS_MWIS_2023",
        "BD_CL_MWIS_2025",
        "BD_CL_FS_REPAIR_2026",
    }
    assert set(loaded["sources"].keys()) == expected_ids
    for sid in expected_ids:
        entry = loaded["sources"][sid]
        assert entry["enabled"] is True
        assert entry["authority_code"] == "BD"
        assert entry["allowed_hosts"] == ["www.bd.gov.hk"]
        assert entry["official_url"].startswith("https://www.bd.gov.hk/")
        assert entry["official_url"].endswith(".pdf")

    moe = loaded["sources"]["BD_COP_MOE_1996"]
    assert "MOE1996_e.pdf" in moe["official_url"]
    assert "歷史" in moe["applicability_warning"]

    # Multi-agency readiness: FSD entry validates against taxonomy.yaml cleanly.
    fsd_entry = catalog.validate_catalog_entry(
        "FSD_COP_FSI_2022",
        {
            "enabled": True,
            "authority_code": "FSD",
            "domain": "fire-safety",
            "topic": "fsi-minimum-requirements",
            "document_type": "code-of-practice",
            "title": "Codes of Practice for Minimum Fire Service Installations and Equipment",
            "edition_label": "FSD CoP 2022",
            "official_url": "https://www.hkfsd.gov.hk/eng/source/safety/File2022.pdf",
            "allowed_hosts": ["www.hkfsd.gov.hk"],
            "pdf_filename": "FSD_COP_FSI_2022.pdf",
            "applicability_warning": "消防處守則快照，須核對最新修訂。",
        },
        loaded["taxonomy"],
    )
    assert fsd_entry["authority_code"] == "FSD"

    # Reject unsafe authority, HTTP URL, unallowlisted host, traversal filename.
    bad_cases = [
        {"authority_code": "UNKNOWN_DEPT"},
        {"official_url": "http://www.bd.gov.hk/doc/a.pdf"},
        {"official_url": "https://evil.example/a.pdf"},
        {"official_url": "https://www.bd.gov.hk/doc/a.pdf?x=1"},
        {"pdf_filename": "../escape.pdf"},
        {"topic": "misc"},
    ]
    base_entry = {
        "enabled": True,
        "authority_code": "BD",
        "domain": "fire-safety",
        "topic": "means-of-escape-1996",
        "document_type": "code-of-practice",
        "title": "Test Code",
        "edition_label": "Test Ed.",
        "official_url": "https://www.bd.gov.hk/doc/test.pdf",
        "allowed_hosts": ["www.bd.gov.hk"],
        "pdf_filename": "BD_TEST.pdf",
        "applicability_warning": "測試警示訊息。",
    }
    for patch_fields in bad_cases:
        try:
            catalog.validate_catalog_entry("BD_TEST_BAD", {**base_entry, **patch_fields}, loaded["taxonomy"])
        except catalog.CatalogRefused:
            pass
        else:
            raise AssertionError(f"Unsafe catalog entry accepted: {patch_fields}")


def test_two_key_activation_and_fail_closed_tampered_state():
    loaded = catalog.load_catalog()
    entry = loaded["sources"][MOE_ID]
    with tempfile.TemporaryDirectory() as folder:
        missing_dir = Path(folder) / "does-not-exist"
        with patch.object(catalog, "STATE_DIR", missing_dir):
            assert catalog.list_active_catalog_sources() == []
            assert qa.active_beta_source_ids() == ("BD_PNAP_APP145", "BD_PNAP_APP149")
            assert qa.is_allowed_source(MOE_ID) is False

        state_dir = Path(folder) / "sources"
        state_file = write_valid_state(state_dir, entry, "b" * 64)
        with patch.object(catalog, "STATE_DIR", state_dir):
            active = catalog.list_active_catalog_sources()
            assert [s["source_id"] for s in active] == [MOE_ID]
            resolved = qa.approved_source(MOE_ID)
            assert resolved["catalog_managed"] is True
            assert resolved["approved_baseline"] is True
            assert resolved["checksum"] == "b" * 64
            assert resolved["currentness_verified"] is False
            assert qa.is_allowed_source(MOE_ID) is True

            # Tampered URL in runtime state must fail closed.
            bad = json.loads(state_file.read_text(encoding="utf-8"))
            bad["official_url"] = "https://www.bd.gov.hk/other.pdf"
            state_file.write_text(json.dumps(bad), encoding="utf-8")
            try:
                qa.approved_source(MOE_ID)
            except qa.BetaRefused as exc:
                assert "state_official_url_mismatch" in str(exc)
            else:
                raise AssertionError("Tampered state URL accepted")

            # Symlinked state file must fail closed.
            other = Path(folder) / "outside.json"
            other.write_text("{}", encoding="utf-8")
            state_file.unlink()
            state_file.symlink_to(other)
            try:
                catalog.list_active_catalog_sources()
            except catalog.CatalogRefused as exc:
                assert str(exc) == "state_file_symlink_refused"
            else:
                raise AssertionError("Symlinked state file accepted")


def test_multipage_catalog_quote_verification_and_partial_coverage():
    loaded = catalog.load_catalog()
    entry = loaded["sources"][MOE_ID]
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        pdf_path = root / entry["pdf_filename"]
        _, sha = make_synthetic_pdf(pdf_path, [MOE_QUOTE, MOE_PAGE2])
        state_dir = root / "sources"
        write_valid_state(state_dir, entry, sha, page_count=2, chunk_count=40)

        with patch.object(catalog, "STATE_DIR", state_dir):
            trusted = qa.approved_source(MOE_ID)
            packet = {
                "environment": "staging",
                "database": "jason-os-knowledge-db-staging",
                "read_only": True,
                "production_write": False,
                "guard_ok": True,
                "question": "What does MOE 1996 say about means of escape?",
                "source": dict(trusted),
                "answer_status": "EVIDENCE_ONLY_REVIEW_REQUIRED",
                "retrieval_coverage": {
                    "indexed_chunks": 40,
                    "retrieved_unique_chunks": 8,
                    "complete_index_coverage": False,
                },
                "evidence": [
                    {
                        "id": "S1",
                        "chunk_id": 501,
                        "page": 1,
                        "content": MOE_QUOTE,
                        "distance": 0.12,
                        "source_url": trusted["official_url"] + "#page=1",
                    }
                ],
            }
            proof = cite.verify_quote(packet, trusted, "S1", MOE_QUOTE, pdf_path)
            assert proof["integrity_status"] == "MECHANICAL_PDF_PAGE_QUOTE_MATCH"
            assert proof["source_id"] == MOE_ID
            assert proof["physical_page"] == 1

            # Partial-coverage catalog CoP quote preview succeeds with disclaimer.
            with patch.object(kb02.qa, "build_packet", return_value=packet), \
                 patch.object(kb02.qa, "approved_source", return_value=trusted):
                preview = kb02.build_review_preview(
                    MOE_ID,
                    packet["question"],
                    [{"evidence_id": "S1", "quote": MOE_QUOTE}],
                    pdf_path,
                )
                assert preview["status"] == "EXTRACTIVE_QUOTES_REVIEW_REQUIRED"
                assert "多頁文件僅檢索部分片段" in preview["message"]
                assert preview["ai_answer_generated"] is False
                assert preview["verified_quotes"][0]["physical_page"] == 1

            # Forged host on catalog source still fails closed.
            forged = dict(trusted, official_url="https://evil.test/MOE1996_e.pdf")
            try:
                cite.verify_quote(packet, forged, "S1", MOE_QUOTE, pdf_path)
            except cite.CitationRefused as exc:
                assert str(exc) == "invalid_official_url"
            else:
                raise AssertionError("Forged catalog URL accepted")


def test_private_beta_ui_multi_agency_dropdown_authority_filter_and_quote_preview():
    loaded = catalog.load_catalog()
    entry = loaded["sources"][MOE_ID]
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        pdf_dir = root / "approved-pdfs"
        pdf_dir.mkdir(mode=0o700)
        pdf_path = pdf_dir / entry["pdf_filename"]
        _, sha = make_synthetic_pdf(pdf_path, [MOE_QUOTE, MOE_PAGE2])
        state_dir = root / "sources"
        write_valid_state(state_dir, entry, sha, page_count=2, chunk_count=40)
        feedback_path = root / "feedback" / "feedback.jsonl"

        with patch.object(catalog, "STATE_DIR", state_dir):
            trusted_moe = qa.approved_source(MOE_ID)

            def fake_build_packet(sid, question):
                if sid == MOE_ID:
                    src = dict(trusted_moe)
                    content = MOE_QUOTE
                    chunk_id = 501
                    dist = 0.05
                    indexed = 40
                    complete = False
                else:
                    code = "APP145" if sid.endswith("145") else "APP149"
                    src = {
                        "source_id": sid,
                        "title": code,
                        "authority_code": "BD",
                        "edition_label": "PNAP " + code,
                        "official_url": f"https://www.bd.gov.hk/doc/en/resources/codes-and-references/practice-notes-and-circular-letters/pnap/APP/{code}.pdf",
                        "checksum": "a" * 64,
                        "approved_baseline": True,
                        "catalog_managed": False,
                        "revision_date": "NOT_VERIFIED",
                        "currentness_verified": False,
                    }
                    content = "Legacy APP passage for " + code
                    chunk_id = 115 if code == "APP145" else 121
                    dist = 0.25
                    indexed = 8
                    complete = True
                return {
                    "environment": "staging",
                    "database": "jason-os-knowledge-db-staging",
                    "read_only": True,
                    "production_write": False,
                    "guard_ok": True,
                    "question": question,
                    "source": src,
                    "answer_status": "EVIDENCE_ONLY_REVIEW_REQUIRED",
                    "retrieval_coverage": {
                        "indexed_chunks": indexed,
                        "retrieved_unique_chunks": 1,
                        "complete_index_coverage": complete,
                    },
                    "evidence": [
                        {
                            "id": "S1",
                            "chunk_id": chunk_id,
                            "page": 1,
                            "content": content,
                            "distance": dist,
                        }
                    ],
                }

            server = ui.build_server(0, token=TOKEN, feedback_path=feedback_path, pdf_dir=pdf_dir)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            port = server.server_address[1]
            try:
                status, _, raw_html = http_req(port, "GET", "/", token="")
                assert status == 200
                text_html = raw_html.decode("utf-8")
                assert "共 3 份" in text_html
                assert 'value="AUTHORITY:BD"' in text_html
                assert f'value="{MOE_ID}"' in text_html
                assert "__EXTRA_SOURCE_OPTIONS__" not in text_html
                assert "__NONCE__" not in text_html

                with patch.object(ui.qa, "build_packet", side_effect=fake_build_packet), \
                     patch.object(ui.qa, "approved_source", return_value=trusted_moe):
                    # Unknown authority filter fails closed.
                    status, _, _ = http_req(port, "POST", "/api/ask", {
                        "source": "AUTHORITY:FSD",
                        "question": "What are fire safety requirements?",
                    })
                    assert status == 400

                    # Department filter AUTHORITY:BD searches all 3 BD sources and ranks MOE #1.
                    status, _, raw = http_req(port, "POST", "/api/ask", {
                        "source": "AUTHORITY:BD",
                        "question": "What does MOE 1996 say about means of escape?",
                    })
                    assert status == 200, raw
                    resp = json.loads(raw)
                    assert resp["source"]["source_id"] == "AUTHORITY:BD"
                    assert len(resp["sources"]) == 3
                    assert resp["evidence"][0]["source_id"] == MOE_ID
                    assert resp["evidence"][0]["authority_code"] == "BD"
                    rid = resp["request_id"]

                    # Quote preview on catalog PDF verifies real PDF bytes.
                    status, _, raw = http_req(port, "POST", "/api/quote-preview", {
                        "request_id": rid,
                        "evidence_id": "S1",
                        "quote": MOE_QUOTE,
                    })
                    assert status == 200, raw
                    qp = json.loads(raw)
                    assert qp["source_id"] == MOE_ID
                    assert qp["physical_page"] == 1
                    assert qp["source_sha256"] == sha

                    # Feedback accepted for AUTHORITY:BD scope.
                    status, _, raw = http_req(port, "POST", "/api/feedback", {
                        "request_id": rid,
                        "source": "AUTHORITY:BD",
                        "type": "other",
                        "comment": "MOE 1996 excerpt looks accurate.",
                    })
                    assert status == 201, raw
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


def test_catalog_ingestion_cli_batched_extraction_sql_guards_and_rollback():
    loaded = catalog.load_catalog()
    entry = loaded["sources"][MOE_ID]
    plan = ingest.build_plan(MOE_ID, entry)
    assert plan["production_write"] is False
    assert plan["database_write_performed"] is False
    assert plan["db_writer_role"] == "ai_knowledge_writer_staging"

    # Refuse Production container in build_plan.
    try:
        ingest.build_plan(MOE_ID, entry, db_container="ai-knowledge-db-jiyckdrlappwgimwebnzxwmr")
    except ingest.CatalogIngestRefused:
        pass
    else:
        raise AssertionError("Production DB container accepted in build_plan")

    # Test oversized + NUL sanitization helper.
    segments = ingest._split_oversized_text("A\x00B" * 6000, max_chars=5000)
    assert len(segments) == 3
    assert all("\x00" not in seg and len(seg) <= 5000 for seg in segments)

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        pdf_path = root / "synthetic_moe.pdf"
        pages = [f"Page {i} means of escape exit width requirement paragraph {i}." for i in range(1, 6)]
        _, sha = make_synthetic_pdf(pdf_path, pages)

        # Force batched extraction (batch_pages=2 on 5-page PDF -> 3 batches).
        info, quality, payload = ingest.extract_and_chunk_pdf(pdf_path, entry, batch_pages=2)
        assert info["sha256"] == sha
        assert info["page_count"] == 5
        assert quality["native_text_pages"] == 5
        assert quality["text_coverage_ratio"] == 1.0
        assert quality["chunk_count"] >= 5

        # Validate generated atomic SQL contract.
        vectors = [[0.0] * 384 for _ in payload["chunks"]]
        sql = ingest.build_catalog_transaction_sql(
            entry=entry,
            defaults=loaded["defaults"],
            info=info,
            quality=quality,
            payload=payload,
            vectors=vectors,
        )
        inspection = inspect_transaction_sql(sql, len(payload["chunks"]))
        assert inspection["transaction_contract_ok"] is True

        # Blank scanned PDF must fail closed (OCR required).
        blank_pdf = root / "blank.pdf"
        make_synthetic_pdf(blank_pdf, ["", "", ""])
        try:
            ingest.extract_and_chunk_pdf(blank_pdf, entry)
        except ingest.CatalogIngestRefused as exc:
            assert str(exc) in ("no_primary_chunks_extracted", "pdf_text_coverage_too_low_ocr_required")
        else:
            raise AssertionError("Blank PDF was not refused")

        # Install verified artifacts (0600) + instant rollback via deactivate_source.
        pdf_dir = root / "approved-pdfs"
        state_dir = root / "sources"
        installed = ingest.install_verified_artifacts(
            entry=entry,
            pdf_path=pdf_path,
            info=info,
            quality=quality,
            integrity={"document_id": 99, "chunk_count": quality["chunk_count"]},
            pdf_dir=pdf_dir,
            state_dir=state_dir,
        )
        assert stat.S_IMODE(Path(installed["pdf_path"]).stat().st_mode) == 0o600
        assert stat.S_IMODE(Path(installed["state_path"]).stat().st_mode) == 0o600

        rollback = ingest.deactivate_source(MOE_ID, state_dir=state_dir)
        assert rollback["removed"] is True
        assert rollback["database_mutated"] is False
        assert not Path(installed["state_path"]).exists()


def test_controlled_ocr_opt_in_provenance_and_honest_citation_refusal():
    loaded = catalog.load_catalog()
    moe = loaded["sources"][MOE_ID]
    fs = loaded["sources"]["BD_COP_FS_2011_2024"]
    assert moe["ocr_allowed"] is True
    assert moe["ocr_languages"] == "eng"
    assert fs["ocr_allowed"] is False

    # Non-OCR catalog source must refuse enable_ocr even in plan mode.
    try:
        ingest.build_plan("BD_COP_FS_2011_2024", fs, enable_ocr=True)
    except ingest.CatalogIngestRefused as exc:
        assert str(exc) == "ocr_not_allowed_for_catalog_source"
    else:
        raise AssertionError("Non-OCR catalog source accepted enable_ocr")

    # Integrity SQL includes ocr_text/fused_text ONLY when allow_ocr=True.
    sql_no_ocr = catalog.build_catalog_integrity_sql("a" * 64, allow_ocr=False)
    sql_with_ocr = catalog.build_catalog_integrity_sql("a" * 64, allow_ocr=True)
    assert "ocr_text" not in sql_no_ocr
    assert "ocr_text" in sql_with_ocr and "fused_text" in sql_with_ocr

    # Default validated_evidence still refuses ocr_text; allow_ocr_text=True accepts it.
    ocr_row = {
        "chunk_id": 901,
        "page_start": 2,
        "page_end": 2,
        "evidence_origin": "ocr_text",
        "evidence_tier": "primary",
        "retrieval_role": "text-primary",
        "cosine_distance": 0.14,
        "content": MOE_QUOTE,
    }
    try:
        qa.validated_evidence([ocr_row], allow_structured_table=True, allow_ocr_text=False)
    except qa.BetaRefused:
        pass
    else:
        raise AssertionError("ocr_text accepted without allow_ocr_text=True")
    ok_rows = qa.validated_evidence([ocr_row], allow_structured_table=True, allow_ocr_text=True)
    assert ok_rows[0]["evidence_origin"] == "ocr_text"

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        pdf_path = root / "scanned_moe.pdf"
        _, sha = make_synthetic_pdf(pdf_path, ["", ""])

        # Mock local augment_ocr_v2 to simulate recovering OCR text from scanned pages.
        def fake_augment(manifest, _pdf, *, languages, dpi, tessdata):
            out = json.loads(json.dumps(manifest))
            for unit in out["units"]:
                unit["ocr"] = {
                    "eligible": True,
                    "performed": True,
                    "engine": "tesseract",
                    "engine_version": "tesseract 5.3.4",
                    "languages": [languages],
                    "dpi": dpi,
                    "mode": "full-page",
                    "status": "text_recovered",
                    "text": f"Scanned page {unit['page_number']}: {MOE_QUOTE}",
                    "text_chars": len(MOE_QUOTE) + 20,
                    "error": None,
                }
            return out

        with patch.object(ingest.ocr_stage, "validate_languages", return_value=["eng"]), \
             patch.object(ingest.ocr_stage, "tesseract_version", return_value="tesseract 5.3.4"), \
             patch.object(ingest.ocr_stage, "augment_manifest", side_effect=fake_augment):
            info, quality, payload = ingest.extract_and_chunk_pdf(
                pdf_path, moe, enable_ocr=True, ocr_languages="eng", ocr_dpi=250
            )
        assert info["sha256"] == sha
        assert quality["ocr_used"] is True
        assert quality["ocr_recovered_pages"] == 2
        assert quality["counts_by_origin"].get("ocr_text", 0) >= 2
        assert quality["text_coverage_ratio"] == 1.0

        vectors = [[0.0] * 384 for _ in payload["chunks"]]
        sql = ingest.build_catalog_transaction_sql(
            entry=moe,
            defaults=loaded["defaults"],
            info=info,
            quality=quality,
            payload=payload,
            vectors=vectors,
        )
        assert inspect_transaction_sql(sql, len(payload["chunks"]))["transaction_contract_ok"]
        assert '"ocr_used":true' in sql

        state_dir = root / "sources"
        pdf_dir = root / "approved-pdfs"
        ingest.install_verified_artifacts(
            entry=moe,
            pdf_path=pdf_path,
            info=info,
            quality=quality,
            integrity={"document_id": 88, "chunk_count": quality["chunk_count"]},
            pdf_dir=pdf_dir,
            state_dir=state_dir,
        )
        with patch.object(catalog, "STATE_DIR", state_dir):
            resolved = qa.approved_source(MOE_ID)
            assert resolved["ocr_used"] is True

            # Honest citation guard: never misrepresent OCR text as native PDF text match.
            packet = {
                "environment": "staging",
                "read_only": True,
                "production_write": False,
                "guard_ok": True,
                "source": dict(resolved),
                "evidence": [
                    {
                        "id": "S1",
                        "chunk_id": 901,
                        "page": 1,
                        "evidence_origin": "ocr_text",
                        "content": MOE_QUOTE,
                        "source_url": resolved["official_url"] + "#page=1",
                    }
                ],
            }
            try:
                cite.verify_quote(packet, resolved, "S1", MOE_QUOTE, pdf_path)
            except cite.CitationRefused as exc:
                assert str(exc) == "ocr_quote_requires_visual_pdf_review"
            else:
                raise AssertionError("OCR chunk passed native PDF quote match")

            # Non-OCR catalog entry must reject state with ocr_used=True.
            fs_state = write_valid_state(state_dir, fs, "c" * 64)
            fs_data = json.loads(fs_state.read_text(encoding="utf-8"))
            fs_data["ocr_used"] = True
            fs_state.write_text(json.dumps(fs_data), encoding="utf-8")
            try:
                catalog.resolve_verified_catalog_source("BD_COP_FS_2011_2024")
            except catalog.CatalogRefused as exc:
                assert str(exc) == "state_ocr_not_allowed_by_catalog"
            else:
                raise AssertionError("Non-OCR source accepted ocr_used state")


def test_backup_staging_db_script_guards():
    script = Path(__file__).resolve().parent / "ops" / "backup_staging_db_v1.sh"
    assert script.is_file()
    assert os.access(script, os.X_OK), "backup_staging_db_v1.sh must be executable"

    syntax = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr

    dry = subprocess.run([str(script), "--dry-run"], capture_output=True, text=True)
    assert dry.returncode == 0, dry.stderr
    assert "BACKUP_PLAN_ONLY" in dry.stdout
    assert "production_write=false" in dry.stdout
    assert "container=jason-os-knowledge-db-staging" in dry.stdout

    # Refuse Production container explicitly.
    refused = subprocess.run(
        [str(script), "--container", "ai-knowledge-db-jiyckdrlappwgimwebnzxwmr", "--dry-run"],
        capture_output=True,
        text=True,
    )
    assert refused.returncode != 0
    assert "BACKUP_REFUSED" in refused.stderr


def test_frozen_and_production_boundaries_untouched():
    for filename in (
        "beta_source_catalog_staging_v1.py",
        "ingest_beta_catalog_source_staging_v1.py",
    ):
        text = (Path(__file__).resolve().parent / filename).read_text(encoding="utf-8")
        for forbidden in (
            "/opt/ai-knowledge/",
            "ai-knowledge-db-jiyckdrlappwgimwebnzxwmr",
            "answer_knowledge",
            "graph_search_v1",
            "hybrid_search_v3",
            "0.0.0.0",
            "gdrive-bd-write:",
        ):
            assert forbidden not in text, (filename, forbidden)


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(name + ": PASS")
    print("MULTI-AGENCY BETA CATALOG, UI, INGESTION & BACKUP CONTRACT: PASS")


if __name__ == "__main__":
    main()
