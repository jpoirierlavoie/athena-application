# Pallas Athena — core principles and specifications

Single-user Québec civil-litigation practice manager handling **highly privileged legal data** (*secret professionnel*, *Barreau du Québec*). `athena/` holds two App Engine Standard services (no system libraries; worker-local memory): `default` (`main:app`: web app, DavX5 CardDAV/CalDAV, MCP connector, cron, Cloud Tasks) and client « portail » (`client.wsgi:app`). Flask, Firestore, Firebase Storage, Jinja/HTMX/Alpine, precompiled Tailwind; no SPA, no deploy-time build — save checked-hash Python bytecode compiled by Cloud Build after tests pass. **Pushing to `main` runs all tests, then deploys to production.**

Sources of truth: `models/*`, `services/*`, `mcp/disclosure.py`, `mcp/output_schemas.py`, `utils/deadlines.py`, [LITIGATION.md](LITIGATION.md), [ACCOUNTING.md](ACCOUNTING.md), [SECURITY.md](SECURITY.md), [DEPLOYMENT.md](DEPLOYMENT.md), [OBSERVABILITY.md](OBSERVABILITY.md), [athena/GABARITS_PLACEHOLDERS.md](athena/GABARITS_PLACEHOLDERS.md) (`/gabarits/aide`). **`AGENTS.md`, `CLAUDE.md`, and `GEMINI.md` must stay byte-identical and under 18 KB** (`test_deployment_inventory.py`).

**The claude.ai « Athena » connector acts on PRODUCTION: never use it to test changes** (invoice numbers and register entries are permanent).

## Foundational pillars & design principles

### 1. Privileged data & professional secrecy (*secret professionnel*)
All records/files are confidential client material. Enforce single-user authority (`AUTHORIZED_USER_EMAIL` + MFA), strict trust boundaries (portal quarantine, scoped MCP), and zero PII in logs/traces.
- **The lawyer decides.** Machine judgments (compliance, categories/analyses) are `présumé`; name matches and délais are proposals. Only the lawyer confirms in the web UI; automated paths never confirm, overwrite, or lower confirmed choices.
- **Records are permanent.** Replaced note text moves to `revisions` in-transaction; budget versions, analyses, template versions, and `audit_events` are write-once. Referenced contacts/dossiers refuse deletion; hard deletes append one `audit_events` row post-commit. Sequences come transactionally from `counters/{scope}`, never reused.

### 2. Minimal, linear engineering (strict YAGNI)
Keep App Engine lean: stdlib first, minimal exact-pinned pure-Python packages; server-side Jinja/HTMX/Alpine fragments with precompiled Tailwind; flat Firestore with bounded, composite-indexed queries.
- **Less code, boring linear flow.** Solve today's stated problem with the smallest direct change. Prefer deleting or simplifying code over adding wrappers, flags, base classes, caching, or speculative hooks. Write flat, linear code; avoid clever one-liners, metaprogramming, and non-linear regexes (CWE-1333).
- **One door per rule; one source per list.** Validation/writes live in `models/` (`_sanitize_data` top-level, `_normalize` nested; callers never set identity/stamps/provenance/payment state). `services/` orchestrate without rules; `utils/` math imports neither Flask nor `models/`. Web, DAV, MCP, cron share one door and derived authorities (`invoice.balance_of`, `dossier.derive_prescription`, `template_fields.selected_address`). Derive lists, enums, counts, and fan-outs from one test-pinned source; never restate inventories in prose (save the data-model map). Compare keys with `==`/dict lookup, never `startswith`. Declare exceptions (keyed IDs, migration bypasses) in concise module docstrings.
- **Comment & docstring restraint.** Write comments/docstrings *only* for non-obvious legal, accounting, security, or RFC « why » invariants, silent traps, and concise 1–3 line module schemas/contracts. Never narrate obvious code, and **never record dates, phase/lot labels, or bug-fix diaries** in code, tests, or living docs (git history holds history).
- **Behavioral verification over prose scraping.** Test end-to-end through real routes, models, and templates on `_fake_firestore.py`. Pin generated operational tables or AST security boundaries where drift is silent, never narrative prose in docs or exact wording inside `.__doc__`.

