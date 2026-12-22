#!/usr/bin/env python3
"""Private Beta v0.1: loopback-only web UI for existing Staging source Q&A.

Only a local/SSH-forwarded, token-authenticated UI is supported. Queries reuse
beta_ask_staging_v1 (including deterministic currentness abstention). No LLM,
Production/Drive writes, public listener, or auto-starting service.
Feedback is the sole permitted local Staging write, append-only JSONL.
"""

import argparse
import datetime
import hashlib
import hmac
import html as html_lib
import json
import math
import os
import secrets
import stat
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import beta_ask_staging_v1 as qa
import kb02_extractive_review_staging_v1 as kb02
from citation_integrity_staging_v1 import CitationRefused

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
PAGE_PATH = Path(__file__).with_suffix(".html")
FEEDBACK_PATH = Path("/var/lib/jason-os/private-beta-staging/feedback.jsonl")
# Manually provisioned, checksum-verified original PDF copies. No Drive/network
# access from the browser server; KB-01 enforces exact approved SHA on every use.
APPROVED_PDF_DIR = Path("/var/lib/jason-os/private-beta-staging/approved-pdfs")
MAX_REQUEST_BYTES = 4096
MAX_FEEDBACK_CHARS = 1000
MAX_MULTI_SOURCE_EVIDENCE = 24
FEEDBACK_TYPES = frozenset(("answer_wrong", "source_outdated", "card_idea", "other"))

# Immutable INITIAL pack from the owner-accepted R01-R05 historical candidates,
# exported with the existing exporter and imported in a disposable desktop
# profile on 2026-11-29. This is NOT a personal-deck or current-law release.
# No package is shipped, generated, discovered or enabled automatically.
TEST_PACK_ID = "app149-2010-12-test-r01-r05-v1"
TEST_PACK_FILENAME = "JasonOS-APP149-2010-12-TEST-ONLY.apkg"
TEST_PACK_SHA256 = "58fca05ca11224c54edc7d85e593cca2bcb5af027cee9fd3416603ce72b78c2e"
TEST_PACK_SOURCE_SHA256 = "a5b4d5a1af5f4a32b43973db33d95436f9390e8e2da77747ee666015077bb1a8"
TEST_PACK_SOURCE_URL = (
    "https://www.bd.gov.hk/doc/en/resources/codes-and-references/"
    "practice-notes-and-circular-letters/pnap/APP/APP149.pdf")
TEST_PACK_CARDS = (
    ("R01", "AS = authorized signatory", 1),
    ("R02", "PRC = prescribed registered contractor", 1),
    ("R03", "BA = Building Authority", 1),
    ("R04", "更換 AS 的通知表格：Appendix A（PNRC 72）", 4),
    ("R05", "臨時 AS 提名表格：Appendix B（PNRC 72）", 5),
)


class UIRefused(ValueError):
    pass


def read_pinned_test_file(path, expected_sha256, limit, private=False):
    """Bounded read; hash the exact opened bytes returned to the caller."""
    path = Path(path)
    if (not path.is_absolute()
            or any(p.is_symlink() for p in (path, *path.parents))):
        raise UIRefused("test_pack_file_unsafe")
    if private and os.name == "posix":
        parent = path.parent.stat()
        if (parent.st_uid != os.geteuid()
                or stat.S_IMODE(parent.st_mode) & 0o077):
            raise UIRefused("test_pack_directory_not_private")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not 0 < info.st_size <= limit):
            raise UIRefused("test_pack_file_unsafe")
        if private and os.name == "posix" and (
                info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077):
            raise UIRefused("test_pack_file_not_private")
        content = handle.read(limit + 1)
    if len(content) > limit or hashlib.sha256(content).hexdigest() != expected_sha256:
        raise UIRefused("test_pack_checksum_mismatch")
    return content


