# Pallas Athena — Observability Event Registry

This document is the source of truth for the structured-logging event vocabulary emitted by Pallas Athena. Read alongside `AGENTS.md` / `CLAUDE.md` / `GEMINI.md`.

All structured logs go through `athena/utils/logging_setup.py`, which:

- Attaches a Cloud Logging `CloudLoggingHandler` (log name **`pallas-athena`**) in production, or a stderr stream handler locally. `CloudLoggingHandler` (not the deprecated `AppEngineHandler`, whose `emit` str-formats every record and drops `json_fields`) routes each record's `json_fields` into the LogEntry **`jsonPayload`** — so the event vocabulary below is queryable as `jsonPayload.event`, `jsonPayload.outcome`, etc. The human-readable message lands under `jsonPayload.message`.
- Runs every record through `ContextFilter` (injects request-scoped fields) then `RedactionFilter` (drops sensitive keys; scrubs PII from `json_fields`, the formatted message — including `%`-style args, which are pre-interpolated in the filter — and rendered exception tracebacks).
- Exposes a small set of typed helpers — call those instead of `logger.info(...)` directly so log-based metrics keep working.

## Common fields (every record)

`ContextFilter` adds these to `record.json_fields` for every log emitted inside a Flask request:

| Field | Type | Source |
|---|---|---|
| `request_id` | string | `X-Request-Id` header if present, else a fresh UUID4 hex |
| `trace` | string | `projects/{FIREBASE_PROJECT_ID}/traces/{TRACE_ID}` parsed from `X-Cloud-Trace-Context` (omitted if header absent) |
| `auth_context` | `"session"` \| `"dav_basic"` \| `"mcp_bearer"` \| `"anonymous"` | derived from path + session presence (`/mcp` → `mcp_bearer`) |
| `route` | string | matched URL rule (e.g. `/dossiers/<id>/tab/<tab_name>`) — falls back to `request.path` for 404s |
| `method` | string | HTTP method |
| `is_htmx` | bool | `HX-Request` header presence |

Outside a request (cron jobs, scripts, M365 webhook handlers), call `bind_context(**fields)` to populate these manually.

## PII redaction policy

Enforced by `RedactionFilter` (CLAUDE.md, Security Rules — "Do not log PII"):

- Keys in `SENSITIVE_KEYS` are replaced with `"<redacted>"`. Matching is **exact whole-key membership** after `.lower()`, never a substring test — so `secret` is dropped while `client_secret` would not be. The full set (17): `authorization`, `cookie`, `set-cookie`, `session`, `password`, `password_hash`, `secret`, `secret_value`, `api_key`, `token`, `id_token`, `access_token`, `refresh_token`, `private_key`, `dav_password_hash`, `csrf_token`, `firebase_token`. When adding a field that could carry a credential, add its EXACT key here — a resemblance buys nothing.
- Free-text matches are scrubbed: emails → `<email>`, phone numbers → `<phone>`, Canadian postal codes → `<postal>`. The scrub covers:
  - every string inside `record.json_fields` (recursively) and dict messages;
  - the **formatted message** — records carrying `%`-style `args` are pre-interpolated inside the filter (`record.getMessage()`), scrubbed, and their `args` cleared, so `logger.warning("... %s", value)` call sites cannot leak the arg values; plain string messages without args are scrubbed too;
  - **exception tracebacks** — when `exc_info` is set, the filter pre-renders the traceback, scrubs it line by line, caches the result in `record.exc_text`, and clears `exc_info`, so both the Cloud Logging handler and the stderr handler emit only the redacted text. Trade-off: Cloud Error Reporting groups errors by stack trace, so scrubbing PII embedded in exception messages may split or merge some error groups — accepted versus shipping PII.