### 3. Secure, reliable & fault-tolerant (fail-closed)
Commit multi-record writes atomically; guard edits with `etag` compare-and-set.
- **A failed read never passes for absence.** Decisions/writes/refusals use `*_strict` readers that raise; fail-open readers serve display only. Reject blank ids and invalid ids (`document.is_addressable_id`). Truncated reads raise on totals/decisions; deletion sweeps prove completeness first. DAV returns `503` + `Retry-After` (or `500` on failed CTag)—never `404`, short listings, or false `412`.
- **Merge by presence; grow additively.** Absent keys keep stored values; present empty keys erase them. Parsers omit unreceived keys; normalizers add no unsent keys. Migrate missing fields on read (`_migrate_*`) and purge on save; judge only written fields so legacy rows never lock.
- **Honest outcomes.** Refuse rather than degrade, round, default unresolvable refs, or resolve contradictions by precedence; batches are all-or-nothing. Refuse inputs `security.sanitize` alters; validate exact stored strings (incl. CRLF) in French; disabled buttons are no guard. Post-commit side effects never raise (log ids, report incomplete). Re-read uncertain commits to settle them.

### 4. Mobile-first, Material-inspired UI/UX
Clean Material clarity: 375 px mobile first, scaling at `md`/`lg` with clear surface hierarchy, ≥44 px targets, accessible contrast, and immediate HTMX feedback (Rules 8–10).

## Development commands

```bash
# LIVE DATA: local runs use production Firestore (ADC) unless FIRESTORE_EMULATOR_HOST
# points at a RUNNING emulator (a dead port hangs every page).
cp .env.example .env    # repo root; fill it in (DEPLOYMENT.md §4)
pip install -r athena/requirements.txt
pip install -r athena/requirements-dev.txt
cd athena
python -m scripts.check_config
flask --app main run --debug    # no app.py: --app main is required
python -m pytest tests/ -q
```

- `scripts/provision.py` audits GCP read-only (`python -m scripts.provision --project <id>`).
- Re-lock `athena/requirements.in` from `athena/` with the `uv` command heading `requirements.txt`, never by hand (Linux-only).
- Cloud Build skips indexes/rules: from repo root run `firebase deploy --only firestore:indexes --project athena-pallas` (or `firestore:rules,storage`).

## Change Impact Assessment

These subsystems fail SILENTLY in production/mobile. State per item whether touched and what verified it; record touched numbers in the French commit `Impact` paragraph.

1. **MCP connector** (`mcp/`, `templates/mcp/`). *Touches:* `auth.py`, `security.py`, `config.py`, OAuth collections, reached models/services, payload shapes. *Verify:* capabilities live only in `mcp/disclosure.py` (update `templates/mcp/consent.html` for new reads); writes use `write_support.run_write` returning WRITTEN row; `output_schemas.py` moves with payloads/fixtures (`required` never adds keys to shipped write outputs); never widen shipped tool matches/defaults in place; run `exporter_plugin_athena --check` (`plugin/athena/README.md`); revoke → deploy → re-consent on consent text changes (`DEPLOYMENT.md` §11).
2. **DavX5 sync** (`dav/`, serializers/parsers, `services/dossier_dav.py`). *Touches:* serializers, parsers, read fields, CTag sites, layout, writes to DAV-exposed records. *Verify:* RFC 5545 iCal (`UID`, `DTSTAMP`, `CREATED`) & RFC 6350 vCard (`UID`, `REV`); round-trip PUT stripping served metadata; `bump_ctag(dav.sync.collection_for(dossier_id))` (`"parties"` for contacts) at every write site (in-batch when batched); tombstones on removal; `relocate_resource` on moves. **Verify via `curl` (`DEPLOYMENT.md` §16), then on device.**
3. **Template generation / docx fill** (`utils/*docx*`, `utils/template_fields.py`, `services/gabarit*.py`). *Verify:* substitute in document/header/footer XML and copy other zip entries byte-identical (no `docxtpl`/`python-docx` round-trip); fill split runs; `resolve_values` matches `athena/GABARITS_PLACEHOLDERS.md`. **Open `.docx` in Word by hand.**
4. **Observability & logging** (`utils/logging_setup.py`, `utils/tracing_setup.py`). *Touches:* log lines, spans, user-data paths. *Verify:* metric/alert events use typed `log_*` helpers in `OBSERVABILITY.md`; structured fields in `jsonPayload`; single handler only; zero PII logged.
5. **Security & edge defense** (`security.py`, `main.py` `before_request`, `client/security.py`, `.yaml`, Cloudflare/GCP). *Touches:* headers/CSP, CSRF, rate limits, caps, allowlists, secrets/settings, special prefixes. *Verify:* Security Rules; App Check and origin check fail OPEN if unconfigured—check `scripts.check_config` and Paramètres → Configuration.
6. **Frontend asset pipeline** (`static/vendor/`, `static/src/app.input.css`, `static/sw.js`, base templates, Early Hints in `security.py`). *Touches:* Tailwind classes in templates/routes/models, vendored assets, base scripts. *Verify:* **missing CSS classes silently fail to apply**—reuse compiled classes or follow [DEPLOYMENT.md](DEPLOYMENT.md) §15 « Frontend assets » and its fan-out; never edit vendored files in place (1-yr cache); keep footer order (`App Check boot → page scripts → htmx → Alpine`).
7. **Firestore indexes & query invariants** (`firestore.indexes.json`, model queries). *Touches:* `where` + `order_by`, filter/sort fields, cursor pagination, `COUNT`/`SUM`/`AVG`. *Verify:* composite indexes **deploy before/with code** (`_fake_firestore.py` ignores indexes); exact direction matching; `SUM`/`AVG` indexes trail aggregated fields alphabetically matching last sort direction; bounded pages (`pagination.py`) or capped groups.

