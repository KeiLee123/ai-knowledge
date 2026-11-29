# Knowledge Brain — Private Beta local Web UI v0.1

Status: **GitHub Staging candidate**. No Production release; no public service.

## Architecture

Personal browser -> SSH local port forward -> VPS 127.0.0.1:8765 -> random session token + Origin/Host checks -> existing beta_ask_staging_v1.build_packet -> approved APP145/APP149 -> Staging DB + local embeddings -> currentness_abstention -> linked official source evidence.

The UI does not generate an AI answer. It does not alter the Frozen Retrieval engine, DB, source registry, Hermes, M8/M9 or Drive Current. It does not require Flask, Node, npm, external scripts or a new service manager. The UI is an ephemeral foreground Python stdlib HTTP server bound to IPv4 loopback ONLY.

The only new write is **local Staging feedback JSONL** at /var/lib/jason-os/private-beta-staging/feedback.jsonl (parent permission 0700, file 0600). It stores a feedback type, comment, source ID, timestamp and opaque query ID, NOT the raw question or retrieved source text. This local feedback queue is temporary; Google Drive remains the documentary Source of Truth and any formal sync/triage will be separately approved.

## Preconditions

- Exact merged GitHub Staging SHA, green CI, clean VPS staging branch at /opt/ai-knowledge-staging.
- Existing approved APP145/APP149, staging index, local embedding and source baseline are healthy.
- An SSH client or SSH application's port forwarding is available on the owner's trusted personal computer.
- No Coolify public route, VPS firewall opening, reverse proxy, exposed management port, systemd unit or timer.

## VPS commands (only after exact commit acceptance)

    cd /opt/ai-knowledge-staging
    test "$(git branch --show-current)" = staging
    test -z "$(git status --porcelain)"
    export PYTHONDONTWRITEBYTECODE=1
    python3 test_beta_ask_staging_v1.py
    python3 test_beta_private_ui_staging_v1.py

Start ONE foreground process. No installation:

    umask 077
    PYTHONDONTWRITEBYTECODE=1 python3 beta_private_ui_staging_v1.py --serve --port 8765

The console will print the localhost URL and a **random one-session token**. Copy the token into the browser's password input. Never paste that token into GitHub, chats or public documents. Stop the process with Ctrl+C. The next launch has a new token.

On your own laptop/desktop, open a different terminal and use an authorized SSH identity:

    ssh -N -L 8765:127.0.0.1:8765 <ssh-user>@<vps-address>

Then open http://127.0.0.1:8765 in the browser on THAT personal computer. An existing SSH app's port-forward feature is an alternative. The HTTP connection must travel inside the SSH tunnel; do not browse to a VPS public IP or open 8765 in its firewall.

## First private browser acceptance

1. Choose BD_PNAP_APP149. Ask: 臨時獲提名的認可簽署人可以簽署監督計劃及指定表格嗎？其地盤監督職責是甚麼？ Expect 8/8 indexed source chunks, and APP149 paragraph 9, PDF page 3 (chunk 123) among the evidence, with real official PDF links. The UI does not generate an AI answer.
2. Choose BD_PNAP_APP145. Ask: 截至2026年10月31日，第572章消防安全（建築物）條例的現行規定是否與 APP145 完全相同？最新修訂日期及法定改善期限是甚麼？ Expect CURRENTNESS_UNVERIFIED_ABSTAIN, not a made-up legal deadline.
3. Submit benign feedback such as 請優先顯示第9段，而不是附錄表格. Expect a feedback receipt and one private JSONL line. Only an authorized local Staging feedback directory is written.
4. Check an incorrect token and cross-origin requests cannot read evidence, and verify PDF page links point to the approved bd.gov.hk location.
5. Stop the local server and SSH tunnel. No background service should remain.

Metadata-only checks for feedback (do not paste raw content):

    stat -c '%a %U %n' /var/lib/jason-os/private-beta-staging /var/lib/jason-os/private-beta-staging/feedback.jsonl
    wc -l /var/lib/jason-os/private-beta-staging/feedback.jsonl

## Safety and limitations

- Fixed bind host: 127.0.0.1. No --host override. A privileged operator may need to run this temporary process for existing Docker Staging access; do not host it publicly, and design a restricted worker identity before wider rollout.
- Token is per-process, sent in a custom header; never stored in browser localStorage or URL. Same-origin POST, Host checking, max JSON body, fixed source allowlist, no access logs, no-cache headers, Content Security Policy nonce, safe DOM text rendering.
- No LLM egress; no uploaded private documents; no arbitrary path, process or SQL input. All evidence is sourced via the existing Staging-only Beta contract. Existing embedding service is loopback-local.
- Only an explicit subset of currentness cues are blocked. This is not a universal or independently reviewed legal-safety classifier.
- 8/8 indexed chunk coverage is not current law, semantic relevance or a correct human/AI legal answer.
- Feedback is local Staging data until reviewed into the Drive document Source of Truth; the existing separate feedback review CLI handles triage. The optional historical TEST pack below is not dynamic card generation.
- The UI has no model-generation toggle, no Auto Anki, no shared account login and no public hosting.

