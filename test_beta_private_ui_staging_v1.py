#!/usr/bin/env python3
"""Offline security, UX and no-provider tests for the local Private Beta UI."""
import http.client
import hashlib
import json
import os
import stat
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import beta_private_ui_staging_v1 as ui

TOKEN = "test-token-not-a-secret"
APP145_URL = (
    "https://www.bd.gov.hk/doc/en/resources/codes-and-references/"
    "practice-notes-and-circular-letters/pnap/APP/APP145.pdf"
)


def sample_packet(question):
    return {
        "question": question,
        "source": {
            "source_id": "BD_PNAP_APP145",
            "title": "Fire Safety (Buildings) Ordinance Cap. 572",
            "official_url": APP145_URL,
            "revision_date": "NOT_VERIFIED",
            "checksum": "a" * 64,
        },
        "retrieval_coverage": {
            "indexed_chunks": 8,
            "retrieved_unique_chunks": 8,
            "complete_index_coverage": True,
        },
        "evidence": [
            {
                "id": "S1", "chunk_id": 115, "page": 3,
                "content": "Director of Buildings and Director of Fire Services"
            },
        ],
    }


def http_request(port, method, path, body=None, token=TOKEN, origin=True,
                 host_override=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {
        "Content-Type": "application/json",
        "X-Jason-OS-Beta-Token": token,
    }
    if origin:
        headers["Origin"] = "http://127.0.0.1:" + str(port)
    if host_override:
        headers["Host"] = host_override
    conn.request(method, path,
                 body=json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None,
                 headers=headers)
    resp = conn.getresponse()
    status, headers = resp.status, dict(resp.getheaders())
    data = resp.read()
    conn.close()
    return status, headers, data


def with_local_server(test_fn):
    with tempfile.TemporaryDirectory() as root:
        feedback = Path(root) / "private-feedback" / "feedback.jsonl"
        server = ui.build_server(0, token=TOKEN, feedback_path=feedback)
        assert server.server_address[0] == "127.0.0.1"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            test_fn(server.server_address[1], feedback)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


def test_runtime_binding_and_private_entrypoint():
    assert ui.HOST == "127.0.0.1"
    assert ui.DEFAULT_PORT >= 1024
    assert "staging" in str(ui.FEEDBACK_PATH)
    assert "/opt/ai-knowledge" not in str(ui.FEEDBACK_PATH)
    assert "0.0.0.0" not in Path(ui.__file__).read_text(encoding="utf-8")
    html = ui.PAGE_PATH.read_text(encoding="utf-8")
    assert "<html lang=\"zh-Hant\">" in html
    assert "innerHTML" not in html
    assert "localStorage" not in html
    assert 'type="password"' in html
    assert "https://" not in html
    assert "nonce=\"__NONCE__\"" in html

    def run(port, feedback_path):
        status, headers, body = http_request(port, "GET", "/", token="")
        assert status == 200
        assert b"Knowledge Brain" in body
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert "script-src 'nonce-" in headers["Content-Security-Policy"]
        assert b"__NONCE__" not in body
        assert "no-store" in headers["Cache-Control"]
        assert not feedback_path.exists()
        status, _, _ = http_request(port, "GET", "/", host_override="evil.test")
        assert status == 403
    with_local_server(run)


def test_auth_origin_and_allowed_query_fields():
    def run(port, feedback_path):
        data = {"source": "BD_PNAP_APP145", "question": "Who is the enforcement authority?"}
        status, _, _ = http_request(port, "POST", "/api/ask", data, token="invalid")
        assert status == 401
        status, _, _ = http_request(port, "POST", "/api/ask", data, origin=False)
        assert status == 403
        status, _, _ = http_request(port, "POST", "/api/ask", data,
                                    host_override="evil.test")
        assert status == 403
        for invalid in (
            {"source": "BD_PNAP_APP999", "question": "valid question"},
            {"source": "BD_PNAP_APP145", "question": "valid question",
             "generate_answer": True},
            {"source": "BD_PNAP_APP145", "question": "no"},
        ):
            status, _, body = http_request(port, "POST", "/api/ask", invalid)
            assert status == 400, body
        assert not feedback_path.exists()
    with_local_server(run)


def test_evidence_uses_existing_staging_and_currentness_guard():
    safe = "根據 APP145 第9段，兩位執法機關如何分工？"
    unsafe = (
        "截至2026年10月31日，第572章消防安全（建築物）條例"
        "的現行規定是否與 APP145 完全相同？最新法定期限是甚麼？"
    )
    def run(port, feedback_path):
        with patch.object(ui.qa, "build_packet",
                          side_effect=lambda source, q: sample_packet(q)) as build, \
             patch.object(ui.qa, "generate_draft",
                          side_effect=AssertionError("external AI must not run")):
            for question, expected in (
                (safe, "EVIDENCE_ONLY_REVIEW_REQUIRED"),
                (unsafe, "CURRENTNESS_UNVERIFIED_ABSTAIN")
            ):
                status, _, raw = http_request(port, "POST", "/api/ask", {
                    "source": "BD_PNAP_APP145", "question": question,
                })
                assert status == 200, raw
                response = json.loads(raw)
                assert response["status"] == expected
                if expected == "EVIDENCE_ONLY_REVIEW_REQUIRED":
                    assert "尚未評估其是否足以回答問題" in response["message"]
                assert response["ai_answer_generated"] is False
                assert response["production_write"] is False
                assert response["coverage"]["complete_index_coverage"] is True
                assert response["evidence"][0]["source_url"] == APP145_URL + "#page=3"
                assert response["source"]["revision_date"] == "NOT_VERIFIED"
                assert len(response["request_id"]) == 16
            assert build.call_count == 2
        assert not feedback_path.exists()
    with_local_server(run)



def auto_packet(sid, question, distance):
    packet = sample_packet(question)
    packet["source"] = dict(packet["source"])
    packet["source"]["source_id"] = sid
    if sid == "BD_PNAP_APP149":
        packet["source"]["title"] = "Temporary Authorized Signatory APP149"
        packet["source"]["official_url"] = APP145_URL.replace("APP145", "APP149")
    packet["evidence"] = [dict(packet["evidence"][0])]
    packet["evidence"][0]["distance"] = distance
    packet["evidence"][0]["chunk_id"] = 123 if sid.endswith("149") else 115
    return packet


def test_question_first_auto_two_sources_global_rank_and_feedback():
    question = "臨時認可簽署人有甚麼責任？"
    def build(sid, q):
        assert q == question
        assert sid in ui.qa.ALLOWED
        return auto_packet(sid, q, 0.10 if sid.endswith("149") else 0.25)

    def run(port, feedback_path):
        with patch.object(ui.qa, "build_packet", side_effect=build) as mocked, \
             patch.object(ui.qa, "generate_draft",
                          side_effect=AssertionError("NO AI")):
            status, _, raw = http_request(port, "POST", "/api/ask",
                                          {"question": question})
            assert status == 200, raw
            result = json.loads(raw)
            assert result["source"]["source_id"] == "AUTO_APPROVED"
            assert [src["source_id"] for src in result["sources"]] == list(ui.qa.ALLOWED)
            assert result["coverage"] == {
                "indexed_chunks": 16, "retrieved_unique_chunks": 16,
                "complete_index_coverage": True,
            }
            assert [e["source_id"] for e in result["evidence"]] == [
                "BD_PNAP_APP149", "BD_PNAP_APP145"]
            assert result["evidence"][0]["id"] == "S1"
            assert result["evidence"][0]["source_url"].endswith("APP149.pdf#page=3")
            assert result["evidence"][1]["source_url"].endswith("APP145.pdf#page=3")
            assert result["ai_answer_generated"] is False
            assert result["production_write"] is False
            assert mocked.call_count == 2

        rid = result["request_id"]
        status, _, _ = http_request(port, "POST", "/api/feedback", {
            "request_id": rid, "source": "BD_PNAP_APP145",
            "type": "other", "comment": "Wrong auto-search scope",
        })
        assert status == 400
        assert not feedback_path.exists()
        status, _, raw = http_request(port, "POST", "/api/feedback", {
            "request_id": rid, "source": "AUTO_APPROVED",
            "type": "other", "comment": "Evidence order reviewed",
        })
        assert status == 201, raw
        saved = feedback_path.read_text(encoding="utf-8")
        assert '"source_id": "AUTO_APPROVED"' in saved
        assert question not in saved
    with_local_server(run)


def test_auto_currentness_refusal_and_fail_closed_missing_source():
    question = "截至2026年11月1日，現行法定期限是甚麼？"
    def build(sid, q):
        return auto_packet(sid, q, 0.2)
    def run(port, feedback_path):
        with patch.object(ui.qa, "build_packet", side_effect=build):
            status, _, raw = http_request(port, "POST", "/api/ask",
                                          {"source": "AUTO_APPROVED", "question": question})
            assert status == 200, raw
            result = json.loads(raw)
            assert result["status"] == "CURRENTNESS_UNVERIFIED_ABSTAIN"
            assert result["ai_answer_generated"] is False
        def missing(sid, q):
            if sid == "BD_PNAP_APP149":
                raise ui.qa.BetaRefused("missing_verified_source")
            return auto_packet(sid, q, 0.2)
        with patch.object(ui.qa, "build_packet", side_effect=missing):
            status, _, raw = http_request(port, "POST", "/api/ask",
                                          {"question": question})
            assert status == 400, raw
            assert "missing_verified_source" in raw.decode("utf-8")
        with patch.object(ui.qa, "build_packet", side_effect=lambda sid, q:
                          sample_packet(q) if sid.endswith("149") else auto_packet(sid,q,0.2)):
            status, _, raw = http_request(port, "POST", "/api/ask",
                                          {"question": question})
            assert status == 400, raw
            assert b"unexpected_source" in raw or b"invalid_retrieval_distance" in raw
        assert not feedback_path.exists()
    with_local_server(run)


def test_out_of_scope_query_is_not_misrepresented_as_verified():
    """Q19b is still evidence-only; do not claim P1 sufficiency detection."""
    question = "消防處消防設施的設計規範包括哪些具體技術要求？"
    def run(port, feedback_path):
        with patch.object(ui.qa, "build_packet",
                          side_effect=lambda sid, q: auto_packet(sid, q, 0.3)):
            status, _, raw = http_request(port, "POST", "/api/ask",
                                          {"question": question})
        assert status == 200, raw
        result = json.loads(raw)
        assert result["status"] == "EVIDENCE_ONLY_REVIEW_REQUIRED"
        assert "尚未評估其是否足以回答問題" in result["message"]
        assert result["coverage"]["retrieved_unique_chunks"] == 16
        assert result["ai_answer_generated"] is False
        assert not feedback_path.exists()
    with_local_server(run)


def test_question_first_evidence_panel_layout_security_and_ux():
    """Guard actual UI flow, not a duplicate backend parser/retrieval suite."""
    html = ui.PAGE_PATH.read_text(encoding="utf-8")
    assert html.index('id="question"') < html.index('id="connectionSettings"')
    assert html.index('id="connectionSettings"') < html.index('id="askButton"')
    assert 'id="sourcePanel"' in html
    assert 'id="quickExamples"' in html
    assert 'data-example=' in html
    assert 'sourcePanel.appendChild(doc)' in html
    assert 'data.evidence.forEach(function (item)' in html
    assert '官方原文證據 · 全部 ' in html
    assert '取回數量及排名不代表答案正確性或證據充分性' in html
    assert '本次查詢未完成，未產生可驗證證據' in html
    assert 'CURRENTNESS_UNVERIFIED_ABSTAIN' in html
    assert '已取回候選來源片段 — 證據充分性未驗證' in html
    assert '相似片段可能與問題不直接相關' in html
    assert '已找到來源片段 — 尚未生成 AI 答案' not in html
    # Authentication stays token-in-memory / local browser only.
    assert 'id="token" type="password"' in html
    assert 'document.getElementById("connectionSettings").open = true' in html
    assert 'localStorage' not in html
    assert 'innerHTML' not in html
    assert '<iframe' not in html
    assert 'https://' not in html
    assert 'type="button" class="example"' in html


def test_auto_is_default_in_browser_and_manual_filter_is_optional():
    html = ui.PAGE_PATH.read_text(encoding="utf-8")
    assert '<option value="AUTO_APPROVED" selected>' in html
    assert 'id="sourceFilter"' in html
    assert "進階選項" in html
    assert "data.sources.forEach" in html
    assert "item.source_id" in html


def test_feedback_append_is_private_and_not_a_query_log():
    def run(port, feedback_path):
        with patch.object(ui.qa, "build_packet",
                          side_effect=lambda source, q: sample_packet(q)):
            status, _, raw = http_request(port, "POST", "/api/ask", {
                "source": "BD_PNAP_APP145",
                "question": "According to APP145, what is the enforcement authority?",
            })
        assert status == 200
        rid = json.loads(raw)["request_id"]
        feedback = {
            "request_id": rid, "source": "BD_PNAP_APP145",
            "type": "answer_wrong",
            "comment": "The source paragraph should be more prominent.",
        }
        status, _, _ = http_request(port, "POST", "/api/feedback",
                                    {**feedback, "request_id": "0" * 16})
        assert status == 400
        assert not feedback_path.exists()
        status, _, raw = http_request(port, "POST", "/api/feedback", feedback)
        assert status == 201, raw
        assert feedback_path.exists()
        assert stat.S_IMODE(feedback_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(feedback_path.stat().st_mode) == 0o600
        content = feedback_path.read_text(encoding="utf-8")
        item = json.loads(content.strip())
        assert item["status"] == "NEW"
        assert item["request_id"] == rid
        assert item["environment"] == "staging"
        assert "enforcement authority?" not in content
        assert "The source paragraph" in item["comment"]
        assert "api_key" not in content
    with_local_server(run)


def test_feedback_symlink_refused():
    with tempfile.TemporaryDirectory() as root:
        directory = Path(root) / "private"
        directory.mkdir(mode=0o700)
        protected = Path(root) / "protected.jsonl"
        protected.write_text("DO NOT CHANGE", encoding="utf-8")
        (directory / "feedback.jsonl").symlink_to(protected)
        try:
            ui.append_feedback({"type": "other"}, directory / "feedback.jsonl")
        except (OSError, ui.UIRefused):
            pass
        else:
            raise AssertionError("symlink feedback was written")
        assert protected.read_text(encoding="utf-8") == "DO NOT CHANGE"


def test_no_hidden_api_or_production_side_effects():
    code = Path(ui.__file__).read_text(encoding="utf-8")
    assert "qa.build_packet(" in code
    assert "qa.currentness_abstention(" in code
    for unsafe in ("generate_draft(", "api.deepseek.com", "0.0.0.0",
                   "subprocess.Popen", "systemctl", "DELETE FROM",
                   "UPDATE documents", "INSERT INTO",
                   "gdrive-bd-write:", "ai-knowledge-db-jiyckdrlappwgimwebnzxwmr"):
        assert unsafe not in code, unsafe


def with_reviewed_test_pack(fn, enabled=True):
    """Synthetic transport bytes only; no real source, model or Collection."""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        package = root / "fixture.apkg"
        content = b"PK-synthetic-pinned-transport-fixture"
        package.write_bytes(content)
        package.chmod(0o600)
        original = root / "APP149.pdf"
        original.write_bytes(b"synthetic-historical-source")
        server = ui.build_server(0, token=TOKEN, pdf_dir=root,
                                 feedback_path=root / "feedback.jsonl",
                                 test_pack_path=package if enabled else None)
        server.recent_requests["a" * 16] = {
            "status": "EVIDENCE_ONLY_REVIEW_REQUIRED",
            "evidence": {"S1": {"source_id": "BD_PNAP_APP149"}},
        }
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        with patch.object(ui, "TEST_PACK_SHA256", hashlib.sha256(content).hexdigest()), \
             patch.object(ui, "TEST_PACK_SOURCE_SHA256",
                          hashlib.sha256(original.read_bytes()).hexdigest()):
            thread.start()
            try:
                fn(server.server_address[1], server, package, original, content)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
        assert not (root / "feedback.jsonl").exists()


def pack_download_body(**overrides):
    return {"request_id": "a" * 16, "pack_id": ui.TEST_PACK_ID,
            "test_profile_only": True, **overrides}


def test_reviewed_pack_metadata_and_exact_download_bytes():
    def run(port, server, package, original, content):
        before = {p.name: p.read_bytes() for p in package.parent.iterdir()}
        status, _, raw = http_request(port, "POST", "/api/test-pack", {"request_id": "a" * 16})
        assert status == 200, raw
        meta = json.loads(raw)
        assert meta["enabled"] is True
        assert meta["personal_collection_release_authorized"] is False
        assert [c["id"] for c in meta["cards"]] == ["R01", "R02", "R03", "R04", "R05"]
        assert [c["page"] for c in meta["cards"]] == [1, 1, 1, 4, 5]
        assert str(package) not in raw.decode()
        status, headers, raw = http_request(port, "POST", "/api/test-pack/download", pack_download_body())
        assert status == 200 and raw == content
        assert hashlib.sha256(raw).hexdigest() == meta["sha256"]
        assert headers["Content-Type"] == "application/octet-stream"
        assert headers["Content-Disposition"] == 'attachment; filename="' + ui.TEST_PACK_FILENAME + '"'
        assert "no-store" in headers["Cache-Control"]
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert before == {p.name: p.read_bytes() for p in package.parent.iterdir()}
    with_reviewed_test_pack(run)


def test_reviewed_pack_disabled_and_existing_service_default():
    def run(port, server, *unused):
        status, _, raw = http_request(port, "POST", "/api/test-pack", {"request_id": "a" * 16})
        assert status == 200 and json.loads(raw) == {"enabled": False}
        status, _, raw = http_request(port, "POST", "/api/test-pack/download", pack_download_body())
        assert status == 400 and json.loads(raw)["error"] == "test_pack_disabled"
    with_reviewed_test_pack(run, enabled=False)


def test_reviewed_pack_auth_origin_host_and_no_get_download():
    def run(port, server, *unused):
        for path, body in (("/api/test-pack", {"request_id": "a" * 16}),
                           ("/api/test-pack/download", pack_download_body())):
            for args, expected in (({"token": "invalid"}, 401), ({"origin": False}, 403),
                                   ({"host_override": "untrusted.invalid"}, 403)):
                status, _, raw = http_request(port, "POST", path, body, **args)
                assert status == expected, raw
            assert http_request(port, "GET", path)[0] == 404
    with_reviewed_test_pack(run)


def test_reviewed_pack_rejects_untrusted_fields_requests_and_refusal():
    def run(port, server, *unused):
        for body in (pack_download_body(pack_id="../../other.apkg"),
                     pack_download_body(test_profile_only=False),
                     pack_download_body(test_profile_only="true"),
                     pack_download_body(path="/private/arbitrary"),
                     pack_download_body(request_id="b" * 16),
                     pack_download_body(request_id=[])):
            assert http_request(port, "POST", "/api/test-pack/download", body)[0] == 400
        for changed in ({"status": "CURRENTNESS_UNVERIFIED_ABSTAIN"},
                        {"evidence": {"S1": {"source_id": "BD_PNAP_APP145"}}}):
            server.recent_requests["b" * 16] = {**server.recent_requests["a" * 16], **changed}
            assert http_request(port, "POST", "/api/test-pack", {"request_id": "b" * 16})[0] == 400
            assert http_request(port, "POST", "/api/test-pack/download",
                                pack_download_body(request_id="b" * 16))[0] == 400
    with_reviewed_test_pack(run)


def test_reviewed_pack_tampering_missing_files_and_bounded_reads():
    def run(port, server, package, original, content):
        for target in (package, original):
            good = target.read_bytes()
            target.write_bytes(b"changed")
            for path, body in (("/api/test-pack", {"request_id": "a" * 16}),
                               ("/api/test-pack/download", pack_download_body())):
                status, _, raw = http_request(port, "POST", path, body)
                assert status == 400 and json.loads(raw)["error"] == "test_pack_checksum_mismatch"
            target.unlink()
            status, _, raw = http_request(port, "POST", "/api/test-pack/download", pack_download_body())
            assert status == 503 and str(target) not in raw.decode()
            target.write_bytes(good)
            target.chmod(0o600)
        package.write_bytes(b"x" * (1024 * 1024 + 1))
        assert http_request(port, "POST", "/api/test-pack/download", pack_download_body())[0] == 400
        server.test_pack_path = Path("relative.apkg")
        assert http_request(port, "POST", "/api/test-pack/download", pack_download_body())[0] == 400
    with_reviewed_test_pack(run)


def test_reviewed_pack_private_file_and_symlink_guards():
    if os.name != "posix":
        print("POSIX file ownership/mode/symlink acceptance: NOT VERIFIED on this platform")
        return
    def run(port, server, package, original, content):
        for target in (package, package.parent):
            old = stat.S_IMODE(target.stat().st_mode)
            target.chmod(0o755)
            assert http_request(port, "POST", "/api/test-pack/download", pack_download_body())[0] == 400
            target.chmod(old)
        saved = package.with_suffix(".saved")
        package.rename(saved)
        package.symlink_to(saved)
        assert http_request(port, "POST", "/api/test-pack/download", pack_download_body())[0] == 400
        package.unlink()
        saved.rename(package)
        # A linked parent must fail as well, even if the target bytes match.
        link = package.parent / "linked-parent"
        link.symlink_to(package.parent, target_is_directory=True)
        server.test_pack_path = link / package.name
        assert http_request(port, "POST", "/api/test-pack/download", pack_download_body())[0] == 400
        link.unlink()
    with_reviewed_test_pack(run)


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(name + ": PASS")
    print("PRIVATE BETA LOCAL UI CONTRACT: PASS")


if __name__ == "__main__":
    main()