- Control characters (C0 + DEL + C1, plus U+2028/U+2029 line separators) are escaped to visible sequences (`\n` → `\\n`, others → `\\xNN`/`\\uNNNN`) in messages and json_fields, so user-controlled values cannot forge log entries on plain-text handlers (CWE-117). Neutralization runs **after** the PII pass — the phone/postal regexes need `\s` to match raw control whitespace. Tracebacks are split on `\n` only (not `splitlines()`, whose extra boundary characters would re-emerge as real newlines) and escaped per line — inter-frame newlines survive. Call sites that interpolate user-controlled values (URL path segments, request fields) into log messages should additionally wrap them in `sanitize_log_value(...)` — that cuts the taint where static analyzers (CodeQL) can see it.
- The **request URL** that Cloud Logging attaches to every entry logged inside a request (`httpRequest.requestUrl`, copied from `flask.request.url` by the library's own `CloudLoggingFilter`, which runs first) loses its query string and fragment; the path stays. A query is free text — a search (`?q=Tremblay`) carries a client's name, which no regex here matches. App Engine's own request log (`appengine.googleapis.com/request_log`) still records every full URL, outside the app's reach.
- The same `CloudLoggingFilter` attaches the client's **`User-Agent` header** (`httpRequest.userAgent`) to every entry logged inside a request, **unscrubbed**: it is client-chosen text, and nothing here rewrites it. So an event whose own fields are ids only — `request_too_large`, `appspot_blocked` — still ships, in production, the host and path (`httpRequest.requestUrl`), that header, and `route` (the raw path when no rule matched, « Common fields »).
- Quebec court file numbers (`NNN-NN-NNNNNN-NNN`) are **preserved by default** — they are public information once filed and useful for correlation. Flip `REDACT_COURT_FILE_NUMBERS = True` in `logging_setup.py` to redact them.
- String values longer than 2048 characters are replaced with `"<truncated, N chars>"` (applied per line for tracebacks, so one oversized frame never swallows the whole stack).

To extend redaction: add the key to `SENSITIVE_KEYS` (a module-level set) — no other change needed.

## Third-party loggers

Library logs (`pypdf`, `google-auth`, OpenTelemetry, GCS) propagate to the root handler and pass through `RedactionFilter` (at `WARNING+` in prod, no `jsonPayload.event`). Exceptions: `utils/pdf_text.py` installs `FONTTOOLS_NOTICE_FILTER` on `pypdf._cmap` to drop noisy Type1C `/ToUnicode` notices (`test_pdf_text.py`), and `utils/logging_setup.py` installs `GCS_OBJECT_NAME_FILTER` on `google.cloud.storage.blob` so ranged-download warnings retain the byte count while withholding bucket and object/file names (`test_logging_setup.py`). OpenTelemetry header warnings on `opentelemetry.trace.propagation.tracecontext` log fixed text only, whereas malformed `tracestate` warnings on `opentelemetry.trace.span` echo up to 8192 chars (scrubbed for emails/phones/postal codes, not names).

## Event taxonomy

Each helper emits through a dedicated logger so log-based metrics can filter by `logName`.

### `log_auth_event(event, outcome, *, reason=None, **extra)` — logger `pallas.auth`

| `event` | Default severity (success / failure) | Notes |
|---|---|---|
| `login` | INFO / WARNING | Firebase Auth session establishment |
| `logout` | INFO / WARNING | Session cleared |
| `mfa_challenge` | INFO / WARNING | Phone MFA prompt presented |
| `mfa_success` | INFO / WARNING | Second factor verified |
| `auth_failure` | WARNING (always) | Token verification, unauthorized email, etc. |
| `appcheck_failure` | WARNING (always) | App Check verification failed on HTMX request |
| `rate_limit_hit` | WARNING (always) | `flask-limiter` rejected the request |
| `password_changed` | INFO / WARNING | « Paramètres → Sécurité ». **Reported by the BROWSER**, not observed by the server: `firebase-admin` 7.7.0 has no MFA surface at all — not enrol, not unenrol, not even a count — so without this line the server would learn nothing of a password or second-factor change. Posted to `/parametres/securite/journal` (204, fire-and-forget, its own `30 per hour` bucket). The event vocabulary there is **closed**: an unknown name is a 400 and logs nothing |
| `mfa_enrolled` | INFO / WARNING | A second factor was added. Changing a number is **additive** — enrol the new one, confirm two, then remove the old — so this fires before `mfa_unenrolled` in a number change, never instead of it |
| `mfa_unenrolled` | INFO / WARNING | A factor was removed. Carries `factor_count_client`, clamped 0–10 and named `_client` on purpose: the provenance stays honest, because the server cannot verify it |
| `mfa_unenroll_failed_zero_factors` | WARNING (always) | The refusal that matters. Removing the LAST factor is an unrecoverable lockout — with `REQUIRE_MFA=true` the app refuses every session while `/parametres/securite` sits behind `@login_required`, so the application cannot repair its own lock. The guard lives in the JS FUNCTION, never in a `:disabled` attribute, which DevTools re-enables |
| `mfa_enroll_failed` | WARNING (always) | Enrolling a SECOND phone factor failed — either the SMS could not be sent or the assertion was refused. Fields: `error_code_client`, the Firebase code **as the browser saw it**, bounded by FORM (`^auth/[a-z0-9-]{1,48}$`) rather than by a closed list: the codes move with the SDK, and a closed list would silence exactly the unexpected code one wants to learn. Added 2026-09-13, after an enrolment failed with a code outside the page's 20-entry table and left **no trace anywhere** — the route was called on successes only, the catch discarded `err.code`, and the browser console was drowned in extension noise. That matters here more than elsewhere: this is the page whose mishandling can leave a zero-factor account |
| `reauth_failed` | WARNING (always) | Re-authentication before a privileged change (password, factor) did not succeed. Fields: `reason` from the closed allowlist — never the submitted value |

`reason` should be a short machine-stable string (`"token_invalid"`, `"mfa_missing"`, `"unauthorized_email"`, `"rate_limit_exceeded"`) — never an email or token.

### `log_dossier_event(event, dossier_id, *, level=logging.INFO, **extra)` — logger `pallas.dossier`

All emitted at INFO, except `dossier_dav_visibility_incomplete` (ERROR via `level`).

| `event` | Notes |
|---|---|
| `created` | Dossier created |
| `updated` | General metadata updated |
| `archived` | Dossier moved to `archivé` |
| `viewed` | Explicitly logged detail read |
| `deleted` | Empty dossier deleted from web (`routes/dossiers.dossier_delete` after `models/dossier.delete_dossier`); records `folders_deleted` and writes an `audit_events` row (`entity_type="dossier"`) |
| `court_file_parsed` | AJAX endpoint `/dossiers/parse-court-file` invoked |
| `budget_saved` | New append-only budget version committed (`budget_id`, `version`, `line_count`, optional `via: "mcp"`; never amounts); unchanged content emits nothing |
| `budget_version_conflict` | Save refused because `base_version` is stale (`counters/budget-{dossier_id}` moved); fields: `base_version`, `current_version` (optional `via`) |
| `budget_exported` | Budget CSV/PDF exported (`budget_id`, `version`, `variant` ∈ `{"estimation", "suivi"}`) |
| `phase_reclassified` | Time entry or expense litigation phase changed (`entity_type`, `entity_id`, `from_sous_phase`, `to_sous_phase`, `invoiced: bool`; optional `via: "mcp"`, `reason` on refused cross-phase move) |
| `system_folder_adopted` | System folder stamped with `system_role` (`folder_id`, `role`, `legacy_candidates`) |
| `default_folder_tree_created` | Default folder tree ensured (`models/folder.ensure_default_tree` / `POST /dossiers/<id>/arborescence`); `created`, `adopted`, `relocated`, `reused`, `present` counts |
| `default_folder_tree_incomplete` | Default folder tree could not be completed (`reason` ∈ `refused` \| `blocked` \| `unexpected`) |
| `system_folder_relocated` | Existing system folder moved to its canonical parent (`folder_id`, `role`) |
| `dossier_status_changed` | Case status changed (`services/dossier_dav.run_status_transition`): `from_status`, `to_status`, `dav_direction` (`drain`\|`restore`\|`none`), `dav_complete: bool`, `via` (`web`\|`mcp`) |
| `dossier_dav_visibility_incomplete` | **ERROR.** Incomplete DavX5 collection drain/restore after status transition; `direction`, `deleted` / `missing` / `failed`, `ctag_bumped`, `via` |
| `dossier_dav_resynced` | Manual DavX5 visibility resync (`POST /dossiers/<id>/dav/resync`); `dav_direction`, `dav_resources`, `dav_complete`, `via` |
| `dossier_party_names_refreshed` | Dossier party-name projections refreshed (`changed: bool`, `party_count`, `via`) |

### `log_dav_operation(operation, collection_type, *, dossier_id=None, object_count=None, duration_ms=None, status_code=None, ctag_bumped=None, **extra)` — logger `pallas.dav`

Every CalDAV / CardDAV method handler calls this with `duration_ms`.

| `operation` | Notes |
|---|---|
| `options` | `OPTIONS /dav/...` capability discovery |
| `propfind` | Collection/resource discovery (`root` logs 503 only on failed strict reads; empty member lists still log 207) |
| `report` | `calendar-multiget`, `addressbook-multiget`, `sync-collection` |
| `get` | Resource fetch |
| `put` | Create/update; refused puts log `status_code` (`409` `id_pris`/`id_autre_composant`, `412`, `422` `nom_invalide`/`X-PALLAS-ANALYSE`, `503` `lecture_indisponible`/`ecriture_concurrente` + `Retry-After`) |
| `delete` | Resource removal; refused deletes log `status_code` (`409` `references`, `412` `modifiee_entre_temps`, `503` `verification_indisponible`/`ecriture_echouee` + `Retry-After`) |
| `mkcol` | Rejected on read-only virtual collections (`403`) |
| `sync_collection` | Incremental sync token delta |

| `collection_type` | Route pattern |
|---|---|
| `addressbook` | `/dav/addressbook/...` |
| `calendar` | `/dav/calendar/...` |
| `tasks` | `/dav/tasks/...` |
| `dossier` | `/dav/dossier-{id}/...` (also carries `dossier_id`) |
| `root` | `/dav/` discovery `PROPFIND` (503 errors only) |

### `log_security_event(event, severity, **extra)` — logger `pallas.security`

`severity` ∈ `{"warning", "error", "critical"}` maps to Python WARNING / ERROR / CRITICAL.

| `event` | Default severity | Trigger |
|---|---|---|
| `csrf_failure` | warning | Flask-WTF `CSRFError` caught (`main.handle_csrf_error`); logs `path` (never body/token); returns 400 (JSON `{ok: false, csrf_expired: true}` on `/auth/verify-token` or HX) |
| `request_too_large` | warning | `security._enforce_request_size` returned 413 (`route`, `kind` ∈ `{"defaut", "gabarit", "dav", ""}`, `content_length`, `limit`) |
| `appspot_blocked` | warning | Request targeting `*.appspot.com` rejected 403 (`main.block_appspot` / `client.security.enforce_edge`; allows `/_ah/` & App Engine cron/queue headers); logs `service` (`default`/`portail`) and `route` |
| `csp_violation` | warning | `POST /csp-report` CSP violation report (metadata only, sanitized) |
| `appcheck_failure` | warning | Firebase App Check token missing (`reason="token_missing"`) or verification failed (`reason="verification_failed"`, `cause_type`); logs `path` |
| `session_lookup_failure` | warning | `@login_required` rejected missing/malformed session uid (`path`, `reason`) |
| `redirect_rejected` | warning | `safe_internal_redirect` refused an untrusted `next` / `return_to` target (`reason` ∈ `"not_internal_path"` \| `"backslash_in_path"` \| `"scheme_or_netloc_present"` \| `"control_character"`; never logs the raw URL) |
| `appcheck_disabled` | warning | **Configuration warning** (once per process): `RECAPTCHA_ENTERPRISE_SITE_KEY` unset (`reason="recaptcha_site_key_unset"`) so App Check fails open |
| `origin_secret_disabled` | warning | **Configuration warning** (once per process): `CF_ORIGIN_SECRET` missing/unreadable (`reason` ∈ `"cf_origin_secret_unset"` \| `"cf_origin_secret_unreadable"`) so `X-Origin-Auth` check fails open |

> **Log-based metrics and alerts on these events (since 2026-11-08).**
> Each metric is a project-level COUNTER filtering
> `logName="projects/<project>/logs/pallas-athena"` on `jsonPayload.event`; each alert
> policy fires on **count > 0 over 5 minutes** and emails the lawyer's notification channel.
>
> | Metric | Events | Alert policy |
> |---|---|---|
> | `security_redirect_rejected` | `redirect_rejected` | « Sécurité — redirection refusée » |
> | `security_control_disabled` | `appcheck_disabled`, `origin_secret_disabled` | « Sécurité — une protection est désactivée » |
> | `security_appspot_blocked` | `appspot_blocked` | « Sécurité — accès direct à appspot.com » |
> | `security_request_too_large` | `request_too_large` | none yet — its volume is unknown (a bot can post large bodies) |
>
>
> Metrics/alerts are defined under `monitoring/` (`metrics/<metric>.json`, `policies/<metric>.json`), pinned by `tests/test_monitoring_definitions.py`, and provisioned per `DEPLOYMENT.md §6.10` (`python -m scripts.provision` lists live IDs).

### `log_mcp_event(event, outcome, *, client_id=None, tool=None, reason=None, **extra)` — logger `pallas.mcp`

`outcome` ∈ `{"success", "failure", "refused"}` — `success` emits at INFO, `failure`/`refused` at WARNING. Optional fields (`client_id`, `tool`, `reason`) are omitted when `None`. Never log tokens, auth codes, or secret hashes (`SENSITIVE_KEYS`).

| `event` | Typical outcome | Notes |
|---|---|---|
| `mcp_client_registered` | success | Dynamic OAuth client registration (`POST /mcp/register`); `client_id` |
| `mcp_consent` | success / refused | Lawyer approved/denied OAuth consent (`scope`, `write_granted`) |
| `mcp_token_issued` | success | OAuth token issued (`grant` = `authorization_code` \| `refresh_token`, `scope`) |
| `mcp_token_refused` | refused | Token endpoint refusal (`unsupported_grant_type`, `code_unknown`/`code_expired`/`code_reused`, `pkce_mismatch`, `redirect_uri_mismatch`, `client_mismatch`, `refresh_unknown`/`refresh_expired`/`refresh_replayed`) |
| `mcp_token_revoked` | success | Token revoked via RFC 7009 (`POST /mcp/revoke`) |
| `mcp_family_revoked` | refused | Refresh-token replay detected; whole grant family revoked (`revoked_count`) |
| `mcp_auth_failure` | refused | Bearer auth refused on `/mcp` (`missing_token`, `oversized_token`, `invalid_token`, `insufficient_scope`, `resource_mismatch`, `origin_forbidden`, `write_revalidation_failed` with `tool`) |
| `mcp_brake_engaged` | refused | Kill switch (`MCP_ACTIF=false`) rejected an MCP call |
| `mcp_initialize` | success | MCP `initialize` handshake (`client_name`, `client_version`, `protocol_version`) |
| `mcp_tool_call` | success / failure | Tool executed (`tool`, `duration_ms`, optional UUID `dossier_id`) |
| `mcp_write` | success | Any write tool committed via `mcp.write_support.run_write`; carries `tool`, `entity_id`, optional `dossier_id`, `idempotent_replay`, `ctag_bumped`, and any per-tool flags (`dav_synced`, `reused`, `source`, `wrote`) |
| `mcp_note_written` | success | Note created/appended (`note_id`, `dossier_id`, `content_chars`, `ctag_bumped`, `idempotent_replay`) |
| `mcp_write_refused` | refused | Write tool refused before commit (or with uncertain outcome). `reason` ∈ `insufficient_scope`, `schema_invalid` (`error_count`), `argument_refused` (`ToolArgumentError` / `UnreadableAmount`), `idempotency_conflict`, `idempotency_in_flight`, `idempotency_interrupted`, `idempotency_required`, `idempotency_store_unavailable`, `stale_etag`, `upload_ticket_closed`, `upload_busy`, `upload_not_received`, `upload_already_received`, `upload_bytes_mismatch`, `upload_content_refused`, `upload_residue`, `upload_retry`, `upload_store_unavailable`, `template_residue`, `template_retry`, `templatize_refused`, `invoice_refused`, `write_outcome_uncertain`, `invoice_outcome_uncertain`, `kyc_lawyer_attestation`, `budget_version_conflict`, `read_unavailable`, `accounting_refused`, `accounting_outcome_uncertain`. Billing invoice status refusals (`pas_en_retard`, `retard_avere`, `montant_illisible`, `radiation_inscrite`) also log on `pallas.invoice` (`invoice_refused`) using `invoice.is_overdue` / `invoice.unreadable_balance_field`. Uncertain creates (`write_outcome_uncertain`, `invoice_outcome_uncertain`, `accounting_outcome_uncertain`) keep the idempotency claim pending (`keep_claim`) and report uncertain to the caller so retries do not duplicate (`finalize`, `run_write`, `models.concurrency.settle_failed_create`) |
| `mcp_idempotency_store_failure` | failure | `mcp_idempotency` lookup/claim/persist/finalize/release failed (`op`, `tool`, `error_type`, `required`); also emitted (`CapabilityInResult`) if a tool output accidentally leaks signed `*_url` fields outside `begin_upload` |
| `mcp_write_partial` | failure | Primary write committed (`CommittedWriteError`), post-commit step (CTag bump, re-read, audit row, DAV/protocol sync) failed; `tool`, `entity_id`, `error_type`, `commits` |
| `mcp_phase_bulk` | success | Bulk phase reclassification (`requested`, `applied`, `unchanged`, `refused`, `dry_run`, `entity_type`, `idempotent_replay`) |
| `mcp_entry_bulk` | success | Atomic bulk time-entry/expense creation (`create_time_entries_bulk`, `create_expenses_bulk`; `requested`, `created`, `entity_type`, `dossier_id`, `idempotent_replay`) |
| `mcp_documents_moved` | success | Bulk `move_documents` (`requested`, `moved`, `unchanged`, `refused`, `dossier_id`, `idempotent_replay`) |
| `mcp_upload_opened` | success | `begin_upload` opened staged upload ticket (`ticket_id`, `purpose` ∈ `document`\|`gabarit`\|`piece_justificative`, `dossier_id`, `template_mode`, `replaces`, `transaction_id`, `ext`, `size_bytes`) |
| `mcp_upload_finalized` | success / refused | `finalize_upload` settled upload (`ticket_id`, `purpose`, `dossier_id`, `document_id`/`template_id`/`transaction_id`, `version`, `replaced`, or refusal `reason` ∈ `expire`\|`already_finalized`\|`taille_differente`\|`empreinte_differente`\|`contenu_refuse`\|`identifiants_residuels`\|`aucun_dossier_source`\|`sans_dossier_source`\|`piece_modifiee`\|`dossier_copy`\|`stale_etag`\|`refusee`\|`incertaine`) |
| `mcp_document_analysed` | success | `record_document_analysis` appended an analysis (`document_id`, `sous_nature`, `niveau_protection`, optional `categorie_conservee`/`categorie_remplacee`/`divergence_categorie`) |

### `log_settings_event(event, *, fields_changed=None, **extra)` — logger `pallas.settings`

INFO, except `cabinet_refused` and `integrations_refused` (WARNING). The firm profile (`settings/cabinet`) and the integration settings (`settings/integrations`) are edited from « Paramètres ». **Pass field NAMES only, never their values** — the `RedactionFilter` scrubs emails and phone numbers but NOT names of people, and `nom` is one. Compose the list with `models.settings.changed_field_names`.

| `event` | Notes |
|---|---|
| `cabinet_updated` | `fields_changed` (sorted field NAMES) + `fields_changed_count`. A save silently changes the letterhead of every generated document, the tax numbers snapshotted onto every FUTURE invoice, and the fax on every procedure — `updated_at` says when, never what |
| `cabinet_refused` | WARNING; `error_count`. Validation refused the save (missing `nom`, invalid phone/courriel/postal code) — never the submitted value |
| `integrations_updated` | `fields_changed` (sorted field NAMES) + `fields_changed_count`, over `settings/integrations`. Same rule, plus one reason of its own: a mis-set subject keyword stops the Bookings sync **silently**, and worse, an EMPTY keyword set makes the absence loop flag already-imported reservations `annulée_client`. « When did these fields last move? » is therefore the first question when diagnosing « nothing comes in any more » |
| `integrations_refused` | WARNING; `error_count`. The store refused — an empty keyword set, a judicial `hearing_type` in the keyword→type map, a day count outside its bounds. Never the submitted value |
| `rendez_vous_reglages_updated` | `fields_changed` (sorted field NAMES) + `fields_changed_count`, over `settings/rendez_vous` (scheduling rules, weekly windows, meeting types & default timed agendas). Field names only, never labels or agenda prose |
| `rendez_vous_reglages_refused` | WARNING; `error_count`. The store refused invalid bounds, malformed windows, duplicate/invalid meeting-type keys, or disallowed characters (`<` / `>`). Never the submitted value |
| `shared_calendar_token_rotated` | New bearer token generated/rotated for the sanitized read-only `.ics` feed (`/calendrier-partage/<token>.ics`). Only its SHA-256 hash lives in `settings/integrations`; neither token nor hash is ever logged |
| `shared_calendar_token_revoked` | Shared `.ics` feed token revoked (`settings/integrations` hash cleared); existing subscribers receive 404 |
| `shared_calendar_rejected` | Public `.ics` feed access refused (`404` for `unconfigured` / `invalid_token` / `bad_format`; `503` for `store_unreadable` / `read_failed`); never logs token value or URL |


### `log_template_event(event, *, template_id=None, dossier_id=None, **extra)` — logger `pallas.templates`

INFO, except `generation_failed` (WARNING). **Never pass field values or filenames** — placeholder names, counts, and UUIDs only.

| `event` | Notes |
|---|---|
| `template_uploaded` | New template created (`template_id`, `placeholder_count`, `warning_count`; `source="mcp"` adds `source_document_id`, `dossier_id`, `accepted_residue_count`, `scrubbed`, plus `substitution_count`/`substituted_count` when templatized) |
| `template_updated` | Metadata or `v{N}` file version written (no-op saves emit nothing); `file_replaced: bool`, `version`; `source="mcp"` adds `fields_changed`, `name_checked`, `accepted_residue_count`, `source_document_id`, `dossier_id`, `scrubbed` |
| `template_deleted` | Template removed with all recorded `versions/*` and Storage objects |
| `template_activated` | Active designation set via web (`template_id`, `kind` ∈ `note_honoraires`\|`note_credit`\|`note`) |
| `template_deactivated` | Active designation cleared via web (`template_id`, `kind`) |
| `template_version_restored` | Prior version bytes re-installed as a new `version` (`template_id`, `restored_from`, `version`; no-op emits nothing) |
| `template_edit_conflict` | Stale `expected_etag` refused template edit form save (`template_id`) |
| `document_generated` | Document generated and filed (`template_id`, `dossier_id`, `saved_document_id`, `field_count`, `missing_count`; `source="facture"` carries `invoice_id`, `rows_honoraire`, `rows_debours_tx`, `rows_debours_ntx`, optional `rows_paiement`; `source="note"` carries `note_id`; `source="note_credit"` carries `invoice_id`, `write_off_id`; `source="mcp_gabarit"` adds `bloc_count`, `demoted_count`; `source="mcp_markdown"` adds `content_chars`; `source="mcp_copy"` adds `source_document_id`, optional `protection_level`). Identical reused documents emit nothing |
| `generation_failed` | WARNING; `reason` ∈ `template_not_found`, `template_file_unavailable`, `template_invalid`, `fill_error`, `save_failed`, `no_note_template`, `no_note_print_template`, `no_credit_note_template`, `invoice_voided`, `unbalanced_condition`, `manual_option_invalid`, `projets_unavailable`, `factures_unavailable`, `template_read_failed`, `dossier_not_found`, `slot_foreign` / `slot_unknown` / `slot_ambiguous` (`slot` ∈ `client`\|`adverse`\|`destinataire`), `value_too_long`, `kind_refused` (incl. `modele`), `bloc_unknown`, `bloc_conflict`, `manual_unknown`, `too_many_items`, `value_refused`, `storage_user_unresolved`, `note_field_missing`, `rich_demoted`, `rich_not_placed`, `markdown_unformattable`, `copy_refused`, `parties_unreadable`, `invoice_not_found`, `invoice_unreadable`, `line_items_unreadable`, `dossier_unreadable`, `generated_lookup_failed`, `payments_unreadable`, `payments_mismatch`, `paid_by_hand`, `trust_balance_unavailable`, `write_offs_unreadable`, `write_off_not_found`, `write_off_cancelled`, `montant_illisible`, `save_uncertain` (filing outcome uncertain; never retry blindly); `source` ∈ `mcp_gabarit`\|`mcp_markdown`\|`mcp_copy`\|`facture`\|`note_credit` when applicable |

### `log_trust_event(event, outcome='success', *, transaction_id=None, dossier_id=None, account_id=None, reconciliation_id=None, reason=None, **extra)` — logger `pallas.trust`

Trust accounting (« comptabilité en fidéicommis »). `outcome` ∈ `{"success", "refused"}` → INFO / WARNING. `reason` is a machine-stable code — **never** an account-holder name, client string, or dollar amount (`variance_cents` on `trust_reconciliation_variance` is the sole numerical exception).

| `event` | Typical outcome | Notes |
|---|---|---|
| `trust_transaction_created` | success | Entry (or inter-dossier transfer leg) appended (`transaction_id`, `account_id`, `dossier_id`, `direction`, `purpose`, `sequence`) |
| `trust_transaction_cleared` | success | Entry moved `en_circulation` → `compensée` (`transaction_id`) |
| `trust_transaction_reversed` | success | Reversal recorded (`transaction_id`, `reverses_id`, `annulled: bool`); two-leg transfers emit once per leg |
| `trust_overdraft_refused` | refused | Cleared-funds control (art. 59) blocked a disbursement (`dossier_id`, `account_id`, `reason="insufficient_cleared_balance"`) |
| `trust_transaction_refused` | refused | Create / clear / reverse / inter-dossier transfer abort (prechecks & in-transaction guards): `reason` (`compte_fermé`, `client_hors_dossier`, `antidatage_refusé`, `facture_radiee`, `facture_non_émise`, `date_future`, `objet_invalide`, `objet_sens_incohérent`, `paiement_honoraires_composite`, `paiement_honoraires_contre_passation`, `virement_inter_dossiers_réservé`, `motif_requis`, `transfert_identique`, `montant_invalide`, `mode_invalide`, `compensation_doublon`, `écriture_modifiée`, `période_verrouillée`, `période_verrouillée_jour`, `compensation_période_verrouillée`, `contre_passation_période_verrouillée`, `virement_période_verrouillée`, …), `operation` (`clear`/`reverse`/`transfer`), `transaction_id`/`count` |
| `trust_fee_payment_recorded` | success | Atomic fee payment (`models/fee_payment.create_fee_payment`) wrote trust entry, admin recette, and invoice payment (`transaction_id`, `account_id`, `dossier_id`, `admin_transaction_id`, `invoice_id`, `admin_date_differs: bool`) |
| `trust_fee_payment_refused` | refused | Atomic fee payment create/reverse refused (`reason`, `side` ∈ `fidéicommis`\|`administration`\|`paiement`, `operation` ∈ `create`\|`reverse`, `account_id`, `dossier_id`, `transaction_id`), incl. `facture_radiee`, `facture_autre_client`, `facture_sans_client`, `bénéficiaire_honoraires_invalide`, `bénéficiaires_honoraires_inconnus`, `écriture_modifiée`, `recettes_illisibles`, lock-floor guards, art. 57–59 aborts |
| `trust_fee_payment_reversed` | success | Atomic reversal of fee payment, linked admin recettes, and invoice payments (`transaction_id`, `reversal_id`, `admin_reversal_count`, `account_id`, `dossier_id`) |
| `trust_reconciliation_completed` | success | Balanced reconciliation completed (`reconciliation_id`, `account_id`, `cleared_count`) |
| `trust_reconciliation_variance` | refused | Completion refused on non-zero variance (`reconciliation_id`, `account_id`, `variance_cents`) |
| `trust_reconciliation_abandoned` | success | Draft reconciliation deleted (`reconciliation_id`, `account_id`) |
| `trust_reconciliation_statement_attached` | success | Art. 32 supporting bank statement copied to canonical Storage path and attached (`reconciliation_id`, `statement_id`, `size`, `file_type`, `catch_up`) |
| `trust_reconciliation_statement_removed` | success | Draft statement cleared, retired (`statement_retired_ids`), and deleted (`reconciliation_id`, `statement_id`) |
| `trust_receipt_attached` | success | Supporting receipt metadata attached (`transaction_id`, `account_id`, `size`) |
| `trust_export` | success | Journal / client-card CSV or PDF export (`format`, `view`, `row_count`) |

### `log_admin_ledger_event(event, outcome='success', *, transaction_id=None, account_id=None, invoice_id=None, reconciliation_id=None, reason=None, **extra)` — logger `pallas.admin_ledger`

Administration accounting (`pallas.admin_ledger`). `outcome` ∈ `{"success", "refused", "failure"}` → INFO / WARNING / WARNING. Same zero-PII rules as `pallas.trust`.

| `event` | Typical outcome | Notes |
|---|---|---|
| `admin_transaction_created` | success | Entry appended (`transaction_id`, `account_id`, `invoice_id`, `direction`, `kind`, `sequence`) |
| `admin_transaction_updated` | success | Unlocked entry edited (`transaction_id`, `fields` names only; diff saved in `revisions`) |
| `admin_transaction_deleted` | success | Unlocked entry (or card-payment pair) deleted; `audit_events` row recorded |
| `admin_transaction_cleared` | success | `en_circulation` → `compensée` (`transaction_id`), incl. creates born cleared (`cleared_date`) |
| `admin_transaction_reversed` | success | Reversal recorded (`transaction_id`, `reverses_id`) |
| `admin_transaction_refused` | refused | Create / update / reverse abort (`reason` ∈ `période_verrouillée`, `date_future`, `ventilation_invalide`, `ventilation_requise`, `sens_incohérent`, `lien_fideicommis_réservé`, `encaissement_carte_interdit`, `encaissement_excède_solde`, `facture_radiee`, `facture_non_émise`, `écriture_modifiée`, `compensation_invalide`, `paiement_facture_refusé`, `paiement_facture_incohérent`, `facture_paiement_introuvable`, `type_non_modifiable`, `changement_de_sens`, `catégorie_interdite`, `ventilation_interdite`, `facture_interdite`, `dossier_interdit`, `catégorie_requise`, `objet_virement_interdit`, `objet_virement_invalide`, `sens_requis`, …) |
| `admin_card_payment_created` | success | Linked bank déboursé + card recette (`transaction_id`, `account_id`, `card_account_id`) |
| `admin_receipt_attached` | success | Supporting receipt attached via web (`attach_receipt`) or MCP (`attach_uploaded_receipt`; adds `replaced`); `transaction_id`, `account_id`, `size` |
| `admin_receipt_filed` | success · refused · failure | Copy of expense receipt filed into « Mandat › Déboursés » (`verser_recu_au_dossier`); `transaction_id`, `account_id`, `dossier_id`, `document_id` on success; `reason` ∈ `lecture_impossible`, `dossier_introuvable`, `recu_illisible`, `recu_modifie`, `dossier_systeme`, `ingestion` on refusal; `reason="incertain"` on uncertain store outcome (already-filed copies return `deja` without logging) |
| `admin_invoice_payment_projected` | success | Transactional invoice payment applied or reversed (`reduced: true`); `transaction_id` (original encaissement), `invoice_id` |
| `admin_reconciliation_completed` | success | Balanced reconciliation completed and period locked (`reconciliation_id`, `account_id`, `cleared_count`) |
| `admin_reconciliation_variance` | refused | Completion refused (`variance_cents`) |
| `admin_reconciliation_abandoned` | success | Draft deleted |
| `admin_reconciliation_statement_attached` | success | Bank/card statement attached (`reconciliation_id`, `statement_id`, `size`, `file_type`, `catch_up`) |
| `admin_reconciliation_statement_removed` | success | Draft statement removed (`reconciliation_id`, `statement_id`) |
| `admin_export` | success | Journal CSV/PDF (`format`, `account_id`, `row_count`) or financial-statements PDF (`format="pdf"`, `document="etats_financiers"`, `period_kind`, `counts`) |

### `log_invoice_event(event, invoice_id, *, outcome='success', reason=None, **extra)` — logger `pallas.invoice`

`outcome` ∈ `{"success", "refused"}` → INFO / WARNING. Machine `reason` codes only — never invoice numbers, dollar amounts, or client names.

| `event` | Typical outcome | Notes |
|---|---|---|
| `invoice_created` | success | `create_invoice` committed (`invoice_id`, `dossier_id`, `source_count`, `generated_number`) |
| `invoice_status_changed` | success | `update_status_report` committed (`invoice_id`, `from_status`, `to_status`, `cause` ∈ `manuel`\|`echeance`, `via`) |
| `invoice_voided` | success | `void_invoice` committed (`invoice_id`, `dossier_id`, `released_count`, `foreign_count`, `missing_count`) |
| `invoice_draft_updated` | success | Draft corrected (`invoice_id`, `fields_changed`, `billing_refreshed`; no-op emits nothing) |
| `invoice_refused` | refused | `operation` ∈ `status`\|`void`\|`create`\|`draft`\|`write_off`\|`write_off_reversal`. `reason` ∈ `annulation_par_statut`, `transition_refusee`, `stale_etag`, `introuvable`, `deja_annulee`, `payee`, `paiement_fideicommis`, `paiement_inscrit`, `encaissement_administration`, `lignes_illisibles`, `pas_en_retard`, `retard_avere`, `montant_illisible` (`invoice.unreadable_transition_field` / `invoice.unreadable_balance_field`), `motif_invalide`, `validation`, `date_future` (`utils.deadlines.today_utc`), `ids_en_double`, `sources_inutilisables` (`require_all_sources`), `aucune_ligne`, `ajustement`, `total_attendu`, `provision_hors_bornes`, `client_illisible`, `client_introuvable`, `aucun_client`, `nom_client_vide`, `adresse_non_etablie`, `numero_tps_vide`, `numero_tvq_vide`, `echeance_anterieure`, `numero_importe_refuse`, `source_modifiee`, `numero_existant`, `pas_un_brouillon`, `radiation_inscrite`, `radiations_illisibles`, `version_requise`, `encaissements_discordants`, `fideicommis_sans_encaissement`, `taxes_illisibles`, `radiation_introuvable`, `radiation_deja_annulee` (`invoice.write_off_refusal` / `invoice.is_overdue`) |

### `log_invoice_overdue_sweep(outcome='success', *, reason=None, **counts)` — logger `pallas.invoice`

Daily cron (`GET /taches/factures/retards` behind `FACTURES_RETARD_ACTIF`; disabled runs emit nothing). Emits counts only (`outcome` ∈ `{"success", "failure"}` → INFO / **ERROR**).

| `event` | Typical outcome | Notes |
|---|---|---|
| `invoice_overdue_sweep` | success · **failure** | `success`: `seen`, `overdue`, `marked`, `refused`, `errors`, `remaining` (capped by `invoice.OVERDUE_SWEEP_CAP`). `failure`: `reason="lecture"`, `error_type` (fail-closed read failure or `TruncatedRead`) |

### `log_invoice_write_off(event, invoice_id, *, write_off_id, tax_claimed, via, status, dossier_id='', reverses_id=None)` — logger `pallas.invoice`

Post-commit INFO trace for invoice write-offs (`write_offs`, zero amounts/reason text; web-only). Counter `counters/notes-credit-{year}` supplies numbers transactionally.

| `event` | Typical outcome | Notes |
|---|---|---|
| `invoice_written_off` | success | `write_off_remainder` wrote `radiation` and moved invoice to `payée` (`invoice_id`, `dossier_id`, `write_off_id`, `tax_claimed`, `via`, `status`) |
| `invoice_write_off_reversed` | success | `reverse_write_off` appended `contre_passation` (`write_off_id`, `reverses_id`) and reopened invoice (`en_retard`) |

### `log_invoice_interest(event, invoice_id, *, interest_id, via, status, dossier_id='', reverses_id=None)` — logger `pallas.invoice`

Post-commit INFO trace for manual overdue interest charges (`invoice.interest_charges`, counters `counters/avis-interets-{year}`; zero amounts/rates/notes).

| `event` | Typical outcome | Notes |
|---|---|---|
| `invoice_interest_charged` | success | `charge_overdue_interest` appended interest notice (`invoice_id`, `dossier_id`, `interest_id`, `via`, `status`) |
| `invoice_interest_reversed` | success | `reverse_interest_charge` appended `contre_passation` (`interest_id`, `reverses_id`) |

### `log_protocol_event(event, protocol_id, *, outcome='success', reason=None, **extra)` — logger `pallas.protocol`

Protocols, steps, and task cascades (`models/protocol.py`, `services/protocoles.py`, `models/task.py`). `outcome` ∈ `{"success", "refused"}` → INFO / WARNING; IDs and machine codes only.

| `event` | Typical outcome | Notes |
|---|---|---|
| `step_status_set` | success | `set_step_status` committed (`protocol_id`, `step_id`, `from_status`, `to_status`, `task_sync`, `protocol_closed`, `protocol_reopened`) |
| `step_status_refused` | refused | `reason` ∈ `statut_invalide`, `protocole_introuvable`, `etape_introuvable`, `stale_etag`, `protocole_non_actif`, `closed_by`, `autre_protocole_actif`, `lecture_impossible` |
| `protocol_created` | success | `create_protocol` committed (`dossier_id`, `protocol_type`, `step_count`) |
| `protocol_refused` | refused | `operation` ∈ `create`\|`update`; `reason` ∈ `champ_refuse`, `validation`, `regime`, `protocole_actif_existant`, `autre_protocole_actif`, `lecture_impossible`, `stale_etag`, `protocole_introuvable` |
| `protocol_updated` | success | `update_protocol` committed (`from_status`, `to_status`, `recomputed`, `moved`, `preserved`) |
| `step_added` | success | `add_step` committed (`step_id`, `end_date`) |
| `step_updated` | success | `update_step` committed (`step_id`, `deadline_changed`, `date_confirmed_set`) |
| `step_refused` | refused | `operation` ∈ `add`\|`update`; `reason` ∈ `champ_refuse`, `validation`, `libelle_verrouille`, `echeance_verrouillee`, `echeance_obligatoire`, `stale_etag`, `protocole_introuvable`, `etape_introuvable`, `protocole_non_actif` |
| `linked_tasks_aligned` | success | `align_linked_tasks` aligned linked tasks (`aligned`, `unchanged`, `missing`, `closed`, `diverged`, `failed`, `refused`) |
| `linked_tasks_created` | success | `create_linked_tasks` materialized step tasks (`created`, `linked`, `failed`, `refused`) |
| `task_move_refused` | refused | Moving a step-linked task to another dossier refused (`task_id`, `protocol_id`, `step_id`, `reason="tache_liee"`) |
| `task_reopen_refused` | refused | Reopening a linked task refused when protocol step reopen refuses (`task_id`, `protocol_id`, `step_id`, `reason`) |
| `cascade_task_skipped` | success | Step cascade left linked task unchanged (`task_id`, `task_status`, `step_status`, `reason` ∈ `tache_introuvable`\|`tache_terminee`\|`tache_annulee`\|`ecriture_refusee`\|`concurrence`) |

### `log_portail_event(event, outcome='success', *, invitation_id=None, batch=None, dossier_id=None, document_id=None, reason=None, **extra)` — logger `pallas.portail`

Client portal (`portail` and `default` services log to `pallas-athena`, distinguished by `resource.labels.module_id`). `outcome` ∈ `{"success", "refused", "failure"}` → INFO / WARNING / WARNING; UUIDs, batch IDs, counts, and codes only.

| `event` | Typical outcome | Notes |
|---|---|---|
| `session_creee` | success | Portal session established after email-link sign-in; `invitation_id` |
| `session_refusee` | refused | Session creation or the per-request guard refused; `reason` machine-stable (`token_invalid`, `claim_missing`, `email_mismatch`, `expired`, `inactive`, `no_session`, …) — the CLIENT always sees the same generic French message |
| `televersement_ouvert` | success | Resumable GCS session opened; `invitation_id`, `batch`, `taille` |
| `televersement_rejete` | refused | Upload refused at validation; `reason` ∈ `extension` / `taille` / `quota_files` / `quota_volume` |
| `soumission_finalisee` | success | Envelope written (the submission is ACQUIRED); `invitation_id`, `batch`, `files_count` |
| `renvoi_demande` | success | A sign-in link was re-generated (main service); `invitation_id`, `emailed: bool` |
| `tache_enfilee` | success | Cloud Tasks enqueue; `invitation_id`, `batch`, `evenement` |
| `tache_enfilage_echec` | **failure** | Enqueue failed. At finalization this is NOT fatal (the envelope exists; reconciliation replays); for `renvoi` it just means no email |
| `tache_recue` | success / refused | Handler entry; `evenement`, `retry_count`; `refused` + `reason` (`malformed`, `no_batch`, `envelope_missing`) for the 200-no-op branches |
| `manifeste_ecrit` | success | SHA-512 hashes computed + manifeste.json written; `invitation_id`, `batch`, `files_count` |
| `accuse_envoye` | success | Accusé de réception emailed (behind the transactional `poser_accuse` test-and-set — at most once per lot) |
| `courriel_envoye` / `courriel_echec` | success / refused ou failure | Graph sendMail outcome; `reason` = `graph_not_configured` (refused) or `graph_error` (failure). A failure AFTER the accusé marker is set is logged here and never retried — the marker already guarantees at-most-once |
| `reconciliation_execute` | success | Cron sweep done; `lots_vus`, `lots_repares` |
| `reconciliation_reparation` | **failure** | An envelope existed with no recorded submission/accusé → re-enqueued. **Every repair means the queue lost work — a symptom to watch** (§8.4) |
| `lot_abandonne` | **failure** | A quarantine prefix holds files but **no envelope**, and stopped moving >2 h ago: the client uploaded but never completed « Soumettre » (guard refusal mid-upload, expired session, closed tab). Nothing references it — Réception cannot see it and the 90-day lifecycle would delete it silently; `invitation_id`, `batch`. **No accusé is ever emitted for such a lot** — it would attest reception of files the client never confirmed |
| `document_verse` | success | A quarantine file was ingested into the dossier; `invitation_id`, `batch`, `dossier_id`, `document_id` |
| `document_refuse` | success | A file was explicitly refused in Réception |
| `versement_divergence` | **failure** | The live quarantine blob no longer matches the manifest at « Verser » time — `reason` = `taille` (blob grew past 200 Mo since hashing; refused BEFORE any read) or `sha512` (the stream-computed hash ≠ the manifest fingerprint the accusé attested; 8 MiB slices — the copy-based versement never holds the object in RAM). Integrity anomaly, deliberately ERROR: the reviewed file is not the file about to enter the dossier. IDs only (`invitation_id`, `batch`, `seq`) — never a filename |
| `lot_traite` | success | Lot archived (envelope+manifeste → `archive/`, files purged), invitation → `traitée` |
| `invitation_emise` | success | Invitation created (+ claim stamped); `invitation_id`, `dossier_id`, `emailed: bool` |
| `invitation_revoquee` | success | Instant revocation from Réception |
| `intake_etape` | success | Wizard step merged into the server-side draft (L3); `invitation_id`, `etape` (a digit). **Never a field value** — the draft is the client's identity |
| `intake_soumis` | success / refused / **failure** | Intake envelope written; `invitation_id`, `batch`, `adverses` (count). `refused` + `reason=deja_soumis` on a replay within the same second (the batch id is second-resolution). **`failure` + `reason=enveloppe_malformee`** means the envelope could not be parsed main-side — both convergence markers are set anyway, or reconciliation would re-enqueue that lot at every run, forever, and Réception shows it with a banner |
| `intake_confirmation_envoyee` | success / refused | Gabarit A.3 emailed, behind the same `poser_accuse` test-and-set (at most once per lot). `refused` + `reason=enveloppe_malformee` when nothing was confirmed |
| `intake_partie_creee` | success | Réception created a contact from an ouverture; `invitation_id`, `batch`, `adverses_crees`. Conformité is untouched — collecting is not verifying |
| `intake_partie_mise_a_jour` | success | Field-by-field apply; `champs` (count applied), `adverses_crees` |
| `intake_adverse_cree` | success | A declared adverse party was created as a contact (D-L3-2); `invitation_id` only — **never the name** |
| `intake_refuse` | refused | An ouverture was refused; no email is sent to the client (D-L3-3) |
| `demande_rdv_recue` | success | Public `/rdv` request accepted into quarantine and verification email dispatched; `invitation_id` only — never names, phone, opposing parties, or topic |
| `demande_rdv_ignoree` | refused | Public `/rdv` request ignored on `default` (per-email daily cap, `AUTHORIZED_USER_EMAIL`, disabled switch, or unavailable slot); `invitation_id`, `reason` |
| `rdv_creneau_retenu` | success | Public requester verified email and held slot (`source="portail"`, `confirmation="à_confirmer"`); `invitation_id`, `hearing_id` |
| `rdv_creneau_pris` | refused | Verified public `/rdv` slot was already taken before hold completed (client prompted to pick another open slot without re-verifying email); `invitation_id` |
| `rdv_invite_confirme` | success | Invited `type="rdv"` client selected a slot; Graph Teams meeting + confirmed hearing created immediately and DavX5 CTag bumped; `invitation_id`, `hearing_id` |
| `rdv_reporte` | success / refused | Self-serve reschedule (`invitation_id`, optional `hearing_id`, `reason` on refusal such as `delai_depasse` or `creneau_indisponible`) |
| `rdv_annule_client` | success / refused | Self-serve cancellation (`invitation_id`, optional `hearing_id`, `reason` on refusal such as `delai_depasse`) |
> `log_auth_event` gained one `reason`: `portail_claim` — a Firebase token carrying the portal custom claim tried to open a session on the main service (spec L1 §1.2 defense in depth).

> `log_auth_event` also uses `reason="portail_claim"` if a portal token attempts to open a main-app session.

### `log_bookings_event(event, outcome='success', *, hearing_id=None, reason=None, **extra)` — logger `pallas.bookings`

Bookings intake, Outlook one-way mirror, Teams online meetings/transcripts, and portal availability sync (`outcome` ∈ `{"success", "refused", "failure"}` → INFO / WARNING / WARNING; IDs, counts, status codes only).

| `event` | Typical outcome | Notes |
|---|---|---|
| `bookings_sync_execute` | success | Sync run completed (`vus`, `crees`, `modifies`, `annules`, `annulations_desarmees`, `divergences`, `detectes`, `reglages_replies`) |
| `bookings_sync_erreur_graph` | refused / failure | Graph sync skipped/failed (`reason` ∈ `"not_configured"`\|`"aucun_mot_cle"`\|`"lecture_firestore"`\|`"graph_error"`\|`"fenetre_pleine"`\|`"reglages_replies"`) |
| `bookings_mot_cle_non_mappe` | WARNING | Keyword matched intake allowlist without `bookings_type_par_mot_cle` mapping (`mot_cle`, `type_defaut`) |
| `reception_rdv_confirme` | success | Appointment confirmed in Réception (`services/rendez_vous.confirmer`; `hearing_id`, `partie_liee: bool`, `via` ∈ `web`\|`mcp`) |
| `reception_rdv_refuse` | success / refused / failure | Pending appointment declined (`services/rendez_vous.refuser`; `hearing_id`, `via`, `graph_annule: bool`, `reason` ∈ `"not_configured"`\|`"ecriture_locale"`\|`"sans_evenement"`\|`"graph_error"`) |
| `reception_rdv_divergence_traitee` | success | Divergence resolved (`hearing_id`, `action`) |
| `miroir_outlook_execute` | success | Outlook mirror sweep (`vus`, `miroirs`, `crees`, `corriges`, `supprimes`, `ignores`, `erreurs`, `restants` past `_PLAFOND_MUTATIONS`) |
| `miroir_outlook_erreur_graph` | refused / failure | Outlook mirror skipped/failed (`reason` ∈ `"not_configured"`\|`"lecture_firestore"`\|`"fenetre_pleine"`\|`"graph_error"`) |
| `teams_reunion_creee` | success | Teams meeting attached (`hearing_id`, `invites_count`, `options_appliquees: bool`) |
| `teams_reunion_modifiee` | success | Teams meeting updated (`hearing_id`) |
| `teams_reunion_annulee` | success | Teams meeting cancelled (`hearing_id`) |
| `teams_reunion_erreur_graph` | failure | Teams Graph call failed (`hearing_id`, `reason` ∈ `create_failed`\|`update_failed`\|`cancel_failed`\|`delete_failed`, `status_code`) |
| `teams_connexion_verifiee` | success / failure | `POST /parametres/rendez-vous/tester` diagnostics (`configure`, `jeton_valide`, `utilisateur_accessible`, `online_meetings_accessible`, `politique_teams_requise`, `transcriptions_accessibles`, `onedrive_accessible`, `roles_manquants_count`) |
| `disponibilites_synchronisees` | success | Snapshot written to portal `disponibilites/courant` (`horizon_jours`, `plages_occupees`, `creneaux_total`) |
| `disponibilites_sync_echec` | failure | Snapshot sync failed (`reason`, `error_type`) |
| `teams_transcription_preparee` | success | Staging `meeting_transcripts/{hearing_id}` written (`hearing_id`, `cue_count`, `has_transcript`, `has_insights`) |
| `teams_transcription_aucune` | success | Poll found no recording (`hearing_id`, `transcript_status="aucune"`) |
| `teams_transcription_erreur_graph` | failure | Transcript poll failed (`hearing_id`, `reason="poll_failed"`) |
| `teams_transcription_versee` | success | Filed to `Interne` folder + `.docx` (`hearing_id`, `dossier_id`, `via`, `has_transcript`, `onedrive_statut`) |
| `teams_transcription_ecartee` | success | Transcript dismissed (`hearing_id`, `via`) |

### `log_hearing_series_event(event, serie_id, **extra)` — logger `pallas.hearing`

Recurring hearing series (`IDs` and counts only; never titles).

| `event` | Notes |
|---|---|
| `series_created` | Series materialized (`serie_id`, `occurrences`, `dossier_id`, `frequence`, `ctag_bumped`, optional `via: "mcp"`) |
| `series_deleted` | Whole series removed (`serie_id`, `occurrences`, `dossier_id`, `ctag_bumped`, `audit_events`) |
| `series_unlinked` | Occurrence detached (`serie_id`, `hearing_id`, `dossier_id`, `ctag_bumped`, optional `via: "mcp"`) |

### `log_partie_event(event, partie_id, **extra)` — logger `pallas.partie`

Always INFO. **IDs and field names only** (never contact names or notes).

| `event` | Notes |
|---|---|
| `kyc_confirmed` | Lawyer confirmed/withdrew `identity_verified` or `conflict_check` in web UI (`partie_id`, `field`, `status`, optional `via`) |
| `kyc_recorded` | Compliance status or notes recorded (`partie_id`, `field`, `status`, `status_changed`, `notes_appended`, `via`; MCP tries on lawyer-confirmed fields fail with `kyc_lawyer_attestation`) |
| `id_proof_filed` | Identity proof stored under `parties/{id}/pieces_identite` (`partie_id`, `proof_id`, `file_type`, `size`, `status` ∈ `verse`\|`rejoue`\|`incertain`) |
| `id_proof_renamed` | Proof label renamed (`partie_id`, `proof_id`, `status="modifie"`) |
| `id_proof_deleted` | Proof hard-deleted (`partie_id`, `proof_id`, `status` ∈ `supprime`\|`deja`; writes `audit_events` `entity_type="piece_identite"`) |

### `log_courrier_event(event, outcome='success', *, reason=None, **counts)` — logger `pallas.courrier`

Outlook mail intake pipeline (`mcp/handlers.py` + `services/courrier.py`). `success` emits at INFO, `refused` at WARNING (e.g. `reason="switch_off"` when `COURRIER_ACTIF=false`, or pre-write validation/collision refusal), `failure` at ERROR (per-message Graph/OneDrive failure or uncertain commit outcome). **Strict zero-PII contract (Loi 25):** counts, booleans, HTTP `status_code`, and fixed machine `reason` tokens ONLY — never email subjects, sender/recipient addresses or names, filenames, OneDrive/Outlook folder names, or time-entry descriptions.

| `event` | Typical outcome | Structured fields |
|---|---|---|
| `courrier_connexion` | `success` \| `failure` | `configure`, `jeton_valide`, `boite_accessible`, `onedrive_accessible`, `envoi_absent` |
| `courrier_inventaire` | `success` \| `failure` | `provenance`, `filtre`, `premier`, `nombre_retourne`, `boite_total`, `suite`, `budget_atteint` (or `reason="graph_error"`, `status_code` on failure) |
| `courrier_enregistrement` | `success` \| `failure` \| `refused` | `traites`, `echecs`, `differes` (or `reason="switch_off"`) |
| `courrier_classement` | `success` \| `failure` \| `refused` | `classes`, `laisses`, `introuvables`, `echecs`, `differes` (or `reason="switch_off"`) |


### `log_unexpected(message, *, exc_info=True, **extra)` — logger `pallas.unexpected`

Always emits at **ERROR** (`jsonPayload.event = "unexpected"`, plus `error_type` when `exc_info=False`). Surfaces to Cloud Error Reporting via `pallas-athena`. `extra` passes through `RedactionFilter` and `sanitize_log_value` (**IDs, field names, and `error_type` only — never raw values, file names, or storage paths**).

Expected store outages, strict-read failures, network blips, and uncertain commit outcomes pass `exc_info=False` so exception arguments never risk logging stored data; unhandled exceptions (including `main.py`'s `errorhandler(Exception)`) log with `exc_info=True`.

| Subsystem | Canonical `log_unexpected` scope |
|---|---|
| **Auth & Settings** | Session/Firebase lookups, firm profile strict reads (`fee payment: firm profile unreadable`) |
| **Dossiers, DAV & Parties** | Strict dossier/member/tombstone/CTag reads (`dav put strict read failed`, `dav resource read failed`, `dossier_dav_visibility`), prescription checks, strict delete guards, KYC/identity proof storage & finalize failures |
| **Notes & Agenda** | Note revision tracking/read-back (`analyse existence check failed`, `analyse read-back failed`, `note write lost its race`), task/hearing/protocol strict reads & cascade syncs |
| **Documents & Gabarits** | Ingestion, uncertainty read-backs (`document ingest: filing uncertain`), folder tree reads/creation (`default_folder_tree`), bulk move/delete, template read/version/upload cleanup, note/credit-note service reads |
| **Billing & Accounting** | Invoice creation/void/status/lateness/write-off errors, strict balance/item reads, trust & administration transactional creates/reversals/fee-payments uncertain commits, statement attachment/cleanup & financial snapshot reads |
| **MCP & Portal** | Tool read-unavailable failures (`mcp write: record unreadable`, `mcp dossier write: dossier unreadable`), upload ticket cleanup, partial commit errors (`mcp_write_partial`) |

### `log_onedrive_mirror_event(event, outcome='success', *, reason=None, **counts)` — logger `pallas.onedrive`

Strict one-way mirror (`Athena → SharePoint Option A` across three dedicated libraries `Dossiers`, `Bibliothèque`, and `Cabinet` via `MIROIR_SHAREPOINT_{DOSSIERS,BIBLIOTHEQUE,CABINET}_DRIVE_ID`, gated by `MIROIR_ONEDRIVE_ACTIF` and `miroir_onedrive_configured()`). Uses incremental `updated_at` watermarks, `pending_delete` tombstones, 3.2 MiB byte-range streaming up to 200 MiB with `42.0s` budget checkpoint/resume (`pending_upload`), and bare `file_number` folders (`Actifs/` & `Archives/` in `Dossiers`; `Gabarits/` & `Modèles/` in `Bibliothèque`; `Comptabilité/` in `Cabinet`). Carries entity IDs, action/outcome codes, HTTP status codes, and integer counts ONLY — never filenames, folder names, client names, or amounts. Client identity proofs (`pieces_identite`) and draft reconciliations are hard-excluded and never mirrored.

| `event` | Typical outcome | Notes |
|---|---|---|
| `miroir_onedrive_doc_sync` | success / failure | Dossier document mirrored/updated/renamed/moved/deduplicated (`document_id`, `dossier_id`, `action` ∈ `uploaded`\|`dedup_item`\|`dedup_hash`\|`moved_or_renamed`\|`noop`) |
| `miroir_onedrive_doc_delete` | success / failure | Dossier document mirror deleted (`document_id`, `dossier_id`, `deleted: bool`) |
| `miroir_onedrive_folder_sync` | success / failure | Dossier folder created/renamed/moved (`folder_id`, `dossier_id`, `action` ∈ `created`\|`updated`\|`noop`) |
| `miroir_onedrive_folder_delete` | success / failure | Deleted folder tree cleaned up (`dossier_id`, `folder_count`, `doc_count`) |
| `miroir_onedrive_template_sync` | success / failure | Template (`FR` / `EN`) `.docx` mirrored (`template_id`, `lang`, `action`) |
| `miroir_onedrive_template_delete` | success / failure | Template mirror removed (`template_id`, `deleted_count`) |
| `miroir_onedrive_receipt_sync` | success / failure | Admin or Trust receipt mirrored under `Comptabilité/` (library `Cabinet`) (`register`, `transaction_id`, `action`) |
| `miroir_onedrive_statement_sync` | success / failure | Completed reconciliation bank statement mirrored (`register`, `reconciliation_id`, `action`); draft reconciliations are always skipped (`reason=not_completed`) |
| `miroir_onedrive_sweep` | success / failure | Periodic catch-up cron sweep (`/taches/onedrive/sync`) counters (`dossiers`, `docs`, `templates`, `receipts`, `statements`, `errors`) |
| `miroir_onedrive_dispatch_error` | refused / failure | Best-effort Cloud Tasks enqueue failed without failing user write (`action`, `error_type`) |
| `miroir_onedrive_excluded_skipped` | refused | Hard-exclusion guard refused an identity proof (`pieces_identite`) or unsupported path (`entity_type`, `reason`) |

### `log_supernote_mirror_event(event, outcome='success', *, reason=None, **counts)` — logger `pallas.supernote`

Two-way Supernote Private Cloud sync (`services/miroir_supernote.py`, `services/miroir_supernote_fichiers.py`, `routes/taches_supernote.py`, gated by `MIROIR_SUPERNOTE_ACTIF` and `miroir_supernote_configured()`). Carries entity IDs, direction/reason codes, HTTP status codes, and integer counts ONLY — never task/note titles, details, filenames, dossier/client names, or API keys.

| `event` | Typical outcome | Notes |
|---|---|---|
| `miroir_supernote_sweep` | success / refused / failure | Periodic cron sweep (`/taches/supernote/sync`) counters (`active_dossiers`, `groups_created`, `groups_deleted`, `created_remote`, `updated_remote`, `drained_remote`, `created_local`, `updated_local`, `cancelled_local`, `conflicts`, `notes_imported`, `notes_updated`, `notes_deferred`, `briefcase_uploaded`, `briefcase_deleted`, `folders_archived`, `errors`, `remaining`) or refusal/failure `reason` (`not_configured`, `redirect_refused`, `http_*`, `network_error`, `unexpected`) |
| `miroir_supernote_task_error` | refused / failure | Per-task refusal or API error (`direction` ∈ `inbound`\|`outbound`, `reason`, optional `task_id`, `status_code`) |
| `miroir_supernote_note_error` | refused / failure | Per-notebook OCR/PDF/note ingestion error (`reason`, optional `supernote_file_id`, `note_id`, `dossier_id`, `status_code`) |
| `miroir_supernote_briefcase_error` | failure | Per-dossier briefcase PDF upload/delete/email error (`reason`, `dossier_id`, optional `status_code`) |


## Adding a new event type

1. Extend the relevant `Literal` in `utils/logging_setup.py` (or add a new helper for a new domain).
2. Document the event in this file: name, severity, helper, fields.
3. If a **security** event (`SecurityEvent`, emitted through `log_security_event`) will drive a metric or an alert: write its definition under the repo root's `monitoring/` (`metrics/<metric>.json`, and `policies/<metric>.json` for an alert) and add the metric to `SECURITY_METRICS` in `utils/deployment_inventory.py` — `tests/test_monitoring_definitions.py` then checks the file against the code (the log name, the event declared AND emitted, a policy that fires on one event), DEPLOYMENT.md §6.10's table and commands regenerate (their test says what changed), and `scripts.provision` probes it. Then create it in GCP from the file, as §6.10 says: a metric or a policy created by hand is invisible to all three. A metric on another helper's event (`log_mcp_event`, `log_auth_event`…) first needs that test widened: its declared set reads `SecurityEvent` only, and its emitter sweep only `log_security_event` calls, so it would call such an event undeclared and unemitted.


## Tracing

Distributed tracing is configured by `athena/utils/tracing_setup.py`. It uses OpenTelemetry **1.45.2** (instrumentation **0.66b2**), exports over **OTLP/gRPC to `telemetry.googleapis.com`** in production, and prints to console in dev. Auto-instrumentation covers Flask, `requests` (`firebase-admin`), and Jinja2 (`tests/test_tracing_setup.py`).

### OTLP export configuration

- **Auth via `credentials=`, never `headers=`:** `create_google_grpc_credentials()` builds per-RPC refreshing `composite_channel_credentials` (`headers=` freezes tokens after ~1 h, and `UNAUTHENTICATED` is not retryable).
- **`gcp.project_id` set explicitly:** `_build_resource()` sets `gcp.project_id` from `FIREBASE_PROJECT_ID` (tested via `test_otlp_export_reaches_a_grpc_server`), because the GCP detector does not emit it.
- **OTel native attribute keys & limits:** Spans carry up to 1024 attributes / 64 KiB values under native OTel keys (`http.method`, etc.). `OTEL_EXPORTER_OTLP_TIMEOUT: "5"` and `OTEL_EXPERIMENTAL_RESOURCE_DETECTORS: "gcp"` are set in `app.yaml` and `portail.yaml` (`OTEL_EXPORTER_OTLP_PROTOCOL` and `x-goog-user-project` are intentionally omitted).

### Sampling

- Production & dev default: **10%** (`ParentBased(TraceIdRatioBased(0.1))`).
- Override via `TRACE_SAMPLE_RATIO` (`[0.0, 1.0]`). Set temporarily to `1.0` only for short debugging sessions (`gcloud app deploy app.yaml --set-env-vars=TRACE_SAMPLE_RATIO=1.0`), then revert.

### PII controls in traces

1. **Instrumentation hooks:** Flask hooks strip query strings from `http.target` / `http.url`; `requests` hook keeps `scheme://host/path` (or `scheme://host` for `*storage.googleapis.com`).
2. **Sanitizing exporter (`_SanitizingSpanExporter`):** Strips URL query strings and recursively scrubs regex patterns from `logging_setup.RedactionFilter` across all strings, mappings, nested lists, and decoded bytes (capped at depth 16, logging ERROR if `_attributes` fails).
3. **Manual-span guard:** `span()`, `add_attributes()`, and `firestore_span()` drop `SENSITIVE_KEYS` and non-primitive object `str()` reprs, decode bytes-like values safely, and scrub remaining strings.

Never attach raw vCard/iCalendar bodies, client names, or signed URLs as span attributes.

### Trace ↔ log correlation

`ContextFilter` parses `X-Cloud-Trace-Context` into `projects/{FIREBASE_PROJECT_ID}/traces/{TRACE_ID}` in `record.trace`, linking Cloud Logging entries to Cloud Trace spans.

### Span name conventions

| Span pattern | Meaning | Example |
|---|---|---|
| `dav.<step>` | CalDAV / CardDAV handler sub-phases | `dav.parse_sync_token`, `dav.serialize_objects` |
| `mcp.request` / `mcp.tool.<name>` | JSON-RPC dispatch and tool execution | `mcp.tool.search_dossiers` |
| `template.fill` | Gabarit / note / invoice `.docx` generation | `template.fill` (`template_id`, `field_count`) |
| `trust.transaction` / `trust.reconcile` | Trust transaction & reconciliation | `trust.transaction` (no amounts) |
| `firestore.<op>.<collection>` | Explicit Firestore latency wrapper | `firestore.query.dossiers` |
| `dossier.dav_visibility` | Dossier DavX5 drain/restore batch | `dossier.dav_visibility` (`dossier_id`, `direction`, `resource_count`) |

### Standard attributes

| Attribute | Type | Set by | Meaning |
|---|---|---|---|
| `http.method`, `http.route`, `http.status_code` | string / int | Flask auto | Request summary |
| `dav.operation` | string | manual (`dav/*`) | `PROPFIND`, `REPORT`, `GET`, `PUT`, `DELETE`, `OPTIONS`, `MKCOL` |
| `dav.collection` | string | manual (`dav/*`) | `addressbook`, `calendar`, `tasks`, `dossier`, `root` |
| `dav.object_count` | int | manual (`dav.serialize_objects`) | Objects serialized in a response |
| `dav.body_size` | int | manual (`dav/*`) | Request/response payload byte count |
| `dav.conditional` | bool | manual | Whether `If-Match` / `If-None-Match` was sent |
| `dav.response_status` | int | manual | Notable HTTP response status |
| `method` | string | manual (`mcp.request`) | JSON-RPC method |
| `template_id` | string | manual (`template.fill`) | Template UUID |
| `field_count` | int | manual (`template.fill`) | Placeholders filled |
| `invoice_id` | string | manual (`template.fill`) | Invoice UUID for note d'honoraires |
| `rows_honoraire` / `rows_debours_tx` / `rows_debours_ntx` / `rows_paiement` | int | manual | Note d'honoraires table row counts (no amounts/dates/methods) |
| `dossier_id` | string | manual (`mcp.tool.*`, `trust.*`) | UUID only |
| `account_id`, `transaction_id`, `reconciliation_id` | string | manual (`trust.*`) | Accounting UUIDs |
| `cleared_count` | int | manual (`trust.reconcile`) | Cleared entries count |
| `db.system`, `db.collection`, `db.document_id` | string | `firestore_span` | `firestore`, collection, optional doc ID |

### Adding instrumentation

1. `add_attributes(...)` at handler top.
2. `with span("phase.name", attr=val):` around sub-phases.
3. `firestore_span("get"|"query"|"set", "<collection>", doc_id="...", **extra)` around Firestore I/O.
4. `@traced("name", attr=val)` for shared helpers.

Canonical example: `_handle_sync_collection` in [dav/dossier_collections.py](athena/dav/dossier_collections.py).

## IAM requirement

App Engine service accounts (`athena-pallas@appspot.gserviceaccount.com` and `portail-svc`) require:

- **`roles/logging.logWriter`** — push structured records to Cloud Logging.
- **`roles/cloudtrace.agent`** — push spans (includes `telemetry.traces.write` for `telemetry.googleapis.com`; both `telemetry.googleapis.com` and `cloudtrace.googleapis.com` must stay enabled).

Verify with:

```bash
gcloud projects get-iam-policy athena-pallas \
  --flatten="bindings[].members" \
  --filter="bindings.members:serviceAccount:athena-pallas@appspot.gserviceaccount.com" \
  --format="value(bindings.role)"
```