**Dependency bumps are a silent trigger** for items 1–7. Re-run matching checks before landing.

## Architecture Rules

Code comments cite these numbers: keep them.

1. **Single user.** One `AUTHORIZED_USER_EMAIL`: no tenancy/roles. Non-public main routes declare their guard (`@login_required` + phone MFA + stateless cookie expiring after `SESSION_LIFETIME_HOURS`, DAV Basic auth, MCP bearer, or App Engine cron/queue header). Only fresh, unrevoked ID tokens open sessions (never `portail` claims). Rotating `flask-secret-key` ends all sessions.
2. **Firestore is flat.** Top-level collections linked by id (`dossier_id`), never under `users/{uid}`; subcollections hold only parent-owned records (line items, steps, revisions, tombstones). Main Storage paths live under `users/{uid}/` or `staging/{uid}/` (portal quarantine keys by invitation).
3. **French for the user.** Lawyer-facing UI/refusals are French (`fr`/`en` applies only to the client portal, outbound client emails, and client Teams invites). Write new code/comments/docstrings in English; existing French modules (`client/`, Réception, French-named files) keep French. Québec legal terms stay French.
4. **Money in integer cents.** `15000` is 150,00 $, never float; `Decimal` only for intermediates, rounded `ROUND_HALF_UP` to the cent. Parse/format via `utils/format_fr`.
5. **UTC instants, Montréal days.** Store instants tz-aware UTC and display via `to_mtl`; date-only values sit at UTC midnight (never pass to `to_mtl`). Derive « today »/lateness solely from `utils/deadlines` (`today_mtl`, `is_past_due`, `days_until`; `today_utc` only for invoice-date bounds); tests freeze `today_mtl` with fixed deadlines.
6. **UUIDv4 ids.** Server-minted, never reused; caller ids discarded. Keyed ids are exceptions declared in module docstrings; concurrent creations use `create()`, never `set()`.
7. **`created_at`, `updated_at`, `etag` (+ provenance).** Carried by editable records; writes regenerate `etag` and `*_via` stamps (`models/provenance.py`). `expected_etag` commits transactionally (`models/concurrency.py`); pass target state, never toggles. Bookkeeping (`counters`, `dav_sync`) and append-only records (`audit_events`, versions, revisions, credentials) omit `etag`.
8. **HTMX first.** Return a fragment if `routes/_helpers.is_htmx()`, full page otherwise. HTMX swaps 2xx only: refusals render 200 or redirect with `?erreur=`; external filter-dependent elements update via `hx-swap-oob`.
9. **Mobile-first & responsive desktop UX.** 375 px first, enhancing at `md`/`lg`. Targets ≥44 px; zero horizontal overflow; stack forms on mobile, calm grids on desktop; pair HTMX actions with loading indicators/toasts; `env(safe-area-inset-bottom)` on mobile bottom nav.
10. **Material-inspired visual language & theming.** `bg-canvas` (`#FAFAFA`) ground, `bg-white` surfaces, `gray-900` text, `indigo-600` accent; `Noto Sans` for UI, `Noto Serif` for reading surfaces (`.note-content`, PDFs). Dark mode remaps `--color-*` tokens in `app.input.css` under `<html data-theme>` (`utils/theme.py`, screen-only; portal/print/emails/exports stay light). Use palette utilities only—never literal colors, `dark:` only where remap cannot apply. Render icons via `ms()` (`utils/icons.MATERIAL_ICONS`) with `aria-label`/`title` on icon-only controls; new icons regenerate the subset (`utils/fonts/README.md`).
11. **DAV-ready records.** Parties, hearings, tasks, and notes carry a vCard/iCal UID (`vcard_uid`, `vevent_uid`, `vtodo_uid`, `vjournal_uid`) minted at creation (or preserved on DAV PUT) and never altered.

