# Private Beta 8765 Staging persistent service — design v0.1

## 2026-12-05 — Optional reviewed TEST pack startup (Draft, not deployed)

The existing deployed service and PR #122 download module are separate gates.
The 2026-11-30 bounded acceptance used clean staging `00331d7` with downloads
disabled; Q09 usefulness was owner-confirmed on 2026-12-05. Current VPS runtime
has not been rechecked for this change. The following startup wiring is a Draft
proposal based on `00331d783a724bb799e64b307f2eb2cdc56ab3e9`, not activation.

The existing root-private entrypoint now accepts the explicit boolean flag
`--enable-reviewed-test-pack`. It uses only the fixed package location:

```text
/var/lib/jason-os/private-beta-staging/test-packs/JasonOS-APP149-2010-12-TEST-ONLY.apkg
```

No argument means the existing disabled startup. The committed systemd unit
is unchanged and contains no opt-in flag. No environment-based activation,
client/operator-supplied package path, regeneration or package provisioning.
The flag is for the five historical R01-R05 candidates only, not personal-deck
release, dynamic answers or current-law advice.

Before binding or publishing a new session Token, opt-in startup reuses PR #122
`read_pinned_test_file` for the approved APP149 PDF and immutable initial pack.
Existing approved SHA pins, 1 MiB read limits, linked-path rejection and POSIX
private file/parent checks apply. Pack directory0700 and file0600 are required.
Missing/changed/unsafe artifacts refuse startup; existing Token is untouched.
Port conflicts also occur before Token publication. The HTTP handlers retain
their own checks on every metadata/download; startup verification is additional.
The Token remains root-private and is never printed by this entrypoint.

The immutable initial package remains57,562bytes, SHA256
`58fca05ca11224c54edc7d85e593cca2bcb5af027cee9fd3416603ce72b78c2e`.
The package, PDFs, manifest and registry are not included or modified here.
Reuse the existing exporter and source-backed card review; do not regenerate
the package or convert M11B's non-exportable preview to bypass release guards.

Tests extend the existing offline systemd suite with default-off/no-output,
both-artifact-before-bind, bad/missing-artifact/no-Token-rotation, port-conflict
and arbitrary-path-flag rejection cases. Fixtures use synthetic hashes/bytes,
fake Token and fake server only. Real file-mode guards remain covered by the
existing UI/launcher Linux tests. Windows mock coverage is not POSIX proof.

Next gate: fixed-head review/CI, then a separately approved operational proposal
for private artifact provisioning, reviewed startup arguments and one controlled
service restart. No installed unit/drop-in changes, merge, deployment, restart,
real Token access, Feedback write or Anki operation are part of this Draft.
Default-off rollback is the unchanged no-flag startup; any operational rollback
also requires its explicit maintenance scope. #58/#60 stay open until actual
VPS Browser-to-download-to-isolated-Test-Profile acceptance is recorded.

## Historical original MVP design

**Original design status:** GitHub feature-branch candidate only. Not installed on VPS, not merged.
**Base:** GitHub `staging` at `002a62d6d2ee12ed965eb0c14e866d3129fe34c9`.
**Scope:** Existing Knowledge Brain Private Beta on `127.0.0.1:8765` only. No Production, Frozen Retrieval, DB schema, new internet ingress, model egress or external proxy.

## Architecture and safety constraints

Windows browser -> existing SSH tunnel -> VPS `127.0.0.1:8765` -> existing Private Beta UI, approved Staging evidence/DB and root-private feedback/PDF cache.

We retain existing `beta_private_ui_staging_v1.py` and its `qa.check_checkout()` source/DB guard unchanged. A replaceable `private_beta_systemd_staging_v1.py` imports its `build_server` and serves the same HTTP handlers, but **does not call the old `main()` which prints the session token to stdout**. Instead it binds loopback port 8765 first, then atomically writes a newly generated token into `/var/lib/jason-os/private-beta-staging/session-token-8765` (root-owned, mode 0600, parent root-owned mode 0700). It refuses symlinks, public parent/file modes and wrong effective user. Existing PDF cache must be root-private; original source SHA and quote integrity continue to be verified by the existing source/citation code.