def reviewed_test_pack(data, recent_requests, pack_path, pdf_dir, download=False):
    """Serve one pre-reviewed static TEST pack, never convert a query/preview."""
    fields = {"request_id", "pack_id", "test_profile_only"} if download else {"request_id"}
    if not isinstance(data, dict) or set(data) != fields:
        raise UIRefused("invalid_test_pack_fields")
    rid = data["request_id"]
    session = recent_requests.get(rid) if isinstance(rid, str) else None
    if (not isinstance(session, dict)
            or session.get("status") != "EVIDENCE_ONLY_REVIEW_REQUIRED"
            or not any(ev.get("source_id") == "BD_PNAP_APP149"
                       for ev in session.get("evidence", {}).values())):
        raise UIRefused("test_pack_not_available_for_request")
    if download and (data["pack_id"] != TEST_PACK_ID
                     or data["test_profile_only"] is not True):
        raise UIRefused("test_profile_confirmation_required")
    if pack_path is None:
        if download:
            raise UIRefused("test_pack_disabled")
        return {"enabled": False}
    # Recheck BOTH artifacts on metadata and every download. Never infer source
    # or package integrity from an earlier HTTP success or cached metadata.
    read_pinned_test_file(Path(pdf_dir) / "APP149.pdf",
                          TEST_PACK_SOURCE_SHA256, 1024 * 1024)
    package = read_pinned_test_file(pack_path, TEST_PACK_SHA256,
                                    1024 * 1024, private=True)
    if download:
        return package
    return {
        "enabled": True, "pack_id": TEST_PACK_ID,
        "filename": TEST_PACK_FILENAME, "sha256": TEST_PACK_SHA256,
        "source_edition": "APP149 (2010-12)",
        "source_url": TEST_PACK_SOURCE_URL,
        "test_profile_only": True, "personal_collection_release_authorized": False,
        "cards": [{"id": rid, "summary": title, "page": page}
                  for rid, title, page in TEST_PACK_CARDS],
    }


AUTO_SCOPE = "AUTO_APPROVED"
AUTHORITY_SCOPE_PREFIX = "AUTHORITY:"


def _resolve_ask_scope(source_id):
    active = qa.active_beta_sources_summary()
    active_ids = tuple(item["source_id"] for item in active)
    if source_id == AUTO_SCOPE:
        title = (
            "自動搜尋已核准的 APP145／APP149"
            if len(active_ids) == 2
            else "自動搜尋所有已核准文件（共 " + str(len(active_ids)) + " 份）"
        )
        return active_ids, title, True
    if source_id.startswith(AUTHORITY_SCOPE_PREFIX):
        authority_code = source_id[len(AUTHORITY_SCOPE_PREFIX):]
        matched = [item for item in active if item.get("authority_code") == authority_code]
        if not matched:
            raise UIRefused("source_not_allowed")
        label = matched[0].get("authority_label") or authority_code
        title = "按部門搜尋：" + label + "（共 " + str(len(matched)) + " 份）"
        return tuple(item["source_id"] for item in matched), title, True
    if source_id in active_ids:
        return (source_id,), None, False
    raise UIRefused("source_not_allowed")


def render_ui_html(nonce):
    raw_html = PAGE_PATH.read_text(encoding="utf-8").replace("__NONCE__", nonce)
    active = qa.active_beta_sources_summary()
    catalog_items = [item for item in active if item.get("catalog_managed") is True]
    if not catalog_items:
        return raw_html.replace("<!--__EXTRA_SOURCE_OPTIONS__-->", "")

    # Build department filter options + verified catalog source options safely.
    by_authority = {}
    authority_labels = {}
    for item in active:
        code = item.get("authority_code") or "Other"
        by_authority[code] = by_authority.get(code, 0) + 1
        authority_labels.setdefault(code, item.get("authority_label") or code)

    extra_lines = []
    for code, count in by_authority.items():
        opt_value = html_lib.escape(AUTHORITY_SCOPE_PREFIX + code, quote=True)
        opt_label = html_lib.escape(
            "按部門搜尋：" + authority_labels[code] + "（" + str(count) + " 份）"
        )
        extra_lines.append(f'                <option value="{opt_value}">{opt_label}</option>')
    for item in catalog_items:
        opt_value = html_lib.escape(item["source_id"], quote=True)
        opt_label = html_lib.escape(
            "只搜尋 [" + item["authority_code"] + "] " + item["edition_label"]
        )
        extra_lines.append(f'                <option value="{opt_value}">{opt_label}</option>')

    rendered = raw_html.replace(
        "自動搜尋所有已核准文件（APP145 + APP149）",
        "自動搜尋所有已核准文件（共 " + str(len(active)) + " 份）",
        1,
    )
    return rendered.replace("<!--__EXTRA_SOURCE_OPTIONS__-->", "\n".join(extra_lines), 1)