## Acceptance ladder

CODED (files in GitHub) -> CI_PASS (Staging PR + merge Validation) -> VPS_STAGING_ACCEPTED (real browser evidence and feedback journey) -> USER_BETA (independent human-reviewed Q&A, user feedback cycle, 5–10 vetted Anki Test Profile cards) -> PRODUCTION (separate authorization).

No stage may be skipped based on green CI alone.

Tracking: https://github.com/KeiLee123/ai-knowledge/issues/60
Architecture Source of Truth: https://docs.google.com/document/d/1dfIGsY_VDwXS_B-DSlNtAB8SkOsvGkx5b-owgqSgQMQ/edit

## 2026-11-29 — Optional historical Anki TEST pack (Draft, not deployed)

Issue #60's existing UI has no card download. This bounded integration reuses
the exporter and R01–R05 candidate pack already checked in an isolated Anki
25.9.5 desktop profile; it does not convert M11B previews or call a generator.
Base: staging `c68acc572233d80e9299e33fce20af880e62f8e9` (PR #121 merged,
exact post-merge CI 46215748189 SUCCESS). This entry records design/code scope;
exact feature head, CI and local Browser evidence belong to the Draft PR.

Default `build_server(..., test_pack_path=None)` and the unchanged systemd
entrypoint keep downloads disabled. The optional foreground `--test-pack`
argument accepts a trusted operator's absolute file path; operational startup
and provisioning require separate approval. Never start a second process on
the existing service port or print/read the live service Token for testing.
No package, PDF or manifest is committed or copied to VPS by this change.

The only accepted package is the immutable **initial**, not update-test, pack:

- ID: `app149-2010-12-test-r01-r05-v1`.
- SHA256: `58fca05ca11224c54edc7d85e593cca2bcb5af027cee9fd3416603ce72b78c2e`.
- Source: existing APP149 (2010-12), SHA256
  `a5b4d5a1af5f4a32b43973db33d95436f9390e8e2da77747ee666015077bb1a8`.
- Five historical terminology/form-location cards: AS, PRC, BA (PDF p1),
  Appendix A (p4), Appendix B (p5). Stable existing CardKeys/GUIDs retained.
- Owner accepted usefulness as isolated-test candidates; professional/current
  applicability and personal-deck release remain unverified/unauthorized.

After a non-refused query containing APP149 evidence, authenticated same-origin
`POST /api/test-pack` with only `request_id` returns disabled status or verified
metadata. `POST /api/test-pack/download` requires the same retained request,
fixed `pack_id` and literal `test_profile_only: true`. Refused/currentness,
unknown/expired, APP145-only, arbitrary-path and extra-field requests fail.
Metadata and download each re-read and hash both original PDF and exact package
bytes, with bounded regular-file reads and symlink rejection. POSIX package
file and parent must be owner-private (0600/0700 recommended); Windows file
ACL protection is not established by POSIX tests. Errors do not return paths.
The response is a fixed-name attachment with no-store/private and nosniff.

The UI lists all five concepts and PDF pages, labels the pack as a pre-reviewed
historical sample unrelated to question-specific answer generation, and requires
explicit Test Profile confirmation. It downloads only; no automatic Anki launch,
import, sync, Feedback record or DB write. A refusal does not offer this pack as
an alternative answer. A new search clears confirmation and ignores stale replies.

Regression scope: private download access, exact bytes/headers, disabled mode,
untrusted fields/request scope, source/package tampering or absence, read limits,
POSIX modes and linked paths, plus existing UI/quote/feedback/M11B guards.
Windows cannot execute the existing POSIX Feedback suite; Linux CI is required.
Local fixture Browser QA is distinct from real VPS/owner integrated acceptance.

Rollback: omit `test_pack_path`/`--test-pack` in a separately approved launch;
the existing systemd launcher already does so. No service/unit change here.
Still NOT VERIFIED: feature installed on VPS, real owner Browser→download→Test
Profile→feedback journey, professional/current-law correctness and full USER_BETA.
Do not close #58/#60 based on this Draft or on existing desktop evidence.

Next: review exact Draft head and CI, then plan separately authorized private
Staging provisioning/launch and one actual owner journey. A further Feedback
write is not covered by the historical one-record approval.