Systemd unit is stored in this GitHub repo under `deploy/systemd/jason-os-private-beta-staging.service`, later copied to `/etc/systemd/system/` with root ownership after independent Staging acceptance. Unit runs as root **only because existing Feedback and PDF files are root-owned 0700/0600 and append_feedback rejects other owners**. A dedicated unprivileged service user is a separately reviewed later migration, not part of this MVP.

- `StandardOutput=null`, `StandardError=null`; never put a token in journal, environment, process command line, URL, Git, Google Drive or chat.
- `Restart=on-failure`, `RestartSec=15`, and `StartLimitIntervalSec=0` prevent a transient not-yet-ready Staging Docker database at boot from permanently rate-locking the service. `WantedBy=multi-user.target` enables startup on reboot; actual reboot recovery must be observed separately.
- `UMask=0077`, `NoNewPrivileges=true`, `PrivateTmp=true`; no changes to original HTTP host binding, ports or SSH forwarding.
- Token rotates on each service process restart. Users must re-enter the **new private token** in the browser after restart; read it locally as root. The token file is not a long-lived user password or persistent reuse.
- A systemd service, private browser and GitHub Code are separate gates. The PR must not install/start/stop anything by itself.

## MVP Acceptance gates

1. Draft PR review and exact-head GitHub CI including `test_private_beta_systemd_staging_v1.py` offline token mode/rotation/symlink/parent-permission/atomicity and unit contract. Existing Beta UI and quote regressions must pass.
2. Owner VPS *read-only* check: current 8765 process identity, service absent, Staging pinned clean, root-private storage and approved PDFs intact. Completed for directory/port/version; a focused PID/cmdline check remains before controlled handoff.
3. Isolated worktree regression, leaving `/opt/ai-knowledge-staging`, `/opt/ai-knowledge`, Feedback and PDF cache intact.
4. Only after separately approved GitHub `staging` merge + green post-merge CI, perform guarded VPS Staging-only fast-forward and source checks. No Production promotion.
5. Owner-controlled cutover: verify PID/process path actually matches old Python foreground service; **stop old foreground 8765 first** from its own terminal, verify port released; install pinned reviewed systemd unit with `install -o root -g root -m 0644` and `systemctl daemon-reload`; `systemctl enable --now jason-os-private-beta-staging.service`.
6. Verify listener is exclusively `127.0.0.1:8765`, process is owned by systemd unit, HTTP 200 serves reading modes, no unauthorized API access, private token file owner root/mode0600 with no symlink, and `journalctl` does not contain token. Browser re-login and query 16/16, reading-mode toggle, PDF quote and feedback check; Feedback changes only if owner deliberately submits a test response.
7. Recovery: prove controlled `systemctl restart` rotates the token and remains bound to loopback; verify `systemctl is-enabled`; reboot test only under a separate maintenance window. Do not claim reboot durability until observed.
8. Rollback if unsafe/unavailable: `systemctl disable --now jason-os-private-beta-staging.service`, inspect port release, restore the previously verified foreground command with a fresh token, leave Production unchanged. Preserve feedback/PDF data, never reset the Git repo or expose public ports.

## Cautions

- Installing new service while existing Python foreground PID listens on 8765 will fail due to port conflict. Do not use `kill -9` or indiscriminately terminate Python processes.
- The unit discards application stdout/stderr to keep sensitive query/token data out of journald; `systemctl status` still provides service lifecycle/exit state. Avoid copying raw shell command traces containing token into GitHub/Drive/chat.
- A normal server restart rotates the session token, and any old open browser may require reauthentication.
- Source version/current legal applicability remain unverified; this operational service does not improve semantic ranking or close Issue #97 / KB03 Gate 2.
- VPS Production HEAD `daacbb4557e17790fdef18e492d5b83f4fcf7a23` previously differed from GitHub `main` `2a1aad8e6b740a0b28ea1cb3e07107fb2b8e7c46`; this is a **separate read-only audit**. Do not change Production for this PR.

GitHub is code Source of Truth; Google Drive is decision/document Source of Truth.