def ask_evidence(data):
    """Question-first auto search across all active Staging-verified sources.

    Keep the existing one-source path for backward-compatible manual filters
    and add multi-agency department filters (AUTHORITY:<CODE>).
    The frozen retrieval primitives and their per-source integrity checks stay
    unchanged. Global ranking is by comparable cosine distance, not a verdict
    on semantic correctness or current legal applicability.
    """
    if not isinstance(data, dict) or set(data) not in (
            {"question"}, {"question", "source"}):
        raise UIRefused("invalid_query_fields")
    question = data["question"]
    source_id = data.get("source", AUTO_SCOPE)
    if not isinstance(source_id, str):
        raise UIRefused("source_not_allowed")
    scope, scope_title, multi_source = _resolve_ask_scope(source_id)
    if not isinstance(question, str) or not 5 <= len(question.strip()) <= 1200:
        raise UIRefused("invalid_question_length")
    question = question.strip()
    # Fail closed: no partial result if a required approved source cannot pass
    # its existing checksum/index/Staging checks. Never silently omit it.
    packets = [qa.build_packet(sid, question) for sid in scope]
    descriptions = []
    ranked = []
    for expected_source_id, packet in zip(scope, packets):
        ref = packet["source"]
        if ref["source_id"] != expected_source_id:
            raise UIRefused("unexpected_source")
        coverage = packet["retrieval_coverage"]
        desc = {
            "source_id": ref["source_id"],
            "title": ref["title"],
            "official_url": ref["official_url"],
            "revision_date": ref["revision_date"],
            "sha256": ref["checksum"],
            "coverage": coverage,
        }
        if ref.get("authority_code"):
            desc["authority_code"] = ref["authority_code"]
        if ref.get("edition_label"):
            desc["edition_label"] = ref["edition_label"]
        if ref.get("applicability_warning"):
            desc["applicability_warning"] = ref["applicability_warning"]
        if ref.get("ocr_used") is True:
            desc["ocr_used"] = True
        descriptions.append(desc)
        for item in packet["evidence"]:
            distance = item.get("distance")
            if multi_source:
                if type(distance) not in (int, float) or not math.isfinite(distance):
                    raise UIRefused("invalid_retrieval_distance")
            ranked.append((distance if distance is not None else 0,
                           ref["source_id"], item["chunk_id"], ref, item))
    if multi_source:
        ranked.sort(key=lambda row: (row[0], row[1], row[2]))
        if len(scope) > 2 and len(ranked) > MAX_MULTI_SOURCE_EVIDENCE:
            ranked = ranked[:MAX_MULTI_SOURCE_EVIDENCE]
    evidence = []
    for rank, (_, sid, _, ref, item) in enumerate(ranked, 1):
        ev_entry = {
            "id": "S" + str(rank),
            # S-ID inside its own source packet; AUTO global IDs may differ.
            "source_evidence_id": item["id"],
            "chunk_id": item["chunk_id"],
            "page": item["page"],
            "content": item["content"],
            "source_id": sid,
            "source_title": ref["title"],
            "source_url": ref["official_url"] + "#page=" + str(item["page"]),
        }
        if ref.get("authority_code"):
            ev_entry["authority_code"] = ref["authority_code"]
        if ref.get("edition_label"):
            ev_entry["edition_label"] = ref["edition_label"]
        if item.get("evidence_origin"):
            ev_entry["evidence_origin"] = item["evidence_origin"]
        evidence.append(ev_entry)
    decision = next((result for p in packets
                     if (result := qa.currentness_abstention(p)) is not None), None)
    total = sum(d["coverage"]["indexed_chunks"] for d in descriptions)
    retrieved = sum(d["coverage"]["retrieved_unique_chunks"] for d in descriptions)
    combined_coverage = {
        "indexed_chunks": total,
        "retrieved_unique_chunks": retrieved,
        "complete_index_coverage": all(
            d["coverage"]["complete_index_coverage"] for d in descriptions),
    }
    selected = descriptions[0] if not multi_source else {
        "source_id": source_id,
        "title": scope_title,
        "official_url": "",
        "revision_date": "NOT_VERIFIED",
        "sha256": "",
    }
    return {
        "request_id": secrets.token_hex(8),
        "environment": "staging",
        "status": decision["status"] if decision else "EVIDENCE_ONLY_REVIEW_REQUIRED",
        "message": decision["answer"] if decision else (
            "已從核准來源取回候選原文片段，尚未評估其是否足以回答問題。"
            "請核對完整條文、其他可能相關的官方文件、版本及適用性。"
        ),
        "source": selected,  # request/feedback scope, including AUTO_APPROVED
        "sources": descriptions,  # actual approved documents, each with coverage
        "coverage": combined_coverage,
        "evidence": evidence,
        "ai_answer_generated": False,
        "production_write": False,
    }