## Security & Domain Specifications

See **[SECURITY.md](SECURITY.md)**, **[ACCOUNTING.md](ACCOUNTING.md)**, **[LITIGATION.md](LITIGATION.md)**, and **[DEPLOYMENT.md](DEPLOYMENT.md)**.

- **Security posture:** Cloudflare (`Gateway` Access gates `default` save MCP/TWA/legal; `DEPLOYMENT.md` §7), App Engine firewall (Cloudflare + `0.1.0.2/32`), `X-Origin-Auth`, and `*.appspot.com` rejection (`CF-Connecting-IP` keys rate limits). Browser writes carry CSRF tokens; never place browser routes on CSRF-exempt blueprints. CSP uses `<script nonce="{{ csp_nonce }}">` (no inline `on*`, vendored assets, `no-store` responses). Load secrets via `config.py`/`client/config.py`, compare with `hmac.compare_digest`, pass redirects through `security.safe_internal_redirect`, check conference URIs (`is_safe_conference_uri`), show French errors by type. Storage uses `utils/storage_identity` (browser → GCS resumable uploads, 15-min signed URLs; deny-all rules). `begin_upload`'s write-only `upload_url` is the sole capability any tool output may carry; logs/traces carry IDs, codes, field names, and counts only (`sanitize_log_value`).
- **Data model:** *Cases:* `parties` (`/pieces_identite`), `dossiers`, `folders`, `documents` (`/analyses`), `notes` (`/revisions`), `tasks`, `hearings`, `meeting_transcripts`, `protocols` (`/steps`). *Billing:* `timeentries`, `expenses`, `invoices` (`/lineitems`), `budgets`. *Accounting:* `trust_accounts`, `trust_transactions`, `trust_reconciliations`, `admin_accounts`, `admin_transactions`, `admin_reconciliations`. *Templates:* `doc_templates` (`/versions`). *System:* `settings` (`cabinet`, `integrations`), `counters`, `audit_events`, `dav_sync` (`/tombstones`), `oauth_clients`, `oauth_codes`, `oauth_tokens`, `mcp_idempotency`, `mcp_upload_tickets`, `courrier_messages`, `onedrive_miroir`, `supernote_miroir`. Portal DB `portail` holds `invitations`.
- **Subsystems:**
  - *Billing, accounting & litigation:* [ACCOUNTING.md](ACCOUNTING.md) and [LITIGATION.md](LITIGATION.md).
  - *DAV & MCP:* `/dav/` serves `addressbook/`, `general/`, `dossier-{id}/` (`ACTIVE_DOSSIER_STATUSES`, `dossier_dav.run_status_transition`). `/mcp` runs stateless JSON-RPC behind PKCE OAuth (`athena:read`/`athena:write`); revoke via `scripts.revoke_mcp_tokens`.
  - *Portal, Bookings & Outlook:* `athena/client/` imports no main modules, reads only `portail` DB, and quarantines uploads until « Verser » in Réception. Crons import Bookings (`confirmation="à_confirmer"`) via `rendez_vous.py` and mirror confirmed hearings one-way to Outlook.
  - *Documents, gabarits & SharePoint mirror:* `folder.DEFAULT_TREE` (4 roots/18 folders) resolves by `system_role`. `miroir_onedrive` mirrors ≤200 MB blobs incrementally across 3 read-only SharePoint libraries (`Dossiers`: `Actifs`/`Archives/{file_number}`, `Bibliothèque`: `Gabarits`/`Modèles`, `Cabinet`: `Comptabilité/`), excluding identity proofs and draft reconciliations. Gabarits (`athena/GABARITS_PLACEHOLDERS.md`) version append-only; notes use `markdown_to_safe_html`; one « actif » `instance` protocol and one undated `is_analyse` note per dossier.

## Adding a feature

- Document new collections in model docstrings (plus DAV UID if DavX5-synced) and add to the data-model map.
- Extend existing models: writers return `(doc, errors)` in French; pair `get_X_strict` with fail-open `get_X`.
- Connector-writable edit forms carry `{{ etag_field(record) }}`, `{{ conflict_banner(conflict) }}`, and route via `routes/edit_conflict.py`.
- Test behavior through real routes, models, and templates on `_fake_firestore.py`; every guard proves it catches something, and every fix adds a failing-before test.
- Edit this file only for principle/spec changes—never history, counts, or inventories—and keep `AGENTS.md`, `CLAUDE.md`, and `GEMINI.md` byte-identical (`test_deployment_inventory.py`).