def _approved_pdf_filename(source_id):
    if source_id in qa.ALLOWED:
        return "APP" + source_id.rsplit("APP", 1)[-1] + ".pdf"
    for item in qa.active_beta_sources_summary():
        if item["source_id"] == source_id:
            try:
                return qa.catalog.validate_pdf_filename(item.get("pdf_filename"))
            except qa.catalog.CatalogRefused:
                raise UIRefused("quote_preview_untrusted_source") from None
    raise UIRefused("quote_preview_untrusted_source")


def preview_selected_quote(data, recent_requests, pdf_dir=APPROVED_PDF_DIR):
    """User-selected quote verified by a new trusted Staging read-only query.

    Browser supplies only request_id, its global display S-ID and literal
    quote. Scope, question, source-local evidence ID, Chunk and PDF path
    are derived server-side from the previous authenticated /api/ask result.
    """
    if (not isinstance(data, dict)
            or set(data) != {"request_id", "evidence_id", "quote"}):
        raise UIRefused("invalid_quote_preview_fields")
    rid, eid, quote = data["request_id"], data["evidence_id"], data["quote"]
    if not isinstance(rid, str) or len(rid) != 16:
        raise UIRefused("invalid_quote_preview_request")
    if not isinstance(eid, str) or not eid.startswith("S"):
        raise UIRefused("invalid_quote_preview_evidence")
    if (not isinstance(quote, str) or not 16 <= len(quote) <= 1500
            or "\x00" in quote):
        raise UIRefused("invalid_quote_preview_text")
    session = recent_requests.get(rid)
    if not isinstance(session, dict):
        raise UIRefused("unknown_quote_preview_request")
    if session.get("status") != "EVIDENCE_ONLY_REVIEW_REQUIRED":
        raise UIRefused("quote_preview_not_permitted_for_abstention")
    evidence = session.get("evidence", {}).get(eid)
    if not isinstance(evidence, dict):
        raise UIRefused("unknown_quote_preview_evidence")
    sid = evidence.get("source_id")
    local_eid = evidence.get("source_evidence_id")
    if not qa.is_allowed_source(sid) or not isinstance(local_eid, str):
        raise UIRefused("quote_preview_untrusted_source")
    original_dir = Path(pdf_dir)
    if original_dir.is_symlink() or not original_dir.is_dir():
        raise UIRefused("approved_pdf_cache_unavailable")
    original = original_dir / _approved_pdf_filename(sid)
    if original.is_symlink() or not original.is_file():
        raise UIRefused("approved_pdf_copy_unavailable")
    result = kb02.build_review_preview(
        sid, session["question"], [{"evidence_id": local_eid, "quote": quote}],
        original)
    if (result.get("status") != "EXTRACTIVE_QUOTES_REVIEW_REQUIRED"
            or len(result.get("verified_quotes", [])) != 1
            or result.get("semantic_answer_support") != "NOT_EVALUATED"
            or result.get("ai_answer_generated") is not False
            or result.get("production_write") is not False):
        raise UIRefused("quote_preview_not_verified")
    proof = result["verified_quotes"][0]
    if (proof.get("source_id") != sid
            or proof.get("evidence_id") != local_eid
            or proof.get("chunk_id") != evidence.get("chunk_id")
            or proof.get("physical_page") != evidence.get("page")):
        raise UIRefused("quote_preview_chunk_identity_changed")
    return {
        "schema_version": "kb03-private-quote-preview-v1",
        "status": "EXTRACTIVE_QUOTES_REVIEW_REQUIRED",
        "display_evidence_id": eid,
        "source_id": proof["source_id"],
        "chunk_id": proof["chunk_id"],
        "physical_page": proof["physical_page"],
        "source_sha256": proof["source_sha256"],
        "source_url": proof["source_url"],
        "quote": proof["quote"],
        "message": result["message"],
        "semantic_answer_support": "NOT_EVALUATED",
        "current_legal_applicability": "NOT_VERIFIED",
        "review_required": True,
        "ai_answer_generated": False,
        "production_write": False,
    }


def append_feedback(data, path=FEEDBACK_PATH):
    """Append feedback only to an owner-private Staging file (never Drive/DB)."""
    parent = path.parent
    if parent.is_symlink():
        raise UIRefused("feedback_directory_symlink")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = parent.stat()
    if (not stat.S_ISDIR(folder.st_mode)
            or folder.st_uid != os.geteuid()
            or stat.S_IMODE(folder.st_mode) & 0o077):
        raise UIRefused("feedback_directory_not_private")
    flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        file_stat = os.fstat(fd)
        if (not stat.S_ISREG(file_stat.st_mode)
                or file_stat.st_uid != os.geteuid()
                or stat.S_IMODE(file_stat.st_mode) & 0o077):
            raise UIRefused("feedback_file_not_private")
        line = (json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        os.write(fd, line)
    finally:
        os.close(fd)


class PrivateBetaHandler(BaseHTTPRequestHandler):
    server_version = "JasonOSPrivateBeta/0.1"
    sys_version = ""

    def log_message(self, fmt, *args):
        # No access logs: queries and session tokens must not leak to journals.
        pass

    def respond(self, code, payload, content_type="application/json; charset=utf-8",
                nonce=None, attachment=None):
        body = (payload if isinstance(payload, bytes)
                else json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, private")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        if attachment:
            self.send_header("Content-Disposition", 'attachment; filename="' + attachment + '"')
        if nonce:
            policy = ("default-src 'none'; base-uri 'none'; form-action 'none'; "
                      "frame-ancestors 'none'; connect-src 'self'; "
                      "style-src 'nonce-" + nonce + "'; "
                      "script-src 'nonce-" + nonce + "'")
            self.send_header("Content-Security-Policy", policy)
        self.end_headers()
        self.wfile.write(body)

    def allowed_host(self):
        port = self.server.server_address[1]
        return self.headers.get("Host") in (
            "127.0.0.1:" + str(port), "localhost:" + str(port)
        )

    def allowed_origin(self):
        port = self.server.server_address[1]
        return self.headers.get("Origin") in (
            "http://127.0.0.1:" + str(port),
            "http://localhost:" + str(port),
        )

    def authenticated(self):
        token = self.headers.get("X-Jason-OS-Beta-Token", "")
        return hmac.compare_digest(token, self.server.ui_token)

    def do_GET(self):
        if not self.allowed_host():
            return self.respond(403, {"error": "invalid_local_host"})
        if self.path != "/":
            return self.respond(404, {"error": "not_found"})
        nonce = secrets.token_urlsafe(24)
        try:
            html = render_ui_html(nonce)
        except (OSError, qa.BetaRefused, UIRefused):
            return self.respond(503, {"error": "staging_backend_unavailable"})
        self.respond(200, html.encode("utf-8"), "text/html; charset=utf-8", nonce)

    def read_data(self):
        if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
            raise UIRefused("json_required")
        raw_length = self.headers.get("Content-Length")
        if not raw_length or not raw_length.isascii() or not raw_length.isdigit():
            raise UIRefused("content_length_required")
        length = int(raw_length)
        if not 1 <= length <= MAX_REQUEST_BYTES:
            raise UIRefused("request_too_large")
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeError, ValueError):
            raise UIRefused("invalid_json") from None
        if not isinstance(data, dict):
            raise UIRefused("invalid_json_object")
        return data

    def do_POST(self):
        if not self.allowed_host() or not self.allowed_origin():
            return self.respond(403, {"error": "local_origin_required"})
        if self.path not in ("/api/ask", "/api/quote-preview", "/api/feedback",
                             "/api/test-pack", "/api/test-pack/download"):
            return self.respond(404, {"error": "not_found"})
        if not self.authenticated():
            return self.respond(401, {"error": "session_token_required"})
        try:
            data = self.read_data()
            if self.path == "/api/ask":
                result = ask_evidence(data)
                # A request ID is an in-memory reference, not a stored raw question.
                self.server.recent_requests[result["request_id"]] = {
                    "scope": result["source"]["source_id"],
                    "question": data["question"].strip(),
                    "status": result["status"],
                    "evidence": {
                        ev["id"]: {
                            "source_id": ev["source_id"],
                            "source_evidence_id": ev["source_evidence_id"],
                            "chunk_id": ev["chunk_id"],
                            "page": ev["page"],
                        } for ev in result["evidence"]
                    },
                }
                if len(self.server.recent_requests) > 64:
                    self.server.recent_requests.pop(next(iter(self.server.recent_requests)))
                return self.respond(200, result)
            if self.path == "/api/quote-preview":
                return self.respond(200, preview_selected_quote(
                    data, self.server.recent_requests, self.server.pdf_dir))
            if self.path in ("/api/test-pack", "/api/test-pack/download"):
                download = self.path == "/api/test-pack/download"
                result = reviewed_test_pack(
                    data, self.server.recent_requests, self.server.test_pack_path,
                    self.server.pdf_dir, download=download)
                if download:
                    return self.respond(200, result, "application/octet-stream",
                                        attachment=TEST_PACK_FILENAME)
                return self.respond(200, result)
            if set(data) != {"request_id", "source", "type", "comment"}:
                raise UIRefused("invalid_feedback_fields")
            rid = data["request_id"]
            source = data["source"]
            kind = data["type"]
            comment = data["comment"]
            if (not isinstance(rid, str)
                    or self.server.recent_requests.get(rid, {}).get("scope") != source
                    or kind not in FEEDBACK_TYPES
                    or not isinstance(comment, str)
                    or not 5 <= len(comment.strip()) <= MAX_FEEDBACK_CHARS):
                raise UIRefused("invalid_feedback")
            record = {
                "schema_version": "private-beta-feedback-v0.1",
                "environment": "staging",
                "created_at_utc": datetime.datetime.now(
                    datetime.timezone.utc).isoformat(),
                "request_id": rid,
                "source_id": source,
                "type": kind,
                "comment": comment.strip(),
                "status": "NEW",
            }
            append_feedback(record, self.server.feedback_path)
            return self.respond(201, {"saved": True, "request_id": rid})
        except (UIRefused, qa.BetaRefused, kb02.ExtractiveRefused, CitationRefused) as exc:
            # Only stable safe reason codes. No backend exception details.
            return self.respond(400, {"error": str(exc)})
        except (OSError, RuntimeError, KeyError, TypeError):
            return self.respond(503, {"error": "staging_backend_unavailable"})


def build_server(port, token=None, feedback_path=FEEDBACK_PATH, pdf_dir=APPROVED_PDF_DIR,
                 test_pack_path=None):
    if type(port) is not int or not 0 <= port <= 65535:
        raise UIRefused("invalid_port")
    server = HTTPServer((HOST, port), PrivateBetaHandler)
    server.ui_token = token or secrets.token_urlsafe(32)
    server.recent_requests = {}
    server.feedback_path = feedback_path
    server.pdf_dir = pdf_dir
    server.test_pack_path = test_pack_path
    return server


def main():
    parser = argparse.ArgumentParser(description="Local-only Private Beta Staging UI")
    parser.add_argument("--serve", action="store_true", help="explicit local-only start")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--test-pack", type=Path, default=None,
                        help="explicit optional path to the pinned historical TEST-only pack")
    args = parser.parse_args()
    if not args.serve or not 1024 <= args.port <= 65535:
        parser.error("--serve and an unprivileged TCP port are required")
    # Reuse the existing clean checkout, Staging DB and safety gates.
    qa.check_checkout()
    if not PAGE_PATH.is_file():
        raise SystemExit("PRIVATE_BETA_REFUSED: missing_ui_template")
    server = build_server(args.port, test_pack_path=args.test_pack)
    print("PRIVATE BETA — STAGING / LOCAL ONLY", flush=True)
    print("Open through SSH forwarding: http://127.0.0.1:" + str(args.port), flush=True)
    print("Session token (copy into browser, never share):", server.ui_token, flush=True)
    print("AI generation DISABLED; only local feedback JSONL is writable.", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
