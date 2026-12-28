# Deploying your own Pallas Athena instance

This guide takes you from an empty Google Cloud project to a running,
Cloudflare-fronted deployment of Pallas Athena. It is written for someone who
has **not** worked with App Engine, Firebase, or Cloudflare before, so it errs
on the side of explaining *why* a step exists.

> **New to the project?** Read [README.md](README.md) first for what the app is,
> then come back here.

---

## 0. Before you begin — permission & eligibility

**Pallas Athena is not open-source.** The [LICENSE](LICENSE) is
all-rights-reserved: the source is published for reference, and *no right to
use, copy, modify, or deploy it is granted automatically.*

You may run your own instance **only after** obtaining **prior written
permission** from the copyright holder, Jason Poirier Lavoie. Because the
application is purpose-built for legal practice and handles data subject to
professional-secrecy obligations, permission is granted **only to practising
lawyers** (e.g. members of the Barreau du Québec or another bar).

**To request permission**, email `jason@poirierlavoie.ca` with:
- your name and bar / order membership (with member number),
- the jurisdiction you practise in,
- a brief description of how you intend to use the app.

Do not deploy until you have that written consent. The rest of this guide
assumes you have it.

---

## 1. What you are deploying (and what you're signing up for)

Pallas Athena is a **deliberately single-tenant** practice manager. Adopting it
is closer to *re-provisioning and adapting* than *clone-and-run*. Three
assumptions are baked deep into the code — accept them before you start:

| Assumption | What it means for you |
|---|---|
| **One authorized user** | Exactly one email is allowed, enforced server-side ([auth.py](athena/auth.py)). There is no registration, no roles, no multi-tenancy. Supporting more than one user is a rewrite, not a setting. |
| **French-only UI** | Every label, button, and message is hardcoded French. There is no i18n layer. |
| **Québec legal domain** | Taxes (GST 5 % / QST 9.975 %), judicial deadlines (art. 83 C.p.c. + Québec holidays), court-file-number parsing, courthouse/tribunal reference data, and the CQ/CS protocol templates are Québec-specific. **Deploying as-is outside Québec produces wrong deadlines and wrong taxes.** See §13 to adapt. |

Architecture at a glance:

```
Browser / DavX5 / Claude                     Invited client (public)
        │                                              │
   Cloudflare  (TLS, WAF, Early Hints, origin secret)  │
        │                                              │
  App Engine « default »                    App Engine « portail »
  (Flask + gunicorn, F2)                    (F1, own least-privilege SA)
        │                                              │
        │                           ┌──────────────────┤
        │                           │                  │
        │                    Cloud Tasks queue   Quarantine bucket
        │                     « portail »        (client uploads)
        │                           │                  │
        └──────────┬────────────────┴──────────────────┘
                   │
  ┌────────────────┼──────────────┬──────────────┬────────────────┐
Firestore     Firestore      Firebase Storage  Firebase Auth  Secret Manager
(default)     « portail »    (documents/       (+ Phone MFA)  (9 secrets)
              (named DB)      gabarits)
```

**There are TWO App Engine services, not one**, plus a `dispatch.yaml` that
routes the portal host to the second and a `cron.yaml` carrying the scheduled
jobs, during office hours (that file is their one list;
`athena/utils/cron_schedule.py` holds their hours).
This diagram showed one until 2026-09-12, which is how an adopter learns the
`portail` service exists only when their first CI build fails deploying it.
Its infrastructure — the least-privilege service account, the quarantine
bucket, the named Firestore database, the Cloud Tasks queue and their IAM
grants — is §6.9.

---

## 2. Prerequisites

**Accounts**
- A **Google Cloud** account with billing enabled.
- A **Cloudflare** account on the **Pro plan** (≈ US$25/mo) — required for
  Early Hints. (Cloudflare Zero Trust Free is used for the Cloudflare One VPN
  perimeter in §7.1; optional for adopters.)
- A **domain name** you control (this guide uses `yourdomain.example`).
- *Optional:* a **Google Play Console** account (only for the Android TWA, §12).
- *Optional:* a **claude.ai** account (only for the MCP connector, §11).

**Local tools**
- Python **3.13**
- [`gcloud` CLI](https://cloud.google.com/sdk/docs/install)
- [`firebase` CLI](https://firebase.google.com/docs/cli) (`npm i -g firebase-tools`)
- [`uv`](https://github.com/astral-sh/uv) (only if you change dependencies)
- Node.js + npm (only if you recompile the CSS — see §15)
- `git`. **Not** a separate `pip install bcrypt`: `bcrypt` is a pinned direct
  dependency, so `pip install -r athena/requirements.txt` (§14) already brings
  it — and a `.venv` created with `--without-pip` has no `pip` to run the
  command with anyway (« No module named pip », measured on this repository's
  own venv). §6.4's recipe therefore *checks* for bcrypt instead of installing
  it blind.

---

## 3. Cost expectations (rough, low-traffic single user)

| Component | Ballpark |
|---|---|
| App Engine F2, `min_instances: 0` (as deployed) | Billed per **instance-hour** while an instance is up — until about 15 minutes after its last request —, never per request. The free tier is 28 F1-hours a day for both services together; an F2 hour counts as two. Until 2026-11-12 the crons, every 10–15 minutes, kept one instance up around the clock (about 24 F2-hours a day, measured): about US$30–42/mo after the free tier (estimate). They now run only from 9 h to 17 h (`cron.yaml`): about 14 F2-hours a day (estimated from a week of request logs), at the edge of the free tier, warm during office hours and with cold starts (about 8 s) only outside them. The exact figure: Billing → Reports |
| App Engine F2, `min_instances: 1` | one always-on instance, no cold starts: about US$30–42/mo after the free tier (estimate) |
| App Engine F1 — the **`portail` service** | a few $/mo (also `min_instances: 0`; it only moves JSON, never file bytes) |
| Firestore (native) — **two databases** | cents–low $/mo at single-user volume |
| Cloud Tasks + Cloud Scheduler | the free tier covers the queue and three Cloud Scheduler jobs per billing account; each `cron.yaml` job beyond them costs about US$0.10/mo — count its entries |
| Quarantine bucket (client uploads) | pennies/mo + egress; lifecycle purges at 90 / 365 days |
| Firebase Storage | pennies/mo + egress |
| Secret Manager | negligible |
| Artifact Registry — the deploy images (`gae-standard`) | US$0.10 per GB-month beyond 0.5 GB free. App Engine stores one image per service per deploy and never deletes them: Cloud Build / Artifact Registry cleanup policy keeps only the 10 newest deploy images per package |
| reCAPTCHA Enterprise | free tier is generous for one user |
| **Cloudflare Pro** | **~US$25/mo (required)** |
| Domain | ~US$10–20/yr |

Cloudflare Pro and (optionally) an always-on App Engine instance dominate the
bill. Everything Google-side is small at single-user scale.

---

## 4. Configuration reference

### 4.1 Environment variables

Set these in [`athena/app.yaml`](athena/app.yaml) (main service) and
[`athena/portail.yaml`](athena/portail.yaml) (portal service) for production,
and in a local `.env` (from [`.env.example`](.env.example)) for development.
**Never** put a secret in either yaml.

**Complete by derivation.** A test parses `config.py`, `client/config.py` and
`client/app.py` for every environment variable they actually read and fails if
one is absent from the tables below. **Twenty-five were missing until
2026-09-12** — the whole Microsoft Graph, Bookings and Outlook-mirror surface,
the portal's own four, and `MCP_WRITE_ENABLED`. Five of those govern
integrations an adopter cannot otherwise discover without reading `config.py`.
The MCP connector has had **no switch** since 2026-10-05: `MCP_ENABLED`,
`MCP_WRITE_ENABLED` and `MCP_COMPTABILITE_ENABLED` were removed (the lawyer's
decision), and a value of theirs left in a yaml or a `.env` is read by
nothing — to stop the connector, revoke its tokens (§11).

#### Core — boot, authentication, edge

| Variable | Required? | Default | Purpose |
|---|---|---|---|
| `ENV` | ✔ | `development` | `production` switches secret resolution to Secret Manager. Read by **both** services |
| `SECRET_KEY` → secret `flask-secret-key` | ✔ **hard** | — | Flask session signing; **app won't boot without it** |
| `FIREBASE_PROJECT_ID` | ✔ **hard** | — | Your GCP/Firebase project id. It also *builds the Secret Manager resource path*, so **nothing** — not one secret — resolves without it |
| `FIREBASE_STORAGE_BUCKET` | ✔ **hard** | — | Your Storage bucket name |
| `AUTHORIZED_USER_EMAIL` | ✔ **hard** | — | The single user; also the DAV username |
| `FIREBASE_APP_ID` | ○ | `""` | Web-app id used by the App Check bootstrap |
| `FIREBASE_API_KEY` → secret `firebase-api-key` | ○ | `""` | Public browser key (safe to expose, kept out of git) |
| `DAV_PASSWORD_HASH` → secret `dav-password-hash` | ○ (needed for DAV) | `""` | **bcrypt** hash of the DAV password |
| `RECAPTCHA_ENTERPRISE_SITE_KEY` | ○ (recommended) | `""` | App Check; **fail-open + loud warning** if unset in prod |
| `APPCHECK_DEBUG_TOKEN` | ○ | `""` | Local dev only |
| `CF_ORIGIN_SECRET` → secret `cf-origin-secret` | ○ | `""` | Edge origin check; **fail-open** if unset or unreadable — it then logs `origin_secret_disabled` once per process, which fires the alert « Sécurité — une protection est désactivée » (§6.10); §4.4 and « Paramètres → Configuration » report it too |
| `REQUIRE_MFA` | ○ | `true` | Enforce Phone MFA. Read by « Paramètres → Sécurité » to decide whether the last enrolled factor may be removed |
| `SESSION_LIFETIME_HOURS` | ○ | `12` | Server-side session lifetime |
| `RATE_LIMIT_LOGIN` | ○ | `5 per minute` | Login rate limit |
| `MCP_CANONICAL_ORIGIN` | ○ | owner domain in [config.py](athena/config.py) | OAuth issuer — **must be your domain** |
| `TRACE_SAMPLE_RATIO` | ○ | `0.1` | Trace sampling (read by `utils/tracing_setup.py`, not by `config.py`) |
| `OTEL_EXPERIMENTAL_RESOURCE_DETECTORS` | ✔ (prod) | — | `gcp`. Read by the **OpenTelemetry SDK itself**: since SDK 1.42 the resource detectors load *only* when it is set. Needed in **both** yamls — each service runs its own `tracing_setup` in its own process |
| `OTEL_EXPORTER_OTLP_TIMEOUT` | ○ (prod) | SDK default | OTLP export timeout **in seconds**. Both yamls set `5` |
| `PIP_REQUIRE_HASHES`, `PIP_NO_DEPS` | ✔ (prod) | `1`, `1` | Supply-chain: reject unhashed/out-of-band installs |

#### Firm profile — SEED and FALLBACK only

The live firm profile is edited in « Paramètres » and stored at
`settings/cabinet`. These eleven bootstrap a fresh deploy on an empty database
and are what the app falls back to if Firestore is unreadable — they are **not**
the running values once the profile has been saved once. The `portail` service
is the exception: it reads `FIRM_NAME`/`FIRM_PHONE` straight from its own yaml
and cannot reach the singleton.

| Variable | Required? | Default | Purpose |
|---|---|---|---|
| `FIRM_NAME` | ○ | `""` | **The lawyer**, not the firm — the compliance signer and the letterhead |
| `FIRM_STREET`, `FIRM_UNIT`, `FIRM_CITY`, `FIRM_POSTAL_CODE` | ○ | `""` | Address, in the app's own six-suffix shape |
| `FIRM_PROVINCE` | ○ | `QC` | ⚠ The only non-empty default here, and it disagrees with the convention every contact address in the app follows (`Québec`, spelled out). `_seed_from_env` migrates it through `apply_address_defaults`, so the stored profile is correct — but a reader of `app.yaml` sees `QC` |
| `FIRM_PHONE`, `FIRM_FAX`, `FIRM_EMAIL` | ○ | `""` | Phones are stored **E.164**; `cabinet_dict()` renders the local form |
| `GST_NUMBER`, `QST_NUMBER` | ○ | `""` | ⚠ Read at invoice creation and **snapshotted per invoice** — nothing rewrites them on an existing invoice (a brouillon's correction reaches its notes, due date and billing address only), so setting them here (or in « Paramètres ») affects **future invoices only**. **A NEW invoice charging GST or QST under an EMPTY number is REFUSED**, on the web form as through the connector — fill both in « Paramètres → Profil du cabinet » before issuing tax-bearing invoices |

#### Integrations — Microsoft Graph, Bookings, Outlook mirror

Main service only. The `portail` service has **no** `GRAPH_*` variable by
design (spec L1 §8.1 — it cannot call Graph at all).

| Variable | Required? | Default | Purpose |
|---|---|---|---|
| `GRAPH_TENANT_ID` | ○ | `""` | Entra tenant. Outbound email is off unless all four Graph values are set (`Config.graph_configured()`) |
| `GRAPH_CLIENT_ID` | ○ | `""` | The app registration |
| `GRAPH_SENDER_UPN` | ○ | `""` | The mailbox invitations and accusés are sent **from** |
| `GRAPH_SENDER_NAME` | ○ | `""` | Display name on those messages |
| `GRAPH_CLIENT_SECRET` → secret `graph-client-secret` | ○ | `""` | Resolved with `required=False`, which **swallows a PERMISSION_DENIED into `""`** — a missing accessor binding therefore turns outbound email off in silence. §6.4's grant loop covers it |
| `BOOKINGS_JURISTE_UPN` | ○ | `""` | The mailbox whose calendar is polled. **Empty short-circuits the sync** |
| `BOOKINGS_JURISTE_OBJECT_ID` | ○ | `""` | Entra user object GUID (`az ad user show --id <UPN> --query id -o tsv`) of `BOOKINGS_JURISTE_UPN` — required by Graph `onlineMeetings` and `getAllTranscripts` so the app never needs directory-wide `User.Read.All` |
| `BOOKINGS_SYNC_ACTIVE` | ○ | `true` | Kill switch for the 15-minute Bookings import (`app.yaml` ships `"false"` since Lot 2 replaced Bookings polling with `PORTAIL_RDV_ACTIF`) |
| `BOOKINGS_SUBJECT_KEYWORDS` | ○ | `Consultation` | Comma-separated. A subject matches when it **ends** with « {separator} {keyword} », case- and accent-folded — Bookings names the event `{Customer} - {Service}`, so the service name is a suffix. ⚠ An **empty** value is a total, silent outage: nothing matches, and the absence loop then flags every already-imported reservation `annulée_client`. The sync refuses to run rather than proceed |
| `BOOKINGS_SYNC_LOOKAHEAD_DAYS` | ○ | `90` | Forward window of the poll |
| `BOOKINGS_SYNC_LOOKBACK_DAYS` | ○ | `1` | Backward window of the poll |
| `BOOKINGS_DEBUG_PAYLOAD` | ○ | `false` | Predicate tuning: logs the first detected and first undetected event **at INFO** (the root logger sits at INFO in production, so DEBUG would be mute exactly where it is needed). Domains and predicate booleans only — never the subject, which embeds the client's name |
| `MIROIR_OUTLOOK_ACTIF` | ○ | `true` | Kill switch for the Athéna → Outlook mirror. `false` freezes existing mirrors in place; it does not clean them up |
| `MIROIR_OUTLOOK_LOOKAHEAD_DAYS` | ○ | `365` | The mirror's forward window — **shared** by the Athéna read and the Outlook read, which is what keeps a mirror from becoming an invisible orphan |
| `MIROIR_OUTLOOK_LOOKBACK_DAYS` | ○ | `30` | Its backward window |
| `TEAMS_REUNIONS_ACTIF` | ○ | `false` | Kill switch for Graph Teams meeting creation and post-meeting transcript/Copilot retrieval (`app.yaml` ships `"true"` after Entra & Teams Admin policies were applied; toggle to `"false"` to stop Teams creation) |
| `PORTAIL_RDV_ACTIF` | ○ | `false` | Kill switch for Lot 2 portal self-service rendez-vous (`app.yaml` and `portail.yaml` ship `"true"`): Graph free/busy projection to `portail` DB, `/rdv`, `type="rdv"` invitations, and self-serve reschedule/cancel |
| `COURRIER_ACTIF` | ○ | `false` | Kill switch for Courrier write tools (`app.yaml` ships `"false"` until Phase 6 acceptance tests pass) |
| `COURRIER_GRAPH_CLIENT_ID` | ○ | `""` | Dedicated Entra app registration for Courrier (Application mode, zero `Mail.Send`) |
| `COURRIER_GRAPH_CLIENT_SECRET` → secret `courrier-graph-client-secret` | ○ | `""` | Client secret for Courrier's Entra app registration (Secret Manager in prod, `required=False`) |
| `COURRIER_UPN` | ○ | `""` | Target mailbox UPN for Courrier (`Mail.Read`, scoped via Exchange RBAC) |
| `COURRIER_ONEDRIVE_ROOT` | ○ | `Dossiers` | Legacy personal OneDrive folder name, shown by the Courrier connection check only (direct OneDrive writes retired) |
| `MIROIR_SHAREPOINT_DOSSIERS_DRIVE_ID` | ○ | `""` | Target Microsoft Graph `driveId` (`Sites.Selected`) for the read-only SharePoint `Dossiers` library (`Actifs/` & `Archives/`) |
| `MIROIR_SHAREPOINT_BIBLIOTHEQUE_DRIVE_ID` | ○ | `""` | Target Microsoft Graph `driveId` (`Sites.Selected`) for the read-only SharePoint `Bibliothèque` library (`Gabarits/` & `Modèles/`) |
| `MIROIR_SHAREPOINT_CABINET_DRIVE_ID` | ○ | `""` | Target Microsoft Graph `driveId` (`Sites.Selected`) for the read-only SharePoint `Cabinet` library (`Comptabilité/`) |
| `MIROIR_ONEDRIVE_ACTIF` | ○ | `false` | Kill switch for the one-way `Athena → SharePoint` mirror (`app.yaml` ships `"true"` alongside the three `MIROIR_SHAREPOINT_*_DRIVE_ID` values; toggle to `"false"` to freeze the mirror in place) |
| `MIROIR_ONEDRIVE_QUEUE` | ○ | `portail` | Cloud Tasks queue name used for optional on-demand mirror events (`/taches/onedrive/event`) |
| `MIROIR_SUPERNOTE_ACTIF` | ○ | `false` | Kill switch for the two-way `Athéna <-> Supernote` To-Do sync cron (`/taches/supernote/sync`) |
| `SUPERNOTE_URL` | ○ | `""` | Base HTTPS URL of the self-hosted Supernote Private Cloud instance |
| `SUPERNOTE_CF_ACCESS_CLIENT_ID` | ○ | `""` | Cloudflare Access Service Token Client ID protecting the Supernote host |
| `SUPERNOTE_CF_ACCESS_SECRET` → secret `supernote-cf-access-secret` | ○ | `""` | Cloudflare Access Service Token Client Secret (Secret Manager in prod, `required=False`) |
| `SUPERNOTE_API_KEY` → secret `supernote-api-key` | ○ | `""` | Static `sn_...` Bearer API key on the self-hosted Supernote server (Secret Manager in prod, `required=False`) |
| `FEATURE_INTAKE` | ○ | `false` | Offers the portal's intake (dossier-opening) form when confirming a Bookings rendez-vous whose email matches no contact |

⚠ **Two Bookings settings have no environment variable at all.**
`BOOKINGS_TYPE_PAR_MOT_CLE` (keyword → hearing type) and
`BOOKINGS_TYPE_DEFAUT` are literals in
[`config.py`](athena/config.py). Publishing a new Bookings service and naming
it in `BOOKINGS_SUBJECT_KEYWORDS` **without** adding it to that map falls back
to « consultation » — logged, but only in the logs. Editing `config.py` is the
only way to change it today.

#### Invoices — the daily lateness sweep

| Variable | Required? | Default | Purpose |
|---|---|---|---|
| `FACTURES_RETARD_ACTIF` | ○ | `true` | Kill switch for the daily sweep, at 09:00 Montréal time, that marks an overdue « envoyée » invoice « en_retard » (`routes/taches_factures`, `cron.yaml`). ⚠ Defaults to `true` in `config.py`; `app.yaml` sets `"false"` or `"true"` (preview first with `python -m scripts.apercu_factures_echues`, §15). `false`: the cron answers `{"actif": false}` and reads and writes nothing |

#### The `portail` service — set in `portail.yaml`

The portal runs in its own process under its own least-privilege service
account, so it re-reads what it needs from its own yaml. `ENV`,
`FIREBASE_PROJECT_ID`, `FIREBASE_APP_ID`, `RECAPTCHA_ENTERPRISE_SITE_KEY`,
`APPCHECK_DEBUG_TOKEN`, `FIRM_NAME` and `FIRM_PHONE` are the same names as
above and must be set **again** there.

| Variable | Required? | Default | Purpose |
|---|---|---|---|
| `PORTAIL_SECRET_KEY` → secret `portail-secret-key` | ✔ **hard** (portal) | — | The portal's session key, **distinct** from the main one. The service does not boot without it |
| `PORTAIL_HOST` | ○ | ⚠ `portail.poirierlavoie.ca` — the **original owner's** host | Used to build the fallback link in every invitation email |
| `PORTAIL_BUCKET` | ○ | `{FIREBASE_PROJECT_ID}-portail-quarantaine` | Derived, so it follows your project id by itself |
| `TASKS_LOCATION` | ○ | ⚠ `northamerica-northeast1` (Montréal) | **Must equal your App Engine region** (`gcloud app describe`). It is not derived: deploy elsewhere and leave it, and every `signaler()` raises `NOT_FOUND` at finalization — a failure the portal swallows **by design** (the envelope is the durable truth), so the only symptom is lots arriving in Réception late, at the next run of the reconciliation cron (every 15 minutes during office hours, `cron.yaml`) |

### 4.2 The nine Secret Manager secrets (production)

**Nine, not four.** This section said "the four" from the day
`portail-secret-key` shipped as a fifth, `graph-client-secret` as a sixth,
`courrier-graph-client-secret` as a seventh, and `supernote-cf-access-secret` /
`supernote-api-key` as eighth and ninth —
which is the predicted behaviour of a hand-kept list, and the reason the table
below is now GENERATED from
[`athena/utils/deployment_inventory.py`](athena/utils/deployment_inventory.py)
and pinned against it by a test.

| Secret | Required for | Where the value comes from | Expected length | If absent or wrong |
|---|---|---|---|---|
| `flask-secret-key` | `default` | you mint it | entre 32 et 256 chars | l'application NE DÉMARRE PAS |
| `portail-secret-key` | `portail` | you mint it | entre 32 et 256 chars | le service « portail » NE DÉMARRE PAS |
| `firebase-api-key` | optional | a console hands it to you | entre 30 et 60 chars | la page de connexion ne peut pas initialiser Firebase |
| `dav-password-hash` | optional | computed from a password you choose | exactement 60 chars | l'authentification DAV ne peut pas réussir — DavX5 cesse de synchroniser SANS message d'erreur |
| `cf-origin-secret` | optional | you mint it | entre 32 et 128 chars | absent, vide ou illisible, le secret DÉSACTIVE le contrôle d'origine — l'accès direct à App Engine n'est plus bloqué, et origin_secret_disabled le signale par l'alerte « Sécurité — une protection est désactivée » ; présent mais différent de la Transform Rule, il fait refuser toute requête venue de Cloudflare (403) |
| `graph-client-secret` | optional | a console hands it to you | entre 20 et 256 chars | le courriel sortant est désactivé |
| `courrier-graph-client-secret` | optional | a console hands it to you | entre 20 et 256 chars | le module Courrier est désactivé |
| `supernote-cf-access-secret` | optional | a console hands it to you | entre 32 et 128 chars | la synchronisation bidirectionnelle des tâches Supernote est désactivée |
| `supernote-api-key` | optional | a console hands it to you | entre 20 et 256 chars | la synchronisation bidirectionnelle des tâches Supernote est désactivée |

Created in §6.4. `portail-secret-key` is **required for the `portail` service
to boot** — it is not optional in the way the other eight non-`flask` entries
are; the portal simply does not start without it.

The live verdict on all nine — does each resolve, is its length right, does it
carry stray whitespace or a character that cannot survive an HTTP header — is
on the **« Paramètres → Configuration »** page, and in
`python -m scripts.check_config --prod`. Both read the same table and the same
predicates as this section.

### 4.3 Owner-specific values to replace

Every value below is hardcoded to the original deployment. Replace each one,
then run the checker in §4.4 — **which names the exact value and the exact
file**, so this table deliberately does not repeat the owner's identifiers a
third time.

The table is GENERATED from `OWNER_LITERALS` and `SCAN_FILES` in
[`athena/utils/deployment_inventory.py`](athena/utils/deployment_inventory.py)
and pinned against them by a test: the « Where » column is not a claim, it is
the result of searching each scanned file for that value. It listed nine rows
until 2026-09-12 and the checker already knew of fifteen.

| Value | Where the checker finds it |
|---|---|
| GCP project id | `athena/app.yaml`, `athena/portail.yaml`, `monitoring/metrics/security_redirect_rejected.json`, `monitoring/metrics/security_control_disabled.json`, `monitoring/metrics/security_appspot_blocked.json`, `monitoring/metrics/security_request_too_large.json`, `monitoring/policies/security_appspot_blocked.json` |
| Storage bucket | `athena/app.yaml` |
| Firebase app id | `athena/app.yaml`, `athena/portail.yaml` |
| Authorized user email | `athena/app.yaml` |
| Firm name | `athena/app.yaml`, `athena/portail.yaml` |
| reCAPTCHA site key | `athena/app.yaml`, `athena/portail.yaml` |
| MCP canonical origin | `athena/app.yaml`, `athena/config.py` |
| Domain | `athena/app.yaml`, `dispatch.yaml`, `athena/config.py` |
| TWA package | `athena/main.py` |
| Portal host | `dispatch.yaml`, `athena/client/config.py` |
| Portal service account | `athena/portail.yaml` |
| Firm phone | `athena/app.yaml`, `athena/portail.yaml` |
| Firm email | `athena/app.yaml` |
| Graph tenant id | `athena/app.yaml` |
| Graph client id | `athena/app.yaml` |
| Courrier Graph client id | `athena/app.yaml` |
| SharePoint Dossiers mirror drive id | `athena/app.yaml` |
| SharePoint Bibliotheque mirror drive id | `athena/app.yaml` |
| SharePoint Cabinet mirror drive id | `athena/app.yaml` |
| Supernote host | `athena/app.yaml` |
| Supernote Cloudflare Access client id | `athena/app.yaml` |
| App Engine region | `athena/client/config.py` |

**Also carrying the owner's identity, outside the scan.** The checker looks at
deployment config only, so these are on you: the firm name, domain and contact
in [`static/legal/privacy.html`](athena/static/legal/privacy.html) and
[`terms.html`](athena/static/legal/terms.html), [README.md](README.md),
[SECURITY.md](SECURITY.md) and [LICENSE](LICENSE); the TWA package and its
SHA-256 signing fingerprint in [main.py](athena/main.py)'s `assetlinks.json`
route (only if you build the Android app, §12); and the placeholder values in
[`.env.example`](.env.example).

⚠ **The reCAPTCHA site key must be replaced *and* the old one rotated** — a
site key is public, so forking the repo hands it to everyone; and a fork that
keeps it is sending App Check attestations against someone else's key.

### 4.4 Verify your configuration

A helper script checks required vars, warns on disabled fail-open controls, and
flags any owner-default literal you forgot to replace:

```bash
cd athena
python -m scripts.check_config          # uses ENV from your shell/.env
python -m scripts.check_config --prod   # force the production ruleset
```

**And a second one checks the INFRASTRUCTURE**, which the first never
looked at — it reads env vars, secrets and committed files, but knows nothing
about whether the queue exists or the firewall lets your own cron through:

```bash
cd athena
python -m scripts.provision --project $PROJECT                  # état + plan
python -m scripts.provision --project $PROJECT --plan-seulement # le plan seul
python -m scripts.provision --project $PROJECT --json           # pour une machine
```

It **never mutates anything**, and that is structural rather than promised:
every command it runs comes from a table whose verbs are restricted, by
allowlist, to `describe` / `list` / `get-iam-policy` — a test enforces it.
There is deliberately no `--apply`.

`--project` is **required and never inherited** from `gcloud config`: a stale
active project is how you inspect — or provision — inside someone else's.
The region is not asked for; it is read from the App Engine application,
which is authoritative because its region is permanent.

Exit codes, and the distinct `2` matters — a CI that conflates « go click in a
console » with « something is broken » ends up ignoring both:

| Code | Meaning |
|---|---|
| `0` | everything detectable is in place |
| `1` | **drift** — a resource exists and contradicts what the code expects |
| `2` | work remains: not yet provisioned, console-only, or not verifiable |

⚠ **A failed probe reports `inconnu`, never « absent ».** `gcloud` missing,
stale credentials, a disabled API — none of those say anything about the
resource, and reporting an absence would send you to provision what is
already there. The first real run proved the rule before it was ever tested:
`subprocess` on Windows resolves only `.exe`, never the SDK's `gcloud.CMD`,
so ten present resources came back « not verified » instead of « missing ».

---

## 5. Order of operations (read this before running anything)

**Three of these are irreversible**, and no later step can undo them: the App
Engine region (3), the default Firestore database's location (4), and — once
the portal is provisioned — the named `portail` database's. Everything else
can be re-run.

**Four are order-sensitive**, and each fails in its own way: indexes before the
first deploy (5), or a query silently returns an empty list while it builds;
the firewall's `0.1.0.2/32` allow **before** the default-deny (12), or you cut
off your own cron and queue; the Cloudflare Transform Rule (12) **before** the
origin secret gets a VALUE (13), or the site answers 403 everywhere with no
deploy to explain it; and the storage bucket before its rules (8).

⚠ **That third one was wrong in this very list until 2026-09-13** — the
preamble warned about the order while the numbered steps put the secrets at 6
and Cloudflare at 12, which is the trap itself. It is split now, and the split
is the honest shape: an empty *container* is inert, a *version* is what arms
the check.

0. **Authenticate** — `gcloud auth login`, `gcloud auth
   application-default login` (the ADC the scripts of §9 use), and
   `firebase login`. This step did not exist in this document until
   2026-09-12: §6.1 opened straight on `gcloud projects create`, and §9 later
   referenced credentials nothing had told you to obtain. Note that
   `.firebaserc` is gitignored and absent, so **every `firebase` command needs
   an explicit `--project`**.
1. Create GCP project + enable billing, then `gcloud config set project
   $PROJECT` (it cannot be selected before it exists — every command below
   also takes `--project=$PROJECT` explicitly, which is the safer habit: a
   stale active project is how you provision into someone else's)
2. Enable required APIs
3. **Create the App Engine app — the region choice is PERMANENT** (§6.2)
4. Create Firestore in native mode (same region)
5. **Deploy indexes + rules — BEFORE the first code deploy** (§6.3). Until an
   index finishes building, the query it serves fails and the view silently
   shows an empty list.
6. Create the seven empty secret containers + grant IAM, then write **six** of
   the seven VALUES (§6.4). The origin secret's value is deliberately NOT one of
   them — it waits for 13. An empty container is harmless: `config._secret`
   resolves an optional secret with no version to `""`, and
   `_enforce_origin_secret` reads that as « disabled »
7. Firebase Auth: create the single user + enroll Phone MFA (§6.5)
8. Storage bucket **then its rules** (§6.6) — the bucket must exist first
9. App Check + reCAPTCHA (§6.7)
10. Provision the `portail` service (§6.9 steps 1–5, 7 and 9) — the first CI
    build deploys it and fails without its service account — then the first
    deploy + smoke test (§8); §6.9's end-to-end test waits for step 12
11. Seed reference data (§9)
12. Cloudflare edge (§7) — DNS cutover, Full (Strict), the firewall, and the
    zone-wide **Transform Rule** that injects `X-Origin-Auth`. Can be prepared
    in parallel, but it lands here. **Prove the rule fires** with Cloudflare's
    request tracer before going on; do not infer it
13. **Arm the origin secret** — only NOW write `cf-origin-secret`'s first
    version (§6.4). Earlier, you arm the application against a header nobody
    sends, and with `min_instances: 0` the instances recycle by themselves —
    so the site starts answering **403 on every path with no deploy to
    blame**, including the login page you would use to investigate. The value
    takes effect as instances recycle; redeploy if you want it immediate.
    The `portail` service arms ITS check only once `portail-svc` may read
    the secret (the commented grant in §6.4) — grant it after the tracer
    shows the rule firing on the portal host as well
14. **Security alerts** (§6.10) — from the repo's `monitoring/` files: the
    counters first, then, once their descriptors exist, the policies with
    your notification channel. Earlier, `security_control_disabled` fires on
    every fresh instance
15. Optional: DavX5 (§10), MCP (§11), Android TWA (§12)

---

## 6. Google Cloud & Firebase provisioning

Throughout, set `PROJECT=your-project-id` and substitute your own values.

### 6.1 Project, billing, APIs

```bash
gcloud projects create $PROJECT --name="Pallas Athena"
gcloud billing projects link $PROJECT --billing-account=XXXXXX-XXXXXX-XXXXXX
firebase projects:addfirebase $PROJECT

gcloud services enable \
  appengine.googleapis.com firestore.googleapis.com \
  secretmanager.googleapis.com cloudbuild.googleapis.com \
  iam.googleapis.com iamcredentials.googleapis.com \
  firebase.googleapis.com firebaseappcheck.googleapis.com \
  firebaserules.googleapis.com firebasestorage.googleapis.com \
  storage.googleapis.com identitytoolkit.googleapis.com \
  recaptchaenterprise.googleapis.com logging.googleapis.com \
  cloudtrace.googleapis.com telemetry.googleapis.com \
  monitoring.googleapis.com cloudtasks.googleapis.com \
  cloudscheduler.googleapis.com \
  --project=$PROJECT
```

**This list said twelve until 2026-09-12 and omitted six**, of which
`cloudscheduler` breaks an adopter's very first CI
build — `cloudbuild.yaml` deploys `cron.yaml` unconditionally, as its
**fourth** step, so the failure lands after `default`, `portail` and
`dispatch` have already gone out. `monitoring.googleapis.com` joined it on
2026-11-08 with the security alerts of §6.10. The block above and the table
below are both GENERATED from
[`athena/utils/deployment_inventory.py`](athena/utils/deployment_inventory.py)
and pinned against it by a test, so an API added to the code announces
itself here or the suite goes red.

| API | Why it is required | Who calls it |
|---|---|---|
| `appengine.googleapis.com` | Les deux services App Engine y tournent. | app.yaml, portail.yaml |
| `firestore.googleapis.com` | La base par défaut ET la base NOMMÉE « portail » — ce sont deux bases du même service. | models/, client/services/invitations.py |
| `secretmanager.googleapis.com` | Les neuf secrets de §4.2. Sans elle, `config.py` lève à l'import et le service ne démarre pas du tout. | config.py, client/config.py |
| `cloudbuild.googleapis.com` | Le déclencheur qui exécute la suite puis déploie. | cloudbuild.yaml |
| `iam.googleapis.com` | Les liaisons de rôles que §6.4 pose. | les commandes de §6.4 |
| `iamcredentials.googleapis.com` | L'API `signBlob`. Sans elle l'auto-impersonation échoue et AUCUN URL signé n'est produit — en silence, et en PRODUCTION seulement : en local une clé de compte de service signe sur place, donc ce chemin n'est jamais emprunté avant le déploiement. | models/document.sign_blob_url, models/doc_template |
| `firebase.googleapis.com` | La gestion du projet Firebase. | la CLI firebase |
| `firebaseappcheck.googleapis.com` | App Check, qui vérifie l'attestation des requêtes HTMX. | security.py |
| `firebaserules.googleapis.com` | Le déploiement des règles Firestore et Storage. Sans elle `firebase deploy --only firestore:rules,storage` échoue — et ces règles SONT le refus par défaut qui couvre chaque collection. | firestore.rules, storage.rules |
| `firebasestorage.googleapis.com` | Le seau par défaut de Firebase Storage et ses règles. | firebase-admin.storage |
| `storage.googleapis.com` | L'API JSON de GCS elle-même : URL signés, sessions reprenables, ingestion par rewrite, composition du ZIP d'un dossier de classement. `firebasestorage` gère le seau ; c'est celle-ci qui déplace les octets. | google-cloud-storage |
| `identitytoolkit.googleapis.com` | Firebase Auth — la session, la MFA, et le lien courriel du portail. | auth.py, client/routes.py |
| `recaptchaenterprise.googleapis.com` | Le fournisseur d'attestation d'App Check. | security.py, base.html |
| `logging.googleapis.com` | Le journal structuré, par `CloudLoggingHandler`. Sans elle, il ne reste aucune trace agrégée de ce que la production a fait. | utils/logging_setup.py |
| `cloudtrace.googleapis.com` | Doit rester activée À CÔTÉ de `telemetry` : la note de migration de Google est explicite — désactiver Cloud Trace fait JETER les traces envoyées à l'API Telemetry, en silence. C'est aussi elle qui sert la LECTURE des traces. | utils/tracing_setup.py, la console |
| `telemetry.googleapis.com` | La destination OTLP des spans depuis le 2026-07-30. | utils/tracing_setup.py |
| `monitoring.googleapis.com` | Les politiques d'alerte de sécurité de §6.10 et le canal qui écrit au juriste. Sans elle aucune alerte ne se crée, et la sonde de ces politiques lit « inconnu ». | DEPLOYMENT.md §6.10, scripts/provision.py |
| `cloudtasks.googleapis.com` | La file « portail » par laquelle le service public signale. | client/services/taches.py |
| `cloudscheduler.googleapis.com` | EXIGÉE par `gcloud app deploy cron.yaml`. Son absence fait échouer cette étape sur `SERVICE_DISABLED`, et `cloudbuild.yaml` la place en QUATRIÈME : l'échec arrive donc APRÈS que `default`, `portail` et `dispatch` sont déployés. La première construction d'un adoptant se termine rouge sur un déploiement à moitié fait. | cloudbuild.yaml, cron.yaml |

**`telemetry.googleapis.com` is where spans are now sent** (OTLP, since
2026-07-30 — see `athena/OBSERVABILITY.md`). **`cloudtrace.googleapis.com` must
stay enabled alongside it**, and that is not redundancy: Google's own migration
note is explicit that "if you disable the Cloud Trace API, then Google Cloud
Observability discards trace data you send to the Telemetry API" — silently.
Trace *reading* (the console, the log-entry « View trace » link) is also still
served by the Cloud Trace API.

No IAM change accompanied the migration: `roles/telemetry.tracesWriter` grants
only `telemetry.traces.write`, which `roles/cloudtrace.agent` already carries —
and both service accounts (`$PROJECT@appspot` and `portail-svc`) hold it. If
spans stop arriving with `PERMISSION_DENIED`, that assumption is the first
thing to re-verify.

### 6.2 App Engine app — choose the region carefully (permanent)

```bash
gcloud app create --region=northamerica-northeast1 --project=$PROJECT
```

The original deploys to `northamerica-northeast1` (Montréal). **You cannot
change an App Engine app's region later** — pick the region closest to you and
your data-residency obligations before running this. Firestore should use the
same region (next step).

### 6.3 Firestore (native mode) + indexes + rules

```bash
gcloud firestore databases create \
  --location=northamerica-northeast1 --type=firestore-native --project=$PROJECT

# From the repo root (firebase.json points at the root rule/index files).
# NOTE: storage rules are NOT deployed here — the bucket does not exist yet.
# They go in §6.6, right after you create it.
firebase deploy --only firestore:indexes,firestore:rules --project $PROJECT
```

- **Native mode**, not Datastore mode.
- The rules are intentional **deny-all** — all access is through the Admin SDK
  and signed URLs, which bypass rules. This is also what stops a self-signed-up
  Firebase account from reading your data.
- `firestore.indexes.json` contains the composite indexes (dashboard
  aggregations, cursor-paginated lists, the protocol-steps collection group).
  **They must finish building before you send real traffic.** There is no
  « done » signal from the CLI; watch Firebase console → Firestore → Indexes
  until every one reads **Enabled**.
- ⚠ **The storage rules moved to §6.6.** Until 2026-09-12 this command carried
  `,storage`, which asks the Firebase CLI to deploy rules for a bucket §6.6 has
  not created yet. Doing it in the documented order is strictly safer;
  *whether* the combined form hard-errors or silently no-ops on a project with
  no default bucket has not been tested here, and would need a fresh project to
  settle.

### 6.4 Secret Manager + IAM

**Everything in this section below the IAM grants is GENERATED** from
`athena/utils/deployment_inventory.gcloud_recipe()` and pinned against it by
`athena/tests/test_deployment_inventory.py`. It is therefore the *same*
recipe the « Paramètres → Configuration » page renders beside each secret for
every later rotation — the doc and the page cannot drift, which is the whole
reason the shared table exists. Do not hand-edit the command blocks; change
the function.

The comments inside the blocks are in **French**. That is not an oversight:
they are the very strings the French settings page renders, generated rather
than translated. A second, English copy is exactly the thing that would drift.

> **What the previous version of this section got wrong**, kept here because
> each defect is instructive. It ran `hashpw(b'YOUR_DAV_PASSWORD', …)`, which
> deposits the **plaintext DAV password** in `~/.bash_history`. Every line
> said `gcloud secrets create --data-file=-` — correct on a first deploy, and
> wrong for every rotation since, where the secret already exists and `create`
> fails in a way that reads like a platform fault. And every line ended in
> `| tr -d '\n'` to mop up a newline `sys.stdout.write` never emits, which
> teaches a superstition instead of the rule.

> **The rule itself is one sentence: nothing in the pipeline may emit a
> trailing newline.** `gcloud secrets versions add --data-file=-` stores the
> payload **byte for byte**, and nothing in `config.py` strips it (`_secret` →
> `_from_secret_manager` decodes and returns as-is). So `printf '%s'` and
> `sys.stdout.write` are safe; `echo`, `print()` and a heredoc are not. For
> `cf-origin-secret` one stray byte is site-wide downtime — `security.py`'s
> `hmac.compare_digest` compares the stored value against a header a
> Cloudflare Transform Rule injects, and **a rule cannot emit a newline**, so
> every request answers 403. `dav-password-hash` has the same trap for a
> different reason: a 61-byte hash never matches the 60 bytes `checkpw`
> recomputes, and DavX5 then fails **silently**.

> ⚠ **bash only — and on Windows that is a measurement, not a preference.**
> Measured on the maintainer's Windows 11 machine, 2026-09-11.
>
> **Git Bash works.** `printf '%s' "$V" | <native exe>` delivers exactly the
> bytes held in `$V` — 3 for `abc`, 43 for a 43-character token. The negative
> control is what makes that mean something: `echo`, a heredoc and a
> here-string each deliver one byte MORE, and the extra byte is a bare `\n`,
> so the MSYS→native pipe performs no LF↔CRLF translation either. Verified
> across all 256 byte values, at 200 KB, and into gcloud's own
> `files.ReadStdinBytes()`. On that machine `gcloud` resolves to a POSIX
> launcher, never to `gcloud.cmd`, so `cmd.exe` is not in the chain — check
> yours with `file $(command -v gcloud)`.
>
> ⚠ **But `python3` is a trap on Windows, and it fails SILENTLY.** It is
> present on PATH as a Microsoft Store App Execution Alias that exits 49 and
> writes nothing, so `command -v python3` SUCCEEDS while the interpreter is
> broken. Found by running this section for real against a throwaway secret on
> 2026-09-11: the generated value came out EMPTY, and only the length
> comparison stopped an empty `cf-origin-secret` from being written — which
> would have silently disabled the entire origin check. Every block below
> therefore resolves the interpreter by TRYING it, never by looking for it.
>
> **PowerShell does not work, and it is worse than a stray newline.** `abc`
> arrives at a NATIVE executable as **8 bytes** — `ef bb bf 61 62 63 0d 0a`.
> But on Windows `gcloud` is itself a `.ps1` that re-pipes (`gcloud.ps1:118`,
> `$input | & "$exe_path"`), so the payload is terminated TWICE. Measured end
> to end through the real `gcloud` into a real Secret Manager on 2026-09-11:
> ten ASCII characters were stored as **16 bytes**,
> `efbbbf 6162636465666768696a 0d 0d 0a` — the BOM, the payload, then the CR
> left over from the first hop followed by the second hop's CRLF. Three
> mechanisms, not one: a CRLF appended once per pipeline OBJECT (unconditional, in every
> idiom tested, including native→native and including when the upstream
> program emitted nothing); a 3-byte BOM prepended, which comes from
> `[Console]::InputEncoding`; and `$OutputEncoding` re-encoding the payload —
> Windows PowerShell 5.1 defaults it to **ASCII** (code page 20127), so an
> accented character silently becomes `?`. That last one corrupts the
> CONTENT, not just the tail. PowerShell 7 was not installed and therefore
> not measured; do not assume it is safe.
>
> **Google Cloud Shell remains a good second venue** — a clean Linux
> userland, no trace on your own disk, reachable from a phone. What it does
> NOT buy is better audit attribution: a local `gcloud` authenticated as you
> already writes as you. This document claimed otherwise until 2026-09-11.
> The audit log settles it — `cf-origin-secret` version 1 was written from a
> Windows laptop by the local CLI and Cloud Audit attributed it to the
> practitioner, as it did for 26 of 26 human secret writes over 400 days.

**First, create the nine empty containers.** `gcloud secrets create` without
`--data-file` makes the container and no version; the first version is written
by the per-secret blocks below.

```bash
REGION=northamerica-northeast1   # the SAME region as §6.2

for s in flask-secret-key portail-secret-key firebase-api-key dav-password-hash cf-origin-secret graph-client-secret courrier-graph-client-secret supernote-cf-access-secret supernote-api-key; do
  gcloud secrets create $s --project=$PROJECT \
    --replication-policy=user-managed --locations=$REGION
done
```

> **Replication is permanent per secret.** `user-managed` pinned to the App
> Engine region keeps the payloads in one jurisdiction, which for a law
> practice is a data-residency question rather than a preference.
> `--replication-policy=automatic` is the alternative and cannot be changed
> afterwards — you would have to create a new secret under a new name.

**Then write the first version of each.** These are the same commands the
Configuration page renders for a rotation; on a rotation you run only these,
never the `create` above — and for `cf-origin-secret`, as the first of the
three steps of its rotation note (below the IAM grants): the same value in
the Transform Rule, then both services redeployed.

#### `flask-secret-key` — Clé de signature des sessions Flask

If this value is wrong or absent: l'application NE DÉMARRE PAS.

```bash
# 1. Résoudre l'interpréteur en l'ESSAYANT, jamais en le cherchant. Sur Windows, `python3` est un raccourci du Microsoft Store : il EXISTE sur le PATH et sort en code 49 sans rien produire, si bien qu'un `command -v` le choisirait et que la valeur engendrée serait vide.
PY=""; for c in python3 python py; do "$c" -c '' >/dev/null 2>&1 && { PY=$c; break; }; done
if [ -n "$PY" ]; then
  printf 'interpréteur : %s\n' "$PY"
else
  printf 'aucun interpréteur Python utilisable — REFUSER\n'
fi

# 2. Frapper une valeur neuve. `sys.stdout.write` plutôt que `print` par discipline : aucune ligne de cette recette n'émet de saut de ligne. Et `secrets` plutôt qu'un tirage depuis `/dev/urandom` : c'est le générateur cryptographique de la bibliothèque standard, ce qui vaut de dépendre d'un interpréteur.
VALEUR=$("$PY" -c 'import secrets, sys; sys.stdout.write(secrets.token_urlsafe(32))')

# 3. Voir ce qui a réellement été saisi. Les crochets rendent visible une espace de tête ou de queue, qu'aucune console ne montre autrement.
printf '[%s]\n' "$VALEUR"

# 4. Mesurer, puis écrire SEULEMENT si la longueur est entre 32 et 256 octets. La mesure est une GARDE, pas un avis : la commande d'écriture vit DANS le `if`, donc coller le bloc entier ne peut pas écrire une valeur que la mesure vient de refuser. `printf` est une primitive du shell, donc la valeur ne devient l'argument d'aucun processus ; `--data-file=-` plutôt que `--data=`, qui la déposerait dans `ps` ; et `versions add`, jamais `secrets create` — le secret existe déjà.
N=$(printf '%s' "$VALEUR" | wc -c | tr -d ' ')
if [ "$N" -ge 32 ] && [ "$N" -le 256 ]; then
  VERSION=$(printf '%s' "$VALEUR" | gcloud secrets versions add flask-secret-key \
    --project=$PROJECT --data-file=- --format='value(name)')
  printf 'écrit : %s octets, version %s\n' "$N" "${VERSION##*/}"
else
  VERSION=""
  printf "longueur %s octets — ÉCRITURE ANNULÉE, rien n'a été écrit\n" "$N"
fi

# 5. Effacer la variable de la session.
unset VALEUR

# 6. Relire LA VERSION QU'ON VIENT D'ÉCRIRE — jamais `latest`. Si l'écriture avait échoué, `latest` désignerait la version précédente, qui a toutes les chances d'être de bonne longueur puisqu'elle fonctionnait : l'après-vol rassurerait alors sur une écriture qui n'a pas eu lieu.
if [ -z "$VERSION" ]; then
  printf 'aucune version écrite — rien à relire\n'
else
  N=$(gcloud secrets versions access "${VERSION##*/}" --secret=flask-secret-key \
    --project=$PROJECT | wc -c | tr -d ' ')
  if [ "$N" -ge 32 ] && [ "$N" -le 256 ]; then
    printf 'relu : %s octets — conforme\n' "$N"
  else
    printf 'relu : %s octets — NE CORRESPOND PAS\n' "$N"
  fi
fi
```

#### `portail-secret-key` — Clé de session du service « portail »

If this value is wrong or absent: le service « portail » NE DÉMARRE PAS.

```bash
# 1. Résoudre l'interpréteur en l'ESSAYANT, jamais en le cherchant. Sur Windows, `python3` est un raccourci du Microsoft Store : il EXISTE sur le PATH et sort en code 49 sans rien produire, si bien qu'un `command -v` le choisirait et que la valeur engendrée serait vide.
PY=""; for c in python3 python py; do "$c" -c '' >/dev/null 2>&1 && { PY=$c; break; }; done
if [ -n "$PY" ]; then
  printf 'interpréteur : %s\n' "$PY"
else
  printf 'aucun interpréteur Python utilisable — REFUSER\n'
fi

# 2. Frapper une valeur neuve. `sys.stdout.write` plutôt que `print` par discipline : aucune ligne de cette recette n'émet de saut de ligne. Et `secrets` plutôt qu'un tirage depuis `/dev/urandom` : c'est le générateur cryptographique de la bibliothèque standard, ce qui vaut de dépendre d'un interpréteur.
VALEUR=$("$PY" -c 'import secrets, sys; sys.stdout.write(secrets.token_urlsafe(32))')

# 3. Voir ce qui a réellement été saisi. Les crochets rendent visible une espace de tête ou de queue, qu'aucune console ne montre autrement.
printf '[%s]\n' "$VALEUR"

# 4. Mesurer, puis écrire SEULEMENT si la longueur est entre 32 et 256 octets. La mesure est une GARDE, pas un avis : la commande d'écriture vit DANS le `if`, donc coller le bloc entier ne peut pas écrire une valeur que la mesure vient de refuser. `printf` est une primitive du shell, donc la valeur ne devient l'argument d'aucun processus ; `--data-file=-` plutôt que `--data=`, qui la déposerait dans `ps` ; et `versions add`, jamais `secrets create` — le secret existe déjà.
N=$(printf '%s' "$VALEUR" | wc -c | tr -d ' ')
if [ "$N" -ge 32 ] && [ "$N" -le 256 ]; then
  VERSION=$(printf '%s' "$VALEUR" | gcloud secrets versions add portail-secret-key \
    --project=$PROJECT --data-file=- --format='value(name)')
  printf 'écrit : %s octets, version %s\n' "$N" "${VERSION##*/}"
else
  VERSION=""
  printf "longueur %s octets — ÉCRITURE ANNULÉE, rien n'a été écrit\n" "$N"
fi

# 5. Effacer la variable de la session.
unset VALEUR

# 6. Relire LA VERSION QU'ON VIENT D'ÉCRIRE — jamais `latest`. Si l'écriture avait échoué, `latest` désignerait la version précédente, qui a toutes les chances d'être de bonne longueur puisqu'elle fonctionnait : l'après-vol rassurerait alors sur une écriture qui n'a pas eu lieu.
if [ -z "$VERSION" ]; then
  printf 'aucune version écrite — rien à relire\n'
else
  N=$(gcloud secrets versions access "${VERSION##*/}" --secret=portail-secret-key \
    --project=$PROJECT | wc -c | tr -d ' ')
  if [ "$N" -ge 32 ] && [ "$N" -le 256 ]; then
    printf 'relu : %s octets — conforme\n' "$N"
  else
    printf 'relu : %s octets — NE CORRESPOND PAS\n' "$N"
  fi
fi
```

#### `firebase-api-key` — Clé d'API navigateur Firebase

If this value is wrong or absent: la page de connexion ne peut pas initialiser Firebase.

```bash
# 1. Coller la valeur remise par la console, puis Entrée. Rien ne s'affiche : `-s` la tait, et `IFS=` empêche le shell de manger les blancs — s'il y en a, on veut les VOIR, pas les perdre en silence. ⚠ `read` ne retient que la PREMIÈRE LIGNE : les sept secrets sont d'une seule ligne par construction, donc un collage multiligne signifie qu'on a collé la mauvaise chose — et le collage tronqué a l'air complet à l'écran. C'est la mesure qui l'attrape, pas l'œil.
IFS= read -rs VALEUR

# 2. Voir ce qui a réellement été saisi. Les crochets rendent visible une espace de tête ou de queue, qu'aucune console ne montre autrement.
printf '[%s]\n' "$VALEUR"

# 3. Mesurer, puis écrire SEULEMENT si la longueur est entre 30 et 60 octets. La mesure est une GARDE, pas un avis : la commande d'écriture vit DANS le `if`, donc coller le bloc entier ne peut pas écrire une valeur que la mesure vient de refuser. `printf` est une primitive du shell, donc la valeur ne devient l'argument d'aucun processus ; `--data-file=-` plutôt que `--data=`, qui la déposerait dans `ps` ; et `versions add`, jamais `secrets create` — le secret existe déjà.
N=$(printf '%s' "$VALEUR" | wc -c | tr -d ' ')
if [ "$N" -ge 30 ] && [ "$N" -le 60 ]; then
  VERSION=$(printf '%s' "$VALEUR" | gcloud secrets versions add firebase-api-key \
    --project=$PROJECT --data-file=- --format='value(name)')
  printf 'écrit : %s octets, version %s\n' "$N" "${VERSION##*/}"
else
  VERSION=""
  printf "longueur %s octets — ÉCRITURE ANNULÉE, rien n'a été écrit\n" "$N"
fi

# 4. Effacer la variable de la session.
unset VALEUR

# 5. Relire LA VERSION QU'ON VIENT D'ÉCRIRE — jamais `latest`. Si l'écriture avait échoué, `latest` désignerait la version précédente, qui a toutes les chances d'être de bonne longueur puisqu'elle fonctionnait : l'après-vol rassurerait alors sur une écriture qui n'a pas eu lieu.
if [ -z "$VERSION" ]; then
  printf 'aucune version écrite — rien à relire\n'
else
  N=$(gcloud secrets versions access "${VERSION##*/}" --secret=firebase-api-key \
    --project=$PROJECT | wc -c | tr -d ' ')
  if [ "$N" -ge 30 ] && [ "$N" -le 60 ]; then
    printf 'relu : %s octets — conforme\n' "$N"
  else
    printf 'relu : %s octets — NE CORRESPOND PAS\n' "$N"
  fi
fi
```

#### `dav-password-hash` — Empreinte bcrypt du mot de passe DAV

If this value is wrong or absent: l'authentification DAV ne peut pas réussir — DavX5 cesse de synchroniser SANS message d'erreur.

```bash
# 1. Résoudre l'interpréteur en l'ESSAYANT, jamais en le cherchant. Sur Windows, `python3` est un raccourci du Microsoft Store : il EXISTE sur le PATH et sort en code 49 sans rien produire, si bien qu'un `command -v` le choisirait et que la valeur engendrée serait vide.
PY=""; for c in python3 python py; do "$c" -c '' >/dev/null 2>&1 && { PY=$c; break; }; done
if [ -n "$PY" ]; then
  printf 'interpréteur : %s\n' "$PY"
else
  printf 'aucun interpréteur Python utilisable — REFUSER\n'
fi

# 2. Vérifier que bcrypt est présent DANS cet interpréteur — et non ailleurs. L'ancienne ligne `-m pip install` ne marche pas partout : le venv de ce dépôt n'a pas `pip` du tout (« No module named pip », mesuré), et bcrypt y est déjà puisque c'est une dépendance épinglée. On constate donc au lieu d'installer à l'aveugle.
"$PY" -c 'import bcrypt' 2>/dev/null && printf 'bcrypt : présent\n' || printf 'bcrypt ABSENT de cet interpréteur — à installer avant de continuer\n'

# 3. Calculer l'empreinte. Le mot de passe n'est jamais un argument ni une variable — `getpass` le lit du terminal. L'EMPREINTE, elle, peut vivre dans une variable : c'est un condensé, et c'est ce qui permet de la mesurer AVANT de l'écrire, contrôle que la forme fusionnée précédente ne pouvait pas offrir.
EMPREINTE=$("$PY" -c 'import bcrypt, getpass, sys; sys.stdout.write(bcrypt.hashpw(getpass.getpass("Mot de passe DAV : ").encode(), bcrypt.gensalt()).decode())')

# 4. Mesurer, puis écrire SEULEMENT si la longueur est exactement 60. Une empreinte de 61 octets n'égalera jamais les 60 que `bcrypt.checkpw` recalcule, et DavX5 cesse alors de synchroniser sans un mot.
N=$(printf '%s' "$EMPREINTE" | wc -c | tr -d ' ')
if [ "$N" -eq 60 ]; then
  VERSION=$(printf '%s' "$EMPREINTE" | gcloud secrets versions add dav-password-hash \
    --project=$PROJECT --data-file=- --format='value(name)')
  printf 'écrit : %s octets, version %s\n' "$N" "${VERSION##*/}"
else
  VERSION=""
  printf "longueur %s octets — ÉCRITURE ANNULÉE, rien n'a été écrit\n" "$N"
fi

# 5. Effacer l'empreinte de la session.
unset EMPREINTE

# 6. Relire LA VERSION QU'ON VIENT D'ÉCRIRE — jamais `latest`, qui désignerait la version précédente si l'écriture avait échoué et rassurerait donc à tort.
if [ -z "$VERSION" ]; then
  printf 'aucune version écrite — rien à relire\n'
else
  N=$(gcloud secrets versions access "${VERSION##*/}" --secret=dav-password-hash \
    --project=$PROJECT | wc -c | tr -d ' ')
  if [ "$N" -eq 60 ]; then
    printf 'relu : %s octets — conforme\n' "$N"
  else
    printf 'relu : %s octets — NE CORRESPOND PAS\n' "$N"
  fi
fi
```

#### `cf-origin-secret` — Secret d'origine Cloudflare

If this value is wrong or absent: absent, vide ou illisible, le secret DÉSACTIVE le contrôle d'origine — l'accès direct à App Engine n'est plus bloqué, et origin_secret_disabled le signale par l'alerte « Sécurité — une protection est désactivée » ; présent mais différent de la Transform Rule, il fait refuser toute requête venue de Cloudflare (403).

```bash
# 1. Résoudre l'interpréteur en l'ESSAYANT, jamais en le cherchant. Sur Windows, `python3` est un raccourci du Microsoft Store : il EXISTE sur le PATH et sort en code 49 sans rien produire, si bien qu'un `command -v` le choisirait et que la valeur engendrée serait vide.
PY=""; for c in python3 python py; do "$c" -c '' >/dev/null 2>&1 && { PY=$c; break; }; done
if [ -n "$PY" ]; then
  printf 'interpréteur : %s\n' "$PY"
else
  printf 'aucun interpréteur Python utilisable — REFUSER\n'
fi

# 2. Frapper une valeur neuve. `sys.stdout.write` plutôt que `print` par discipline : aucune ligne de cette recette n'émet de saut de ligne. Et `secrets` plutôt qu'un tirage depuis `/dev/urandom` : c'est le générateur cryptographique de la bibliothèque standard, ce qui vaut de dépendre d'un interpréteur.
VALEUR=$("$PY" -c 'import secrets, sys; sys.stdout.write(secrets.token_urlsafe(32))')

# 3. Voir ce qui a réellement été saisi. Les crochets rendent visible une espace de tête ou de queue, qu'aucune console ne montre autrement.
printf '[%s]\n' "$VALEUR"

# 4. Mesurer, puis écrire SEULEMENT si la longueur est entre 32 et 128 octets. La mesure est une GARDE, pas un avis : la commande d'écriture vit DANS le `if`, donc coller le bloc entier ne peut pas écrire une valeur que la mesure vient de refuser. `printf` est une primitive du shell, donc la valeur ne devient l'argument d'aucun processus ; `--data-file=-` plutôt que `--data=`, qui la déposerait dans `ps` ; et `versions add`, jamais `secrets create` — le secret existe déjà.
N=$(printf '%s' "$VALEUR" | wc -c | tr -d ' ')
if [ "$N" -ge 32 ] && [ "$N" -le 128 ]; then
  VERSION=$(printf '%s' "$VALEUR" | gcloud secrets versions add cf-origin-secret \
    --project=$PROJECT --data-file=- --format='value(name)')
  printf 'écrit : %s octets, version %s\n' "$N" "${VERSION##*/}"
else
  VERSION=""
  printf "longueur %s octets — ÉCRITURE ANNULÉE, rien n'a été écrit\n" "$N"
fi

# 5. Effacer la variable de la session.
unset VALEUR

# 6. Relire LA VERSION QU'ON VIENT D'ÉCRIRE — jamais `latest`. Si l'écriture avait échoué, `latest` désignerait la version précédente, qui a toutes les chances d'être de bonne longueur puisqu'elle fonctionnait : l'après-vol rassurerait alors sur une écriture qui n'a pas eu lieu.
if [ -z "$VERSION" ]; then
  printf 'aucune version écrite — rien à relire\n'
else
  N=$(gcloud secrets versions access "${VERSION##*/}" --secret=cf-origin-secret \
    --project=$PROJECT | wc -c | tr -d ' ')
  if [ "$N" -ge 32 ] && [ "$N" -le 128 ]; then
    printf 'relu : %s octets — conforme\n' "$N"
  else
    printf 'relu : %s octets — NE CORRESPOND PAS\n' "$N"
  fi
fi
```

#### `graph-client-secret` — Secret client Microsoft Graph

If this value is wrong or absent: le courriel sortant est désactivé.

```bash
# 1. Coller la valeur remise par la console, puis Entrée. Rien ne s'affiche : `-s` la tait, et `IFS=` empêche le shell de manger les blancs — s'il y en a, on veut les VOIR, pas les perdre en silence. ⚠ `read` ne retient que la PREMIÈRE LIGNE : les sept secrets sont d'une seule ligne par construction, donc un collage multiligne signifie qu'on a collé la mauvaise chose — et le collage tronqué a l'air complet à l'écran. C'est la mesure qui l'attrape, pas l'œil.
IFS= read -rs VALEUR

# 2. Voir ce qui a réellement été saisi. Les crochets rendent visible une espace de tête ou de queue, qu'aucune console ne montre autrement.
printf '[%s]\n' "$VALEUR"

# 3. Mesurer, puis écrire SEULEMENT si la longueur est entre 20 et 256 octets. La mesure est une GARDE, pas un avis : la commande d'écriture vit DANS le `if`, donc coller le bloc entier ne peut pas écrire une valeur que la mesure vient de refuser. `printf` est une primitive du shell, donc la valeur ne devient l'argument d'aucun processus ; `--data-file=-` plutôt que `--data=`, qui la déposerait dans `ps` ; et `versions add`, jamais `secrets create` — le secret existe déjà.
N=$(printf '%s' "$VALEUR" | wc -c | tr -d ' ')
if [ "$N" -ge 20 ] && [ "$N" -le 256 ]; then
  VERSION=$(printf '%s' "$VALEUR" | gcloud secrets versions add graph-client-secret \
    --project=$PROJECT --data-file=- --format='value(name)')
  printf 'écrit : %s octets, version %s\n' "$N" "${VERSION##*/}"
else
  VERSION=""
  printf "longueur %s octets — ÉCRITURE ANNULÉE, rien n'a été écrit\n" "$N"
fi

# 4. Effacer la variable de la session.
unset VALEUR

# 5. Relire LA VERSION QU'ON VIENT D'ÉCRIRE — jamais `latest`. Si l'écriture avait échoué, `latest` désignerait la version précédente, qui a toutes les chances d'être de bonne longueur puisqu'elle fonctionnait : l'après-vol rassurerait alors sur une écriture qui n'a pas eu lieu.
if [ -z "$VERSION" ]; then
  printf 'aucune version écrite — rien à relire\n'
else
  N=$(gcloud secrets versions access "${VERSION##*/}" --secret=graph-client-secret \
    --project=$PROJECT | wc -c | tr -d ' ')
  if [ "$N" -ge 20 ] && [ "$N" -le 256 ]; then
    printf 'relu : %s octets — conforme\n' "$N"
  else
    printf 'relu : %s octets — NE CORRESPOND PAS\n' "$N"
  fi
fi
```

#### `courrier-graph-client-secret` — Secret client Microsoft Graph (Courrier)

If this value is wrong or absent: le module Courrier est désactivé.

```bash
# 1. Coller la valeur remise par la console, puis Entrée. Rien ne s'affiche : `-s` la tait, et `IFS=` empêche le shell de manger les blancs — s'il y en a, on veut les VOIR, pas les perdre en silence. ⚠ `read` ne retient que la PREMIÈRE LIGNE : les sept secrets sont d'une seule ligne par construction, donc un collage multiligne signifie qu'on a collé la mauvaise chose — et le collage tronqué a l'air complet à l'écran. C'est la mesure qui l'attrape, pas l'œil.
IFS= read -rs VALEUR

# 2. Voir ce qui a réellement été saisi. Les crochets rendent visible une espace de tête ou de queue, qu'aucune console ne montre autrement.
printf '[%s]\n' "$VALEUR"

# 3. Mesurer, puis écrire SEULEMENT si la longueur est entre 20 et 256 octets. La mesure est une GARDE, pas un avis : la commande d'écriture vit DANS le `if`, donc coller le bloc entier ne peut pas écrire une valeur que la mesure vient de refuser. `printf` est une primitive du shell, donc la valeur ne devient l'argument d'aucun processus ; `--data-file=-` plutôt que `--data=`, qui la déposerait dans `ps` ; et `versions add`, jamais `secrets create` — le secret existe déjà.
N=$(printf '%s' "$VALEUR" | wc -c | tr -d ' ')
if [ "$N" -ge 20 ] && [ "$N" -le 256 ]; then
  VERSION=$(printf '%s' "$VALEUR" | gcloud secrets versions add courrier-graph-client-secret \
    --project=$PROJECT --data-file=- --format='value(name)')
  printf 'écrit : %s octets, version %s\n' "$N" "${VERSION##*/}"
else
  VERSION=""
  printf "longueur %s octets — ÉCRITURE ANNULÉE, rien n'a été écrit\n" "$N"
fi

# 4. Effacer la variable de la session.
unset VALEUR

# 5. Relire LA VERSION QU'ON VIENT D'ÉCRIRE — jamais `latest`. Si l'écriture avait échoué, `latest` désignerait la version précédente, qui a toutes les chances d'être de bonne longueur puisqu'elle fonctionnait : l'après-vol rassurerait alors sur une écriture qui n'a pas eu lieu.
if [ -z "$VERSION" ]; then
  printf 'aucune version écrite — rien à relire\n'
else
  N=$(gcloud secrets versions access "${VERSION##*/}" --secret=courrier-graph-client-secret \
    --project=$PROJECT | wc -c | tr -d ' ')
  if [ "$N" -ge 20 ] && [ "$N" -le 256 ]; then
    printf 'relu : %s octets — conforme\n' "$N"
  else
    printf 'relu : %s octets — NE CORRESPOND PAS\n' "$N"
  fi
fi
```

#### `supernote-cf-access-secret` — Secret de jeton de service Cloudflare Access (Supernote)

If this value is wrong or absent: la synchronisation bidirectionnelle des tâches Supernote est désactivée.

```bash
# 1. Coller la valeur remise par la console, puis Entrée. Rien ne s'affiche : `-s` la tait, et `IFS=` empêche le shell de manger les blancs — s'il y en a, on veut les VOIR, pas les perdre en silence. ⚠ `read` ne retient que la PREMIÈRE LIGNE : les sept secrets sont d'une seule ligne par construction, donc un collage multiligne signifie qu'on a collé la mauvaise chose — et le collage tronqué a l'air complet à l'écran. C'est la mesure qui l'attrape, pas l'œil.
IFS= read -rs VALEUR

# 2. Voir ce qui a réellement été saisi. Les crochets rendent visible une espace de tête ou de queue, qu'aucune console ne montre autrement.
printf '[%s]\n' "$VALEUR"

# 3. Mesurer, puis écrire SEULEMENT si la longueur est entre 32 et 128 octets. La mesure est une GARDE, pas un avis : la commande d'écriture vit DANS le `if`, donc coller le bloc entier ne peut pas écrire une valeur que la mesure vient de refuser. `printf` est une primitive du shell, donc la valeur ne devient l'argument d'aucun processus ; `--data-file=-` plutôt que `--data=`, qui la déposerait dans `ps` ; et `versions add`, jamais `secrets create` — le secret existe déjà.
N=$(printf '%s' "$VALEUR" | wc -c | tr -d ' ')
if [ "$N" -ge 32 ] && [ "$N" -le 128 ]; then
  VERSION=$(printf '%s' "$VALEUR" | gcloud secrets versions add supernote-cf-access-secret \
    --project=$PROJECT --data-file=- --format='value(name)')
  printf 'écrit : %s octets, version %s\n' "$N" "${VERSION##*/}"
else
  VERSION=""
  printf "longueur %s octets — ÉCRITURE ANNULÉE, rien n'a été écrit\n" "$N"
fi

# 4. Effacer la variable de la session.
unset VALEUR

# 5. Relire LA VERSION QU'ON VIENT D'ÉCRIRE — jamais `latest`. Si l'écriture avait échoué, `latest` désignerait la version précédente, qui a toutes les chances d'être de bonne longueur puisqu'elle fonctionnait : l'après-vol rassurerait alors sur une écriture qui n'a pas eu lieu.
if [ -z "$VERSION" ]; then
  printf 'aucune version écrite — rien à relire\n'
else
  N=$(gcloud secrets versions access "${VERSION##*/}" --secret=supernote-cf-access-secret \
    --project=$PROJECT | wc -c | tr -d ' ')
  if [ "$N" -ge 32 ] && [ "$N" -le 128 ]; then
    printf 'relu : %s octets — conforme\n' "$N"
  else
    printf 'relu : %s octets — NE CORRESPOND PAS\n' "$N"
  fi
fi
```

#### `supernote-api-key` — Clé d'API du serveur privé Supernote

If this value is wrong or absent: la synchronisation bidirectionnelle des tâches Supernote est désactivée.

```bash
# 1. Coller la valeur remise par la console, puis Entrée. Rien ne s'affiche : `-s` la tait, et `IFS=` empêche le shell de manger les blancs — s'il y en a, on veut les VOIR, pas les perdre en silence. ⚠ `read` ne retient que la PREMIÈRE LIGNE : les sept secrets sont d'une seule ligne par construction, donc un collage multiligne signifie qu'on a collé la mauvaise chose — et le collage tronqué a l'air complet à l'écran. C'est la mesure qui l'attrape, pas l'œil.
IFS= read -rs VALEUR

# 2. Voir ce qui a réellement été saisi. Les crochets rendent visible une espace de tête ou de queue, qu'aucune console ne montre autrement.
printf '[%s]\n' "$VALEUR"

# 3. Mesurer, puis écrire SEULEMENT si la longueur est entre 20 et 256 octets. La mesure est une GARDE, pas un avis : la commande d'écriture vit DANS le `if`, donc coller le bloc entier ne peut pas écrire une valeur que la mesure vient de refuser. `printf` est une primitive du shell, donc la valeur ne devient l'argument d'aucun processus ; `--data-file=-` plutôt que `--data=`, qui la déposerait dans `ps` ; et `versions add`, jamais `secrets create` — le secret existe déjà.
N=$(printf '%s' "$VALEUR" | wc -c | tr -d ' ')
if [ "$N" -ge 20 ] && [ "$N" -le 256 ]; then
  VERSION=$(printf '%s' "$VALEUR" | gcloud secrets versions add supernote-api-key \
    --project=$PROJECT --data-file=- --format='value(name)')
  printf 'écrit : %s octets, version %s\n' "$N" "${VERSION##*/}"
else
  VERSION=""
  printf "longueur %s octets — ÉCRITURE ANNULÉE, rien n'a été écrit\n" "$N"
fi

# 4. Effacer la variable de la session.
unset VALEUR

# 5. Relire LA VERSION QU'ON VIENT D'ÉCRIRE — jamais `latest`. Si l'écriture avait échoué, `latest` désignerait la version précédente, qui a toutes les chances d'être de bonne longueur puisqu'elle fonctionnait : l'après-vol rassurerait alors sur une écriture qui n'a pas eu lieu.
if [ -z "$VERSION" ]; then
  printf 'aucune version écrite — rien à relire\n'
else
  N=$(gcloud secrets versions access "${VERSION##*/}" --secret=supernote-api-key \
    --project=$PROJECT | wc -c | tr -d ' ')
  if [ "$N" -ge 20 ] && [ "$N" -le 256 ]; then
    printf 'relu : %s octets — conforme\n' "$N"
  else
    printf 'relu : %s octets — NE CORRESPOND PAS\n' "$N"
  fi
fi
```

Each block's last command does the verification itself — it reads the stored
value back and lets the SHELL compare the byte count, rather than printing a
number for you to check by eye.

**The byte count is the complete check, and `xxd | tail -1` is not.** This
document used to advise inspecting the last line of a hex dump for a trailing
`0a`. That only looks at the END. PowerShell's worst artefact is a 3-byte BOM
at the FRONT, which a tail inspection cannot see; a byte count sees both (3
added in front, 2 at the back). It also never prints the secret, which a hex
dump does.

The count is also the only thing that catches the paste failure an eye cannot:
`IFS= read -rs` keeps only the **first line** of a multi-line paste, and the
bracketed echo then displays a truncated value that looks perfectly complete.
Measured: 63 bytes pasted, 20 stored, brackets clean. All nine secrets here are
single-line by construction, so a multi-line paste means the wrong thing was
copied.

Grant IAM. The two service accounts are the **App Engine default SA**
(`$PROJECT@appspot.gserviceaccount.com`) and whatever SA your **Cloud Build
trigger runs as** (see the note below):

```bash
AE_SA="$PROJECT@appspot.gserviceaccount.com"

# App Engine runtime SA:
gcloud projects add-iam-policy-binding $PROJECT --member="serviceAccount:$AE_SA" --role="roles/logging.logWriter"
gcloud projects add-iam-policy-binding $PROJECT --member="serviceAccount:$AE_SA" --role="roles/cloudtrace.agent"
# `graph-client-secret` was MISSING from this loop. `Config.GRAPH_CLIENT_SECRET`
# is read with required=False, which swallows a PERMISSION_DENIED into "" — so
# a missing binding here turns outbound email (invitations, accusés, intake
# confirmations) off SILENTLY. `portail-secret-key` is deliberately absent: it
# belongs to the `portail` service account, not to this one.
for s in flask-secret-key firebase-api-key dav-password-hash cf-origin-secret graph-client-secret courrier-graph-client-secret supernote-cf-access-secret supernote-api-key; do
  gcloud secrets add-iam-policy-binding $s --member="serviceAccount:$AE_SA" \
    --role="roles/secretmanager.secretAccessor" --project=$PROJECT
done

# `portail-secret-key` is granted to the PORTAL service account instead — it
# belongs to the second App Engine service, whose least-privilege SA is the
# whole point of keeping the two session keys apart:
#   gcloud secrets add-iam-policy-binding portail-secret-key \
#     --member="serviceAccount:portail-svc@$PROJECT.iam.gserviceaccount.com" \
#     --role="roles/secretmanager.secretAccessor" --project=$PROJECT
#
# `cf-origin-secret` too, for the portal's OWN origin check (since
# 2026-09-30, client/security.enforce_edge). This grant is what ARMS it:
# without it the portal reads the secret as unreadable, fails OPEN and logs
# `origin_secret_disabled` once per worker. Grant it only AFTER the
# Cloudflare request tracer has shown the zone-wide Transform Rule injecting
# `X-Origin-Auth` on the portal host — arming first would 403 every client.
# New instances arm; running ones keep the value they read at startup.
# (Granted on the original deployment 2026-09-30, after the tracer proof.)
# Both services read the secret ONCE per gunicorn worker (one per
# instance), when the worker starts, so a ROTATION is three steps chained
# without a pause: a new version of the secret (the recipe above), the SAME
# value in the Cloudflare Transform Rule that injects `X-Origin-Auth`
# (§7 step 4), then `default` AND `portail` redeployed — by hand, from a
# clean checkout of the commit the services run (`origin/main`, once its
# last build is green): `cd athena && gcloud app deploy app.yaml
# portail.yaml --project=$PROJECT`. A push to `main` runs the test suite
# first, minutes more. Two 403 windows open, on requests through the edge
# only (crons, tasks and `/_ah/` pass): from the new secret version until
# the rule, a worker that STARTS reads the new value and refuses the old one
# the edge still sends; from the rule until a service's redeploy, its
# workers started before the new secret version refuse the new value.
# Expect 403s, some intermittent, for those minutes.
#   gcloud secrets add-iam-policy-binding cf-origin-secret \
#     --member="serviceAccount:portail-svc@$PROJECT.iam.gserviceaccount.com" \
#     --role="roles/secretmanager.secretAccessor" --project=$PROJECT
# The portal's other grants (its bucket, named database, queue and project
# roles) are in §6.9.

# REQUIRED for signed Storage URLs: the runtime SA must be able to sign as ITSELF
# (iam.signBlob self-impersonation). Without this, document & gabarit uploads and
# downloads silently fail to produce a signed URL in production.
gcloud iam service-accounts add-iam-policy-binding $AE_SA \
  --member="serviceAccount:$AE_SA" --role="roles/iam.serviceAccountTokenCreator" --project=$PROJECT
```

**Cloud Build SA note:** the original grants deploy rights to the Firebase Admin
SDK SA and configures the trigger to *run as* that SA. If you instead use the
default build identity, grant these to whichever SA your build actually runs as:

```bash
BUILD_SA="<the SA your Cloud Build trigger runs as>"
gcloud iam service-accounts add-iam-policy-binding $AE_SA \
  --member="serviceAccount:$BUILD_SA" --role="roles/iam.serviceAccountUser" --project=$PROJECT
gcloud projects add-iam-policy-binding $PROJECT \
  --member="serviceAccount:$BUILD_SA" --role="roles/appengine.appAdmin"
```

### 6.5 Firebase Auth — the single user + Phone MFA

In the Firebase console (there is no clean gcloud path for these):
1. **Authentication → Sign-in method:** enable **Email/Password**.
2. **Authentication → Sign-in method → Advanced:** enable **SMS Multi-factor**.
3. **Authentication → Users:** create **one** user whose email is exactly your
   `AUTHORIZED_USER_EMAIL`. Any other email is rejected at login with *"Accès
   non autorisé"*.
4. Log in once to enrol a phone as the second factor. With `REQUIRE_MFA=true`,
   any ID token lacking a second factor is refused.

> **Lockout warning:** losing the enrolled phone locks you out. Keep Firebase
> console access as your recovery path.

#### 6.5.1 Recovering from a lockout

With `REQUIRE_MFA=true`, `auth.py` refuses any ID token lacking
`sign_in_second_factor`. So with zero enrolled factors, sign-in succeeds at
Firebase and then `/auth/verify-token` refuses the session — and because
`/parametres/securite` is behind `@login_required`, **the application cannot
repair its own lockout.** Recovery is always out of band, in this order:

1. **Fastest, and the only path that needs nothing but deploy access.** Set
   `REQUIRE_MFA: "false"` in `app.yaml`, deploy, log in with the password
   alone, open **Paramètres → Sécurité**, enrol a number, then set it back to
   `"true"` and deploy again. The account is password-only for the duration
   of that window.
2. **Firebase console** → Authentication → Users → the account → manage
   second factors.
3. **Both paths run through the Google account**, whose own 2FA and recovery
   codes are the real single point of failure. Print those codes and store
   them off this machine. Athena's lockout risk is downstream of that, not
   independent of it.

The application is built so it can only ever *refuse* to create this state:
the last enrolled factor cannot be removed while `REQUIRE_MFA` is on, and
changing a number is additive (enrol the new one, verify by logging in, only
then remove the old).

#### 6.5.2 Manual verification of « Paramètres → Sécurité »

Nearly all of this page is client-side JavaScript, which the pytest suite
**cannot execute** (there is no jest/jsdom/Playwright in this repo). The
automated tests cover routing, CSRF, nonce discipline, config plumbing and
the journal contract — **not one line** of the re-auth dance, the enrolment
ordering, or the guards. This list is what covers the rest.

Run it on a quiet day, with the Firebase console open in another tab and
§6.5.1 printed on paper. **Never exercise the destructive paths against the
real `AUTHORIZED_USER_EMAIL`** — mint a throwaway Firebase user and point
`AUTHORIZED_USER_EMAIL` at it on a `gcloud app deploy --no-promote` version.

| # | Check |
|---|---|
| **M0** | **GATE — run before the removal branch is trusted.** Enrol a **second** phone factor while the first is enrolled. Record `enrolledFactors.length` and whether the next login offers a choice of hints. If enrolling a second factor fails on this project, the in-app number change must not be used at all — correct from the console instead. |
| M1 | Measure the recent-login window: unlock, wait 6 min, attempt an enrol. The page re-locks after 5 min by design; confirm the message is legible rather than a raw error. |
| M2 | Local dev with `RECAPTCHA_ENTERPRISE_SITE_KEY` **unset**: the page loads, the console shows no `firebase is not defined`, and one of the four state panels renders. |
| M3 | Key **set**: the page loads **and** App Check still works elsewhere — load `/dossiers` and confirm an htmx request still carries `X-Firebase-AppCheck`. Proves the guarded `initializeApp` did not create a second app and orphan `appcheck-boot`'s App Check instance. |
| M4 | Delete IndexedDB `firebaseLocalStorageDb` in DevTools **without** touching cookies, reload → must show « Reconnexion nécessaire », never « aucun facteur ». |
| M5 | Tamper with the rendered `athenaUid` → « Identité différente », every mutation refused. |
| M6 | Password change happy path, then **log out and log back in with the new password** — the only real proof. |
| M7 | Wrong current password → « Mot de passe actuel incorrect. » and **no SMS is sent** (a wasted SMS costs money and is an abuse vector). |
| M8 | Three wrong SMS codes then the right one → succeeds, **without** needing a resend. |
| M9 | Let a code expire → resend becomes immediately available → the resent code works. Confirm in the Network tab that a **new** reCAPTCHA token was minted. |
| **M10** | **Full number change:** unlock → add new → confirm the echo → code → **two factors visible** → log out → log in with the **NEW** number → return → remove the old → log out → log in again. Two complete login cycles. |
| M11 | Typo'd new number (a valid number you also control): the code never arrives, abandon → **the old factor is still enrolled and login still works.** |
| M12 | With one factor and `REQUIRE_MFA=true`: the Retirer control is disabled with a visible reason — then **re-enable it in DevTools and click it**; the JS function itself must refuse. |
| M13 | Six SMS in a few minutes → « Trop de demandes de code » and the cooldown **re-arms**. |
| M14 | Cloud Logging: one `pallas.auth` entry per event; no phone number, email or token in `jsonPayload`. |
| M15 | Zero CSP violations in the console; nothing arrives at `/csp-report`. |
| M16 | 375 px: the six code inputs fit and every touch target clears 44 px. |
| M17 | Profile: change the fax, then generate a budget PDF **and** a gabarit containing `{{cabinet.telecopieur}}` — both must show it. Confirm the accusé bordereau reads « Montréal (Québec) » and the phone still reads `(514) 737-2525` with no `+1 `. |
| M18 | `python -m scripts.check_config` still passes. |
| **M19** | **Look at the sidebar in a browser and confirm a cog, not the literal word « settings ».** No test can catch this: `tests/test_icons.py` compares templates against the Python set and never reads the font's glyph table. |

Get `FIREBASE_APP_ID` and the browser API key from **Project settings → Your
apps → Web app** (register one if none exists). Put the app id in `app.yaml`
and the API key in the `firebase-api-key` secret.

### 6.6 Firebase Storage

Initialize the default bucket (Firebase console → **Storage → Get started**).
Its name must equal `FIREBASE_STORAGE_BUCKET`.

**Then, and only then, deploy its rules** — the bucket has to exist first:

```bash
# From the repo root:
firebase deploy --only storage --project $PROJECT
```

The rules are deny-all; files are served only via 15-minute signed URLs, which
bypass rules because they are produced by the Admin SDK. Nothing in the
application reads Storage through a client SDK.

**Then give the bucket its ONE lifecycle rule: delete objects under
`staging/` after 7 days.** Every direct-to-GCS upload lands under
`staging/{uid}/…` first — the web upload form, a zip export, and (lot 2A) the
connector's upload tickets under `staging/{uid}/mcp/…` — and anything never
finalized stays there until this rule sweeps it. The connector's ticket
depends on it outright: a file PUT after its ticket's hour is never filed, and
this rule is what erases it. Check it (read-only — it changes nothing):

```bash
# The value of FIREBASE_STORAGE_BUCKET in athena/app.yaml.
FIREBASE_STORAGE_BUCKET=your-bucket-name
gcloud storage buckets describe "gs://${FIREBASE_STORAGE_BUCKET:?}" \
  --project=$PROJECT --format="json(lifecycle_config)"
```

The answer must hold a `Delete` rule with `"age": 7` and
`"matchesPrefix": ["staging/"]` — and **no other `Delete` rule that can reach
a live object**: this bucket holds the clients' documents under `users/`, so a
rule without a prefix, or on any other prefix, deletes them. (A rule limited to
NONCURRENT versions — `daysSinceNoncurrentTime`, `numNewerVersions`,
`isLive: false` — touches no live object and is fine.) If the staging rule is
missing, add it in the console (Cloud Storage → the bucket → *Lifecycle* →
*Add a rule*: delete, age 7 days, object name prefix `staging/`) rather than by
`gcloud storage buckets update --lifecycle-file`, which REPLACES the whole
configuration. `python -m scripts.provision --project=$PROJECT` reports it as
`cycle-de-vie-staging`, with the same two checks.

### 6.7 App Check + reCAPTCHA Enterprise (recommended)

```bash
gcloud recaptcha keys create --web --display-name=athena-appcheck \
  --domains=yourdomain.example --integration-type=score --project=$PROJECT
```

Register the Web App in **Firebase console → App Check** with the reCAPTCHA
Enterprise provider, and put the site key in `RECAPTCHA_ENTERPRISE_SITE_KEY`
(`app.yaml`). App Check is **fail-open** if unset — the app still runs, but logs
a loud warning in production and does not verify HTMX requests. For local dev,
register an App Check **debug token** and set `APPCHECK_DEBUG_TOKEN`.

### 6.8 Data residency — keep application logs in your region (optional)

After §6.2/§6.3, your **primary data stores are already regional**: App Engine,
Firestore, and (from §6.6) the Storage bucket all live in
`northamerica-northeast1` (Montréal), and those regions are **permanent**. Two
Google-managed telemetry sinks, however, default to **`global`**:

| Sink | Default location | Movable? |
|---|---|---|
| Cloud Logging `_Default` bucket (your `pallas-athena` logs) | `global` | ✅ redirect to a regional bucket (below) |
| Cloud Logging `_Required` bucket (Admin Activity / System Event audit logs) | `global` | ❌ **permanent** — Google-imposed |
| Cloud Trace | Google-managed (global) | ❌ no regional-storage control |

A log bucket's location is fixed at creation, so the existing `global` buckets
can't be *moved* — you create a **new regional bucket** and route future logs to
it. Application logs are PII-redacted at source (`RedactionFilter`), so this is a
residency-hygiene step, not a leak fix.

```bash
# 1. Create a Montréal log bucket:
gcloud logging buckets create athena-mtl \
  --location=northamerica-northeast1 --retention-days=30 --project=$PROJECT

# 2. Repoint the _Default sink at it (new logs land in Montréal):
gcloud logging sinks update _Default \
  logging.googleapis.com/projects/$PROJECT/locations/northamerica-northeast1/buckets/athena-mtl \
  --project=$PROJECT

# 3. Verify:
gcloud logging sinks describe _Default --project=$PROJECT
gcloud logging buckets list --project=$PROJECT
```

- Only logs written **after** the change go to Montréal; the old `global`
  `_Default` contents age out on their retention window.
- The `_Required` audit bucket stays `global` — it holds project-admin metadata
  (who called which API), never client data. There is no supported way to
  regionalize it on an existing project.
- Cloud Trace has no equivalent regional-bucket control; traces are
  PII-sanitized (`tracing_setup.py`) and carry IDs/counts only.

### 6.9 The `portail` service (client portal)

The second App Engine service (`athena/portail.yaml`, entrypoint
`client.wsgi:app`) runs as its own least-privilege service account,
`portail-svc`, and brings three resources of its own — a quarantine bucket,
the named Firestore database `portail` and the Cloud Tasks queue `portail` —
which the main service also uses: it writes the invitations, archives and
purges the uploads, and handles and re-enqueues the queue's tasks (its grants
are in step 5). **Steps 1–5 must exist before the first Cloud Build run**:
the trigger deploys `portail.yaml` second and fails if `portail-svc` does
not exist or the build's service account cannot act as it (§8). Steps 6
and 8 land with the Cloudflare edge (§7, §5 step 12), and step 10 runs once
the first CI build has deployed both services and the host resolves. The
two APIs it adds (`cloudtasks`, `cloudscheduler`) are already in §6.1's
block. `python -m scripts.provision --project=$PROJECT` reports each
resource below by its id — `sa-portail`, `firestore-portail`,
`seau-quarantaine`, `cycle-de-vie-quarantaine`, `file-portail`,
`pare-feu-interne` — and writes nothing.

1. **Service account:**

   ```bash
   gcloud iam service-accounts create portail-svc --project=$PROJECT
   ```

2. **Named database**, in the App Engine region. Its location is permanent
   (§5):

   ```bash
   gcloud firestore databases create --database=portail \
     --location=northamerica-northeast1 --type=firestore-native --project=$PROJECT
   ```

3. **Queue**, then the limits `scripts.provision` checks:

   ```bash
   gcloud tasks queues create portail --location=northamerica-northeast1 --project=$PROJECT
   gcloud tasks queues update portail --location=northamerica-northeast1 --project=$PROJECT \
     --max-attempts=10 --min-backoff=10s --max-backoff=600s \
     --max-concurrent-dispatches=3 --max-dispatches-per-second=5
   ```

4. **Quarantine bucket** `<project>-portail-quarantaine` (`PORTAIL_BUCKET`,
   §4.1): in the App Engine region (any other region bills egress on every
   uploaded byte), uniform bucket-level access on, public access prevention
   enforced. Give it two lifecycle rules, in the console as in §6.6: delete
   objects under `submissions/` after 90 days and under `archive/` after 365
   — the values of `QUARANTINE_LIFECYCLE` in
   [`athena/utils/deployment_inventory.py`](athena/utils/deployment_inventory.py).
   Without them a client's privileged files stay in quarantine for ever.

5. **IAM.** Exactly these grants. The portal's are also listed in
   `portail.yaml`'s header; it gets nothing else — no Graph, no Firestore
   write, no bucket read.

   | Principal | Role | On |
   |---|---|---|
   | `portail-svc` | `roles/storage.objectCreator` | the quarantine bucket |
   | `portail-svc` | `roles/datastore.viewer`, conditioned on `resource.name.startsWith("projects/<project>/databases/portail")` | the project |
   | `portail-svc` | `roles/cloudtasks.enqueuer` | the `portail` queue |
   | `portail-svc` | `roles/appengine.appViewer` | the project |
   | `portail-svc` | `roles/logging.logWriter`, `roles/cloudtrace.agent` | the project |
   | `portail-svc` | `roles/secretmanager.secretAccessor` | `portail-secret-key` and `firebase-api-key`; `cf-origin-secret` only after the edge proof (§6.4) |
   | App Engine default SA | `roles/storage.objectAdmin` | the quarantine bucket |
   | App Engine default SA | `roles/cloudtasks.enqueuer` (the reconciliation cron re-enqueues) | the `portail` queue |
   | the SA your Cloud Build trigger runs as | `roles/iam.serviceAccountUser` | `portail-svc` |

   ⚠ **`roles/appengine.appViewer` is not optional.** A task of type
   `app_engine_http_request` needs `appengine.applications.get`, which
   `cloudtasks.enqueuer` does not carry. Without it every direct enqueue fails
   `PERMISSION_DENIED`, the client still gets the confirmation (the envelope
   is durable), and the lot reaches Réception only through the 15-minute
   reconciliation — so the failure reads as slowness, not as an error. The
   main service enqueues too and needs the same permission; on the original
   deployment its Editor role carries it.

6. **Firewall:** the `0.1.0.2/32` allow of §7 also carries this queue's
   dispatches. Without it no task reaches the main service.

7. **Firebase Auth and App Check:** enable the **email link** sign-in
   provider and add the portal host to the authorized domains (§17
   `firebase-auth`); add the portal host to the reCAPTCHA Enterprise key (§17
   `app-check`).

8. **Host and edge:** map `portail.<your-domain>` as an App Engine custom
   domain (`dispatch.yaml` routes it to the service), with a proxied CNAME in
   Cloudflare under Full (Strict). Put **no** Cloudflare Access application on
   it — clients reach it publicly — and add a rate-limiting rule of about 120
   requests per minute per IP. The zone-wide Transform Rule of §7 already
   covers the host.

9. **Outbound email (Microsoft Graph):** an Entra app registration with the
   `Mail.Send` application permission and admin consent — plus
   `Calendars.ReadWrite` for the Bookings sync and the Outlook mirror —, its
   secret in `graph-client-secret` and its ids in the `GRAPH_*` variables
   (§4.1, §17 `entra`). ⚠ An application permission granted in Entra is
   **tenant-wide**: it reaches every mailbox of the organisation. Exchange's
   RBAC for Applications narrows a permission to chosen mailboxes only when
   Entra does not also grant it — the two ADD UP, and the scope is decorative
   while the Entra grant stands (the legacy `ApplicationAccessPolicy` works
   per application, not per permission). A permission change takes 30 minutes
   to 2 hours to leave the Exchange cache (`Test-ServicePrincipalAuthorization`
   verifies it), and Exchange PowerShell accepts only certificate
   authentication for app-only access, so this administration stays manual.

10. **End-to-end test** with an **alias** of yours — never
    `AUTHORIZED_USER_EMAIL`, which the portal refuses to invite: invite it
    from Réception, follow the link, upload a file, and check the
    acknowledgment email and its copy in the sender's « Éléments envoyés ».
    Then the outage drill: pause the queue
    (`gcloud tasks queues pause portail --location=northamerica-northeast1 --project=$PROJECT`),
    submit again — the client still gets the confirmation — then `resume` it
    and watch the lot reach Réception.

#### Microsoft Teams meetings, transcripts & Copilot AI insights (one-time M365 setup)

Before setting `TEAMS_REUNIONS_ACTIF: "true"` in `athena/app.yaml`, complete
these two one-time Microsoft 365 steps on the main Entra app registration
(`GRAPH_CLIENT_ID`) and record `BOOKINGS_JURISTE_OBJECT_ID`:

1. **Entra ID application permissions (with Admin Consent):** in addition to
   `Calendars.ReadWrite` and `Mail.Send`, grant:
   - `OnlineMeetings.ReadWrite.All`
   - `OnlineMeetingTranscript.Read.All`
   - `OnlineMeetingAiInsight.Read.All` (requires a Microsoft 365 Copilot license on `BOOKINGS_JURISTE_UPN`)
   And set `BOOKINGS_JURISTE_OBJECT_ID` in `athena/app.yaml` to the Entra user
   object GUID (`az ad user show --id <BOOKINGS_JURISTE_UPN> --query id -o tsv`)
   so Graph never needs directory-wide `User.Read.All`.
2. **Microsoft Teams Admin PowerShell (`Connect-MicrosoftTeams`):** allow
   app-only Graph access to transcripts and grant the application access policy
   to `BOOKINGS_JURISTE_UPN`:

   ```powershell
   Connect-MicrosoftTeams
   Set-CsTeamsMeetingConfiguration -EnableGraphTranscriptAccess $true
   New-CsApplicationAccessPolicy -Identity "PallasAthenaTeamsAccess" -AppIds "<GRAPH_CLIENT_ID>" -Description "Pallas Athena Teams meetings, transcripts and Copilot insights"
   Grant-CsApplicationAccessPolicy -PolicyName "PallasAthenaTeamsAccess" -Identity "<BOOKINGS_JURISTE_UPN>"
   Set-CsTeamsMeetingPolicy -Identity Global -AllowCloudRecording $true -AllowTranscription $true -AutoRecording Enabled -NewMeetingRecordingExpirationDays 1 -Copilot EnabledWithTranscriptDefaultOn
   ```

   Microsoft Graph `onlineMeeting` exposes no standalone `transcribeAutomatically` property (`-AutomaticallyStartCopilot` currently has no effect in Teams policies, and setting `recordAutomatically: true` with `allowRecording: false` puts meetings in an unsupported state that drops the transcript). Athena therefore enables cloud recording and automatic start (`allowRecording: true`, `allowTranscription: true`, `recordAutomatically: true`, `meetingSpokenLanguageTag: "fr-ca"`) so recording and transcription start automatically on join, paired with `-AutoRecording Enabled` and `-NewMeetingRecordingExpirationDays 1` in `CsTeamsMeetingPolicy` so cloud recordings expire after 24 hours once Athena captures the transcript.

   ⚠ Microsoft policy propagation can take **30 minutes to 2 hours**. Use the
   « Tester la connexion Microsoft Teams » button in **Paramètres → Rendez-vous**
   to verify token roles, `onlineMeetings` access, and transcript policy
   reachability before enabling `TEAMS_REUNIONS_ACTIF: "true"`.

#### Central SharePoint Read-Only Mirror (Option A — 3 Dedicated Libraries)

Athena mirrors client files, templates/models, accounting receipts, and completed
reconciliations strictly one-way (`Athena → SharePoint`) across three dedicated
SharePoint document libraries on the `Athena` SharePoint site (`/drives/{id}`),
replacing legacy per-write personal OneDrive uploads. Complete these M365
provisioning steps before enabling `MIROIR_ONEDRIVE_ACTIF: "true"`:

1. **SharePoint site & 3 libraries:** On the SharePoint site (`Athena`), maintain
   three Document Libraries (`Dossiers`, `Bibliothèque`, `Cabinet`). Break
   permission inheritance on each library and grant the lawyer's M365 account
   (`AUTHORIZED_USER_EMAIL`) **`Read` (`Lecture`) only** (while keeping Site
   Collection Admin on an unlicensed admin account so the synced local folders
   stay strictly read-only).
2. **Entra `Sites.Selected` permission:** On `COURRIER_GRAPH_CLIENT_ID`, add
   application permission **`Sites.Selected`** (with Admin Consent), grant
   `write` permission exclusively to the SharePoint site via Microsoft Graph
   (`POST /sites/{site-id}/permissions`), and retrieve each library's `driveId`
   (`GET /sites/{site-id}/drives`).
3. **Drop legacy OneDrive access:** remove `Files.ReadWrite.All` from
   `COURRIER_GRAPH_CLIENT_ID`; the Courrier token carries `Sites.Selected` only.
4. **Configure & activate:** Set `MIROIR_SHAREPOINT_DOSSIERS_DRIVE_ID`,
   `MIROIR_SHAREPOINT_BIBLIOTHEQUE_DRIVE_ID`, and
   `MIROIR_SHAREPOINT_CABINET_DRIVE_ID`, plus `MIROIR_ONEDRIVE_ACTIF: "true"` in
   `athena/app.yaml`, push to `main` (which enables the 15-minute
   `/taches/onedrive/sync` incremental `updated_at` cron), and test
   **Paramètres → Intégrations** / « Tester la connexion Courrier » to verify all
   three SharePoint drives.
5. **Local Windows sync (path-length safety):** Sync the libraries using the
   Windows OneDrive client into a short root such as `C:\OD` (`C:\OD\Athena -
   Dossiers\`, `C:\OD\Athena - Bibliothèque\`, `C:\OD\Athena - Cabinet\`).
   SharePoint relative paths are capped at 180 characters with no redundant
   outer wrapper folder (`Actifs/{file_number}` and `Archives/{file_number}` in
   `Dossiers`; `Gabarits/{FR|EN}/{category}/` and `Modèles/{FR|EN}/{category}/` in
   `Bibliothèque`; `Comptabilité/{Administration|Fidéicommis}/...` in `Cabinet`),
   keeping local Windows paths under 259 chars.

### 6.10 Alertes de sécurité (Cloud Monitoring)

Security events of [`OBSERVABILITY.md`](OBSERVABILITY.md)
(`log_security_event`) feed **log-based counter metrics**, and every counter
an **alert policy** that emails you, except where the table below says why
not. They are the only signal of an
edge control that has switched itself off, or of someone probing the edge:
none of it shows on any page — which is how `cf-origin-secret` came to be
missing for months with nothing signalling it. Create them **once, after the
edge is armed** (§5 step 14): while `cf-origin-secret` or the App Check key
is unset, `security_control_disabled` fires on every fresh instance, which is
the normal state *during* provisioning.

**The files are the reference.** Each counter and each policy is one JSON
file under [`monitoring/`](monitoring/), at the repo root:
`monitoring/metrics/<counter>.json`, and `monitoring/policies/<counter>.json`
for the policy that watches it. Every command below reads them — run it from
the repo root. They were read back from the original deployment and found
equal to it when they were written (November 2026), and they stay equal only
if every change goes through them: the policies' French documentation, the
text of the email, lives only there. To change a counter or a policy, change
its file, then update the live resource FROM it (step 5); never re-create
it, since `create` does not deduplicate. `scripts.provision` compares each
counter's filter with its file; for a policy it checks only that ONE watches
the counter, enabled, with a channel — nothing compares a policy's condition
or text with its file.

⚠ **Run these blocks in bash** (Git Bash on Windows, Cloud Shell), like
every block of this document — never in PowerShell. The guards below
(`${CHANNEL:?…}`) are bash: PowerShell reads `"${CHANNEL:?…}"` as a variable
that does not exist and passes an EMPTY value without an error, even with
`$CHANNEL` set — and `policies create` then makes a policy that emails no
one.

`SECURITY_METRICS` in
[`athena/utils/deployment_inventory.py`](athena/utils/deployment_inventory.py)
names them, and `athena/tests/test_monitoring_definitions.py` ties each file
to the code: the application's log name, the project, events that are
declared AND emitted, a policy that fires on one event. The table and the
commands below are GENERATED from `SECURITY_METRICS` and pinned by a test.
`python -m scripts.provision --project=$PROJECT` reports each one by its id
(the table's last column) and writes nothing.

⚠ **The files name the original deployment's project** — in each counter's
filter (`logName="projects/…/logs/pallas-athena"`) and in the text of the
appspot policy. An adopter replaces it first (§4.3 lists the files;
`python -m scripts.check_config` names the value): a counter created with
another project's `logName` counts nothing, silently.

| Counter | Counts `jsonPayload.event` | Alert policy | Id |
|---|---|---|---|
| `security_redirect_rejected` | `redirect_rejected` | « Sécurité — redirection refusée » | `metrique-redirection-refusee`, `alerte-redirection-refusee` |
| `security_control_disabled` | `appcheck_disabled` OR `origin_secret_disabled` | « Sécurité — une protection est désactivée » | `metrique-controle-desactive`, `alerte-controle-desactive` |
| `security_appspot_blocked` | `appspot_blocked` | « Sécurité — accès direct à appspot.com » | `metrique-appspot-bloque`, `alerte-appspot-bloque` |
| `security_request_too_large` | `request_too_large` | none yet — son volume est inconnu : un robot peut poster de gros corps, une ligne par tentative. Mesurer d'abord, puis choisir un seuil | `metrique-requete-trop-volumineuse` |

Each counter filters the application's log, `pallas-athena`, which **both
services share**: it counts the portal's lines too, and
`resource.labels.module_id` (`default`, `portail`) tells them apart. It is
project-level (no `--bucket-name`), so §6.8's regional log bucket changes
nothing, and it counts only the lines written after its creation.

**Why `request_too_large` has no alert yet.** Its volume is unknown: the
event is new (2026-11-08), it logs ONE line per refused request with no cap,
and anyone on the internet can trigger it by posting a large body, so an
alert on « more than zero » could email you for every bot. The counter is
there to measure it: after a week, read it in Metrics Explorer
(`logging.googleapis.com/user/security_request_too_large`) or with
`gcloud logging read 'jsonPayload.event="request_too_large"' --project=$PROJECT --freshness=7d`,
then choose a threshold — or none — in a new policy file.

Every policy is « **count > 0 over 5 minutes** »: the counts summed over
300-second windows (`ALIGN_SUM`), then across every series (`REDUCE_SUM` —
both services, every version), compared `COMPARISON_GT 0`. It emails your
existing notification channel, closes itself after one day without a new
line, and its French documentation — in the email — says what a firing
means and what to do; « Reading an alert », below, says more.

**1. The counters — one-time, from the repo root.** Re-running a `create`
answers `ALREADY_EXISTS` and changes nothing.

```bash
gcloud logging metrics create security_redirect_rejected --config-from-file=monitoring/metrics/security_redirect_rejected.json --project=$PROJECT
gcloud logging metrics create security_control_disabled --config-from-file=monitoring/metrics/security_control_disabled.json --project=$PROJECT
gcloud logging metrics create security_appspot_blocked --config-from-file=monitoring/metrics/security_appspot_blocked.json --project=$PROJECT
gcloud logging metrics create security_request_too_large --config-from-file=monitoring/metrics/security_request_too_large.json --project=$PROJECT
```

Then **wait a few minutes**: a policy is refused on a counter whose metric
descriptor does not exist yet.

**2. Your notification channel — read-only, any time.** The policies email
the channel you already have (console: Monitoring → Alerting → Edit
notification channels; no channel yet? add an Email channel on that page
first). List its id with the command below — the channels group exists only
under `beta` and `alpha` in the Cloud SDK — or read it off an existing
security policy: the third column of step 4's `policies list`. `CHANNEL`
lives in this terminal only: set it again in a new one, before step 3 or 5.

```bash
gcloud beta monitoring channels list --project=$PROJECT --format="value(name,type,displayName)"
CHANNEL=projects/$PROJECT/notificationChannels/YOUR_CHANNEL_ID
```

**3. The policies — one-time, from the repo root**, once step 1's
descriptors exist. The channel is passed here, never written in the file (the
repository is public), and guarded: `${CHANNEL:?…}` makes the shell refuse
the command when `CHANNEL` is unset or empty, because gcloud would take an
empty `--notification-channels=` as « no channel », without an error, and
create a policy that emails no one. ⚠ **`policies create` does not
deduplicate**: running it twice makes two policies and two emails per firing,
which `scripts.provision` reports as drift — list first (step 4) before you
re-run anything.

```bash
gcloud monitoring policies create --policy-from-file=monitoring/policies/security_redirect_rejected.json --notification-channels="${CHANNEL:?step 2 sets CHANNEL}" --project=$PROJECT
gcloud monitoring policies create --policy-from-file=monitoring/policies/security_control_disabled.json --notification-channels="${CHANNEL:?step 2 sets CHANNEL}" --project=$PROJECT
gcloud monitoring policies create --policy-from-file=monitoring/policies/security_appspot_blocked.json --notification-channels="${CHANNEL:?step 2 sets CHANNEL}" --project=$PROJECT
```

**4. Verify — read-only, any time.** These are the commands
`scripts.provision` runs: each counter must exist and print, after its name,
its file's filter with YOUR project in its `logName` — a counter that names
another project's log counts nothing — and no third column: `True` there
means the counter is DISABLED and counts nothing (step 5 says how to enable
it). Each policy must come back ONCE, enabled (`True`), with your channel.

```bash
gcloud logging metrics describe security_redirect_rejected --project=$PROJECT --format="value(name,filter,disabled)"
gcloud logging metrics describe security_control_disabled --project=$PROJECT --format="value(name,filter,disabled)"
gcloud logging metrics describe security_appspot_blocked --project=$PROJECT --format="value(name,filter,disabled)"
gcloud logging metrics describe security_request_too_large --project=$PROJECT --format="value(name,filter,disabled)"
gcloud monitoring policies list --project=$PROJECT --filter="conditions.conditionThreshold.filter~security_redirect_rejected" --format="value(name,enabled,notificationChannels)"
gcloud monitoring policies list --project=$PROJECT --filter="conditions.conditionThreshold.filter~security_control_disabled" --format="value(name,enabled,notificationChannels)"
gcloud monitoring policies list --project=$PROJECT --filter="conditions.conditionThreshold.filter~security_appspot_blocked" --format="value(name,enabled,notificationChannels)"
```

The policies restrict `resource.type="gae_app"`, the monitored resource
`CloudLoggingHandler` detects on App Engine. Check it once: it must print
`gae_app`. It looks back thirty days, because the default single day prints
nothing on a day without a line — which would read as a wrong type.

```bash
gcloud logging read "logName=\"projects/$PROJECT/logs/pallas-athena\"" --project=$PROJECT --freshness=30d --limit=1 --format="value(resource.type)"
```

To see one alert end to end without waiting for an attack, open
`https://<your-host>/audiences/new?return_to=https://example.com` in your
signed-in browser: the hearing form opens normally and writes nothing, the
refused `return_to` logs one `redirect_rejected`, and the email of
« Sécurité — redirection refusée » arrives within about ten minutes (the
counter's own delay plus the 5-minute window). The policy then closes by
itself a day later.

**5. Change a counter or a policy — from its file, never by hand.** Edit the
file, then update the live resource from it, from the repo root. A counter:
`update` changes only the fields the file names.

```bash
M=security_redirect_rejected   # the counter whose file you changed
gcloud logging metrics update $M --config-from-file=monitoring/metrics/$M.json --project=$PROJECT
```

A counter step 4 shows disabled: its file does not carry that field, so the
update above leaves it as it is. Enable it with a one-field file:

```bash
M=security_redirect_rejected   # the disabled counter
printf '{"disabled": false}\n' > enable-metric.json
gcloud logging metrics update $M --config-from-file=enable-metric.json --project=$PROJECT
rm enable-metric.json
```

A policy: `M` names the counter it watches (its file's name); `CHANNEL` is
step 2's, set again in a new terminal — unset, the guard stops the command.

```bash
M=security_redirect_rejected   # the counter the policy watches
POLICY=$(gcloud monitoring policies list --project=$PROJECT --filter="conditions.conditionThreshold.filter~$M" --format="value(name)")
echo "$POLICY"   # exactly ONE name; two lines are a duplicate: gcloud then refuses the update (Invalid value) — see below
gcloud monitoring policies update "${POLICY:?no policy found}" --policy-from-file=monitoring/policies/$M.json --set-notification-channels="${CHANNEL:?step 2 sets CHANNEL}" --project=$PROJECT
```

Two names are a duplicate from a second `create`: delete the one that does
not carry your channel (any one if both do) with
`gcloud monitoring policies delete <that name> --project=$PROJECT`, then run
the block again.

⚠ **Sans `--set-notification-channels` — ou avec un `CHANNEL` vide, que le
garde `${CHANNEL:?…}` refuse —, cette mise à jour remplace toute la
politique par le fichier, qui ne nomme aucun canal : l'alerte reste activée,
mais ne prévient plus personne.** (Without `--fields`, gcloud replaces the
policy with `--policy-from-file`.) Step 4 then shows an empty third column,
and `scripts.provision` reports « aucun canal de notification ».

**Reading an alert.** The email's text is the policy's documentation; the
log entry says more. In Logs Explorer, filter
`jsonPayload.event="<the event>"`: the entry carries the event's own fields —
ids and codes only (OBSERVABILITY.md) — and, like every line logged inside a
request, `jsonPayload.route` (the raw path when no route matched) and
`httpRequest` (`requestUrl` without its query, `userAgent`).

- « Sécurité — redirection refusée » — read `reason`, the time and the
  route. Every caller sits behind your sign-in, so a line means your
  signed-in browser opened a crafted link, or an Athena page built a bad
  target. If, at that time, you had opened a link that came from elsewhere
  (an email, a message, another site), treat it as phishing: do not follow
  that link again, and do not sign in from it. Otherwise the route is an
  Athena page you opened normally: a defect to fix. Step 4's drill makes one
  on purpose.
- « Sécurité — une protection est désactivée » — read `reason`,
  `error_type` and `resource.labels.module_id` (`default`, `portail`). The
  event is logged once per process, at the first request that reaches the
  control: up to two lines per instance, and again whenever a process
  restarts. On the portal, `reason` separates an EMPTY value
  (`cf_origin_secret_unset`) from a read that FAILED
  (`cf_origin_secret_unreadable`, the error's class in `error_type`): a
  secret that does not exist (`NotFound`), a disabled version
  (`FailedPrecondition`) and a missing grant (`PermissionDenied`) are all
  failed reads. The main service logs every case as
  `cf_origin_secret_unset`.
  - `origin_secret_disabled` — the secret first: the FIRST row of
    `gcloud secrets versions list cf-origin-secret --project=$PROJECT`, the
    newest (`latest`, the one both services read), must be `enabled`;
    `python -m scripts.check_config --prod` (from `athena/`) reads `latest`
    as they do, with your access. **Disabled**: enable it again
    (`gcloud secrets versions enable <its number> --secret=cf-origin-secret --project=$PROJECT`)
    — it normally carries the value the Transform Rule already sends; unless
    it was disabled to undo a new value the rule never received: then
    enabling it is finishing that rotation (its value in the Transform Rule,
    then `default` AND `portail` redeployed, §6.4's rotation note), which is
    also what a 403 on the confirming page below means.
    **Destroyed, or the secret deleted**: that is a ROTATION — a new version
    of the secret, the same value in the Transform Rule, then `default` AND
    `portail` redeployed (§6.4's rotation note; a deleted secret first needs
    §6.4's container and grants again). Never a new value without the rule:
    every request through Cloudflare would answer 403. **Enabled, and still
    failing**: its access — the portal's is the commented grant in §6.4,
    given only once the tracer shows the rule firing on the portal host
    (§5 step 13).
  - `appcheck_disabled` — the setting: `RECAPTCHA_ENTERPRISE_SITE_KEY` in
    the service's yaml (§4).

  Then redeploy each service the lines name (`module_id`) — after a change
  to the secret itself, both, since both read it: a worker reads its secrets
  when it starts. To confirm, open a page of the NEW version through its
  domain — it must DISPLAY: a 403 means the value differs from the Transform
  Rule — then search the event under that service's
  `resource.labels.module_id` AND the new `resource.labels.version_id`: no
  line means it is fixed. A cron or a task cannot confirm it: they skip the
  comparison with the header (on `portail`, the whole check); nor can a
  line from an older version. The portal's App Check speaks only on a
  client's POST, so for a `portail` `appcheck_disabled` check its key in
  `portail.yaml` instead. While the incident stays open (it closes after a
  day without a line), a new line sends no new email. Paramètres →
  Configuration sees only the main service, and `check_config --prod` only
  your own access and your `.env`.
- « Sécurité — accès direct à appspot.com » — read `service` (`default`,
  `portail`) and `endpoint`. The firewall admits every Cloudflare range (§7),
  so anyone's Cloudflare zone can relay a request to an `*.appspot.com` host:
  the refusal is the tripwire.
  - `service=portail`: the portal tests the host **before** its origin
    secret, so a request relayed by another zone ends there — the tripwire
    working. Check that the firewall rules are unchanged
    (`gcloud app firewall-rules list --project=$PROJECT`, §7).
  - `service=default`: with the origin secret armed, the main service checks
    the secret **before** the host, and refuses a request without it with no
    line at all. A `default` line therefore comes from a request that
    **carried the secret**: either the secret leaked, or your own zone routes
    to the appspot host. Check your zone's origin rules, then rotate
    `cf-origin-secret` (§6.4: its rotation note — the three steps chained,
    the 403 windows they open, `default` AND `portail` redeployed by hand;
    §7 step 4 for the Transform Rule that carries the value). The one
    exception: a process of the same `default` version logged
    `origin_secret_disabled` (« Sécurité — une protection est désactivée »)
    — its disarmed check lets any relayed request through to the refusal;
    follow that alert instead, no rotation. An `appcheck_disabled` does not
    count: App Check runs after the origin check.

  To confirm, search `appspot_blocked` lines from `default` after the
  rotation: one more means the route to the appspot host is still there —
  your own zone's included, since the Transform Rule is zone-wide and
  carries the new value too. While the incident stays open (it closes after
  a day without a line), a new line sends no new email.


---

## 7. Cloudflare edge

All traffic must reach App Engine **through** Cloudflare; the app actively
rejects direct access. Set up, in order:

1. **DNS:** add your zone in Cloudflare, then a **proxied** (orange-cloud)
   record for `yourdomain.example` pointing at your App Engine custom-domain
   target (map the domain first under App Engine → Settings → Custom domains).
2. **SSL/TLS:** set the mode to **Full (Strict)** and install an **Origin
   Certificate** on App Engine's custom domain.
3. **App Engine firewall:** allow **Cloudflare's published IP ranges**, and
   **`0.1.0.2/32` at a higher priority**, then set the `default` rule to DENY —
   in that order. ⚠ This step said « Cloudflare ranges **only** » until
   2026-09-12, and following it literally **kills every cron job and the
   Cloud Tasks queue**: App Engine dispatches them from the internal address
   `0.1.0.2`, which is not a Cloudflare range. The live deployment carries 24
   rules — `0.1.0.2/32` at priority 10, 22 Cloudflare ranges at 100–360, and
   the implicit `default` DENY (read 2026-09-12). Set the deny LAST: flipping
   it before the allows locks you out of your own origin. Cloudflare publishes
   new ranges over time and this repository carries no copy of the list — take
   it from `cloudflare.com/ips` at provisioning time, and never delete a range
   you do not recognise, since it may be your own office IP.
4. **Origin secret (Transform Rule):** add a request Transform Rule that injects
   header `X-Origin-Auth: <cf-origin-secret value>` on every request, zone-wide.
   The app checks it (`security.py`) when `CF_ORIGIN_SECRET` is set. This is the
   second layer that defeats a spoofed-Host direct hit.
   ⚠ **Do this while the secret is still an EMPTY container, and prove the rule
   fires before giving it a value** — Cloudflare's request tracer
   (`POST /accounts/{id}/request-tracer/trace`), never inference. The reverse
   order 403s the entire zone with no deploy to explain it; see §5 step 13.
   That order is for the FIRST provisioning. On a rotation, follow §6.4's
   rotation note instead: a new version of the secret, then this rule, then
   both services redeployed.
5. **Rocket Loader:** leave it **off** — the original enabled it, then disabled
   it at the edge on 2026-07-11, and it is not returning. ⚠️ The end-of-`<body>`
   script order in `base.html` is still load-bearing: the App Check boot runs synchronously and htmx/Alpine
   are `defer`, but all resolve in document order — don't reorder them.
6. **Early Hints:** enable it (the app emits the `Link` preload headers).
7. Point `MCP_CANONICAL_ORIGIN` and `AUTHORIZED_USER_EMAIL`'s domain at
   `yourdomain.example`, and update the legal pages / README / SECURITY.
8. **TLS and HSTS at the edge:** set the minimum TLS version to 1.3, and give
   the edge's HSTS the same max-age as the origin's (two years, set in
   `security.py`) so the two never disagree. The portal host also gets its
   rate-limiting rule (§6.9).

### 7.1 Optional — Cloudflare One VPN perimeter (Zero Trust Access & Gateway)

To lock the main practice application (`yourdomain.example`), `/dav/*`, and
`/oauth/authorize` behind VPN-enrolled devices on Cloudflare Zero Trust Free
while leaving `portail.yourdomain.example` public for clients:

1. **Gateway posture check (never `WARP`):** create a **Gateway** device posture
   check (not `WARP`, which accepts any consumer 1.1.1.1 WARP user — `Gateway`
   verifies enrollment in *your* Zero Trust organization) and delete any unused
   `Warp` posture check so it cannot be selected by mistake. Keep Gateway
   **`tls_decrypt` and HTTP antivirus disabled** (preserving end-to-end TLS and
   avoiding certificate-pinned mobile app breakage), keep
   `protocol_detection` enabled, enable Gateway **activity logging**
   (`activity_log.enabled: true`, `redact_pii: false` so the Super
   Administrator can identify which enrolled device triggered a DNS/L4 event
   while `tls_decrypt: false` ensures HTTPS URLs, search queries, and payloads
   are never inspected), and optionally block confirmed DNS security threat
   categories (Malware, Phishing, C2/Botnet, Spyware, Scam, DGA, DNS
   Tunneling, Compromised, Cryptomining) without blocking private IPs or newly
   seen domains.
2. **Device enrollment (`Warp Login App`):** attach your IdP (Microsoft Entra ID
   only; delete any unused `onetimepin` IdP so Entra ID is the sole IdP in the
   Zero Trust account) and restrict enrollment strictly to
   `AUTHORIZED_USER_EMAIL` (`require` that IdP `login_method`). In Microsoft
   Entra ID (**Enterprise applications → Properties**), set **Assignment
   required? = Yes** *after* assigning `AUTHORIZED_USER_EMAIL` under **Users
   and groups**. Do not require a device-posture check on the enrollment app
   itself.
3. **Hybrid Device Profiles:**
   - **Workstations (`os.name in {"windows" "mac" "linux"}`, precedence 10):**
     Split Tunnel **Include** mode containing `yourdomain.example`,
     `<team>.cloudflareaccess.com`, and `login.microsoftonline.com` (browsers
     must keep Secure DNS on OS/automatic so the client sees hostname lookups).
   - **Default profile (mobile `android` / `ios`):** Split Tunnel **Exclude**
     mode (Cloudflare's default local/RFC1918 exclusions plus
     `exclude_office_ips: true`), `captive_portal: 180`, and `auto_connect: 900`.
     On Android, enable **Always-on VPN** in system settings **without** turning
     on « Block connections without VPN », so courthouse/hotel captive portals
     and Wireless Android Auto continue to function.
4. **Public `Bypass` Access applications (exact paths, ≤ 5 destinations each):**
   - Machine MCP/OAuth endpoints: `yourdomain.example/mcp`,
     `yourdomain.example/oauth/token`, `yourdomain.example/oauth/register`,
     `yourdomain.example/oauth/revoke` (`decision: bypass`, `Everyone`).
   - Discovery, Android TWA & static legal pages:
     `yourdomain.example/.well-known/oauth-authorization-server`,
     `yourdomain.example/.well-known/oauth-protected-resource`,
     `yourdomain.example/.well-known/assetlinks.json`,
     `yourdomain.example/privacy`, `yourdomain.example/terms`.
   - Sanitized read-only `.ics` calendar feed (active only after generating a
     link in **Paramètres → Intégrations**):
     `yourdomain.example/calendrier-partage/*` (`decision: bypass`,
     `Everyone`). Protected by a 256-bit token stored solely as its SHA-256
     hash (`hmac.compare_digest`), GET-only, rate-limited (`30 req/min` in
     Flask), `Cache-Control: no-store`, token-redacted in logs/traces
     (`RedactionFilter`), and anonymized to `SUMMARY:Occupé` free/busy blocks
     for every dossier-linked and non-`PUBLIC` item.
   - **Never bypass** `/oauth/authorize`, `/dav/*`, `/.well-known/carddav`, or
     `/.well-known/caldav`.
5. **Root `yourdomain.example` Access application:** attach two reusable
   policies in order:
   1. **`Service Auth` (`non_identity`), Include `Gateway` posture:** passes
      enrolled VPN traffic transparently without a second browser login,
      `CF_Authorization` cookies, or CSP/HTMX session-expiry redirects.
   2. **`Allow`, Include `Email == AUTHORIZED_USER_EMAIL` + Require `Gateway`
      posture:** catches off-VPN requests and answers **`302 Found`** instead
      of a raw `403 Forbidden` — preventing DAVx⁵'s `CollectionsWithoutHomeSetRefresher`
      from wiping local phone calendars/tasks/contacts if a sync runs during a
      brief captive-portal pause (`dav/__init__.py`).
   - Also scope any country-based WAF blocks away from VPN-gated web and DAV
     routes (keeping `CA`/`US` geo-blocking on the public MCP endpoints and
     Turnstile on `portail.yourdomain.example`) so international travel on the
     VPN never triggers Turnstile on HTMX or a `403` DAV wipe, and include
     `/mcp` and `/mcp/server-card` in the `120 req/min` Cloudflare edge
     rate-limiting rule alongside `portail` (excluding VPN-gated `/dav/*` and
     `/.well-known/{carddav,caldav}`, where multi-dossier DAVx⁵ syncs
     legitimately burst above 120 requests/min) so unauthenticated floods
     cannot saturate App Engine workers.
6. **Break-glass recovery:** `dash.cloudflare.com` is outside the Access
   application; if all enrolled devices are ever lost simultaneously, sign in to
   the Cloudflare dashboard (password + 2FA) and disable the root Access app.

---

## 8. First deploy + smoke test

**Deploy** either manually, or by connecting a Cloud Build trigger on push to
`main`.

```bash
cd athena
gcloud app deploy app.yaml --project=$PROJECT
```

⚠ **The trigger does not do one deploy, it does four.** `cloudbuild.yaml` runs the pytest gate, then deploys
`app.yaml`, `portail.yaml`, `dispatch.yaml` and `cron.yaml` in that order, then
prunes old versions **per service**. Three consequences for a first build:

- **Step 2b fails if `portail-svc` does not exist.** The portal's service
  account and its IAM must be provisioned before the trigger is ever fired
  (§6.9).
- **Step 2d needs `cloudscheduler.googleapis.com`** (§6.1). Without it the
  build fails `SERVICE_DISABLED` *after* three services are already deployed.
- **`dispatch.yaml` and `cron.yaml` each REPLACE their whole table.** The two
  files at the repo root are the single complete source; a partial file
  silently removes the rules or jobs it omits.

Deploying `app.yaml` by hand, as above, is the safe way to get the first
service up before any of that exists.

**Smoke test:**
- Visit `https://yourdomain.example` — the login page loads through Cloudflare.
- `gcloud app browse` (direct `*.appspot.com`) should be **403** — proof the
  edge defenses work.
- Log in as the single user; complete Phone MFA.
- Create a dossier, upload a document (verifies signed URLs / the signBlob role
  from §6.4), and confirm it downloads.
- Check **Cloud Logging** for the log name `pallas-athena`.

---

## 9. Seed Québec reference data

Populates courthouse (`ref_greffes`) and tribunal (`ref_juridictions`)
collections used by court-file-number parsing. Idempotent.

```bash
cd athena
# Needs Application Default Credentials — this script does NOT read .env:
export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json
python -m scripts.seed_reference_data
```

> If you are adapting to another jurisdiction (§13), edit the data in
> `scripts/seed_reference_data.py` first.

---

## 10. Optional — DavX5 calendar/contacts sync

Skip this if you don't need Android sync. If you keep it:
- In DavX5, add the account by URL (`https://yourdomain.example/`), with HTTP
  Basic credentials: username = `AUTHORIZED_USER_EMAIL`, password = the plaintext
  whose bcrypt hash is in `dav-password-hash`.
- `/dav/*` is defended by the App Engine firewall, the origin-secret check, the
  bcrypt Basic auth and a per-IP brute-force brake. With the Cloudflare One VPN
  perimeter (§7.1), Cloudflare Access enforces **`Service Auth` (`Gateway`
  posture)** in front of `/dav/*` plus an **`Allow` (`Require: Gateway`)**
  fallback: DAVx⁵ needs neither custom service-token headers nor hostname-wide
  mTLS (which would break the web UI and MCP connector) while the Android
  Cloudflare One client is connected, and receives a harmless **`302`** (never
  a `403`, which triggers local DAVx⁵ collection deletion; `dav/__init__.py`)
  if a sync fires during a brief VPN pause. (Only if you require interactive
  Access without the Cloudflare One client would DAV need its own hostname.)

---

## 11. Optional — MCP connector for Claude

The `/mcp` and `/oauth/*` endpoints are always served (there are no feature switches). Never added in claude.ai, the connector reaches nothing: no token exists until you complete its consent screen yourself — behind your login and MFA — and `/mcp` answers `401` to any call without one. To revoke an active connector at any time: `python -m scripts.revoke_mcp_tokens` (from `athena/`). Writes re-read the live token immediately (`bearer.revalidate_for_write`); cached reads expire within 5 minutes, and Claude must then be re-authorized.

```bash
gcloud firestore fields ttls update expire_at --collection-group=oauth_codes  --enable-ttl --project=$PROJECT
gcloud firestore fields ttls update expire_at --collection-group=oauth_tokens --enable-ttl --project=$PROJECT
```

(TTL is garbage collection only — expiry is enforced in code regardless.)

- With the Cloudflare One VPN perimeter (§7.1), Cloudflare Access **bypasses** only the machine-facing MCP/OAuth endpoints (`/mcp`, `/mcp/server-card`, `/oauth/token`, `/oauth/register`, `/oauth/revoke`, `/.well-known/oauth-*`), keeping `/oauth/authorize` (the consent screen) behind the VPN alongside the web UI and `/dav/*`.
- Add a Cloudflare **Configuration Rule** disabling Browser Integrity Check on `/mcp`, `/mcp/server-card`, `/oauth/*`, and `/.well-known/oauth*` (Claude's server is not a browser), and include `/mcp` and `/mcp/server-card` in the `120 req/min` Cloudflare edge rate-limiting rule (§7.1); watch Security → Events for Super Bot Fight Mode challenging Anthropic's egress.
- In claude.ai: **Settings → Connectors → Add custom connector →** `https://yourdomain.example/mcp`, then complete Firebase login + MFA on the consent screen and click **« Autoriser »**.
- **Read the consent screen before ticking.** `athena/mcp/disclosure.py` assembles the read summary, the per-family write summary (including accounting registers), and the « jamais » clauses; `tests/mcp/test_mcp_oauth.py` holds it to a word budget. One checkbox (**« Autoriser aussi les écritures »**) grants all `athena:write` tools. Because scopes freeze at consent with no code-side version gate, any release that changes write capabilities requires a manual **revoke → deploy → re-consent** cycle (`python -m scripts.revoke_mcp_tokens`, remove the connector in claude.ai, deploy, then re-add and re-consent).
- **The upload ticket requires claude.ai egress to `storage.googleapis.com`:** `begin_upload` issues a write-only GCS resumable link with a 1-hour ticket TTL; allow code-execution network egress to `storage.googleapis.com` in your claude.ai organization settings so uploads succeed (`document`, `gabarit`, `piece_justificative`).
- **Issued invoices consume real numbers:** `create_invoice` atomically claims `counters/invoices-{year}` (`YYYY-F###`); never smoke-test it against production (use `preview_invoice` instead).
- **Dossier status changes sync to DavX5 and compliance writes are presumed:** `set_dossier_status` runs the DavX5 drain/restore (repairable via « Resynchroniser le téléphone » if incomplete); `record_kyc_status` marks entries `présumé` until confirmed by the lawyer in the web UI.
- **Avoid MCP writes during a deploy window or rollback across idempotency state changes:** `mcp/write_support.py` tracks `pending`, `committed`, and `partial` claims in `mcp_idempotency`; pause scheduled Claude write jobs during traffic splits or rollbacks across incompatible versions.
- **Connector & plugin sync:** after changing MCP tools or descriptions, verify `cd athena && python -m scripts.exporter_plugin_athena --check` and update the packaged plugin mirror if needed.

---

## 12. Optional — Android TWA

Only if you want an installable Android app. Build the TWA (e.g. with
[Bubblewrap](https://github.com/GoogleChromeLabs/bubblewrap)), enrol it in Play
App Signing, then replace the `package_name` and `sha256_cert_fingerprints` in
the `assetlinks.json` route in [main.py](athena/main.py) with **your** package
name and Play App Signing SHA-256, and redeploy.

---

## 13. Adapting to another jurisdiction / language / user model

This app is Québec-, French-, and single-user-specific. Honest scope:

- **Taxes:** `models/invoice.py` hardcodes GST 5 % / QST 9.975 % (non-compounded).
  Replace with your jurisdiction's rates/rules.
- **Judicial deadlines:** `utils/deadlines.py` implements art. 83 C.p.c. + Québec
  statutory holidays. Replace with your rules.
- **Court files & reference data:** `models/reference.py` +
  `scripts/seed_reference_data.py` (courthouse/tribunal parsing and data).
- **Protocol templates:** `models/protocol.py` (CQ/CS templates).
- **Language:** all UI text is hardcoded French with no i18n framework —
  translating is a template-wide effort, not a config toggle.
- **Multi-user:** the single-user model is enforced server-side and the Firestore
  collections are flat (not user-scoped). Multi-tenancy is a substantial rewrite.

---

## 14. Local development

```bash
cp .env.example .env        # then fill it in (see §4.1); PowerShell: Copy-Item
pip install -r athena/requirements.txt
pip install -r athena/requirements-dev.txt

cd athena
python -m scripts.check_config       # sanity-check your .env
flask --app main run --debug         # http://127.0.0.1:5000
python -m pytest tests/ -q
```

⚠ **`flask run --debug` alone does not work here, and its error message is
the giveaway.** There is no `app.py`, no `wsgi.py` and no `FLASK_APP`, so
Flask answers *« Could not locate a Flask application »*. The app factory
lives in `main.py`, hence `--app main`.

⚠ **`gunicorn` does not run on Windows** — it imports `fcntl`, which is
POSIX-only (`ModuleNotFoundError: No module named 'fcntl'`, measured). The
production-like check is a Linux/macOS/WSL step; on Windows the deploy
itself is the first place the `app.yaml` entrypoint is exercised. On a POSIX
box it is `gunicorn -b :8080 main:app`, run from `athena/`.

Notes:
- **Firestore emulator** (`gcloud emulators firestore start`) requires exporting
  `FIRESTORE_EMULATOR_HOST` before running Flask/scripts — otherwise the Admin
  SDK targets **live** Firestore via Application Default Credentials.
  ⚠ And point it at something that is actually **listening**: `main.py`
  registers a context processor for the Réception badge that runs a Firestore
  aggregation on **every template render**, and its fail-open catches
  exceptions, not an unreachable host. Aimed at a dead port, every page of the
  application therefore **hangs** instead of erroring.
- `scripts/seed_reference_data.py` does **not** read `.env`; it needs
  `GOOGLE_APPLICATION_CREDENTIALS` / ADC.
- For local MCP testing, run on `:8080` (or set `MCP_CANONICAL_ORIGIN` to match
  your port) and mint a dev token: `python -m scripts.mint_dev_token`.
- If you have not enrolled Phone MFA locally, set `REQUIRE_MFA=false` in `.env`.

---

## 15. Operations

- **Backups / DR:** see [SECURITY.md](SECURITY.md#data-handling). Configure Firestore scheduled backups (or Point-in-Time Recovery) and Firebase Storage object versioning for *your* project — they are per-project settings, not code.
- **Monitoring:** Cloud Logging (log name `pallas-athena`) and Cloud Trace. The event/span vocabulary is in [OBSERVABILITY.md](OBSERVABILITY.md). Logs default to the `global` region — see §6.8 to keep them in Montréal.
- **CSP:** Enforced with a per-request nonce on `script-src` (`build_csp` in `security.py`, no `'unsafe-inline'`); violations post to `/csp-report` (`report-uri`) and log as `csp_violation`.
- **Rollback:** Cloud Build keeps the 3 most-recent non-serving versions (`gcloud app versions list`, then `gcloud app services set-traffic default --splits=<VERSION>=1`).
- **Cold starts:** `min_instances: 0` (in `app.yaml`) trades a cold start for zero standing cost; set `1` to keep an always-on instance.
- **Dependencies:** edit `athena/requirements.in`, then re-lock from `athena/`:
  `uv pip compile requirements.in --python-version 3.13 --universal --generate-hashes -o requirements.txt`
  (never hand-edit `requirements.txt`). After Dependabot bumps, re-run the matching Change Impact Assessment checks in `AGENTS.md` / `CLAUDE.md` / `GEMINI.md`. If a Dependabot PR on `/athena` regenerates a Linux-only lock under `--universal`, close it and re-lock with the command above.
- **Frontend assets:** if you change Tailwind classes, recompile `static/src/app.input.css` → `static/vendor/app.<hash>.css`, then fan the new hash out to **five** sites — `templates/base.html`, `templates/auth/login.html`, **`client/templates/base.html`**, `static/sw.js` (bumping `STATIC_CACHE` with it), and the Early Hints lists in `security.py` — and delete the old hashed file.
  ⚠ Never omit `client/templates/base.html` or leave old `app.*.css` files behind (`Immutable` 1-year cache serves unstyled pages silently). `@source` lines in `athena/static/src/app.input.css` define the complete scan set. From repo root:

  ```bash
  TW=$(sed -n 's/.*@tailwindcss\/cli@\([0-9.]*\).*/\1/p' athena/static/src/app.input.css)
  npm install --no-save --no-package-lock "@tailwindcss/cli@${TW:?}" "tailwindcss@${TW:?}"
  npx "@tailwindcss/cli@${TW:?}" -i athena/static/src/app.input.css -o athena/static/vendor/app.css --minify
  H=$(sha256sum athena/static/vendor/app.css | cut -c1-8)
  mv athena/static/vendor/app.css "athena/static/vendor/app.$H.css"
  ```

  Delete `node_modules` afterward (`git grep -l` confirms all hash updates). The App Check bootstrap (`static/vendor/appcheck-boot.<hash>.js`) follows the same rule across `templates/base.html`, `static/sw.js`, and `security.py`.
- **Overdue invoice sweep (`FACTURES_RETARD_ACTIF`):** `/taches/factures/retards` runs daily at 09:00 Montréal time behind `FACTURES_RETARD_ACTIF` in `athena/app.yaml`. Preview affected invoices read-only first (`cd athena && python -m scripts.apercu_factures_echues`); flip `FACTURES_RETARD_ACTIF` to `"true"` or `"false"` in `athena/app.yaml` and push to `main`.

---

## 16. Troubleshooting

| Symptom | Likely cause |
|---|---|
| A list view is unexpectedly empty | A composite index hasn't finished building (§6.3). Check Firestore → Indexes. |
| `403` on every request | You're hitting App Engine directly — use the Cloudflare hostname. `*.appspot.com` is blocked by design. |
| Document upload/download fails silently in prod | Missing `roles/iam.serviceAccountTokenCreator` (self) on the App Engine SA (§6.4). |
| Login rejected with *"Accès non autorisé"* | The Firebase user's email ≠ `AUTHORIZED_USER_EMAIL`. |
| Login rejected after password entry | `REQUIRE_MFA=true` but no second factor enrolled. |
| Warning about App Check in prod logs | `RECAPTCHA_ENTERPRISE_SITE_KEY` unset — App Check is fail-open. |
| DavX5 silently won't sync | A DAV Basic-Auth mismatch, or the account was not re-added after a DAV collection layout change. Test the endpoint with `curl` first — an anonymous `PROPFIND /dav/` must answer `401 WWW-Authenticate: Basic`. |
| Word shows a "repair" prompt on a generated doc | A template-engine change introduced a `docxtpl`/`python-docx` round-trip — forbidden (see CLAUDE.md). |

---

## 17. The steps no command can verify

`python -m scripts.provision` reports everything a read-only `gcloud` call can
establish. These are the rest — console work, edge configuration, a directory
you do not own. They carry **stable ids**, the same ones the script prints
under « à la main », so a checklist and a report can refer to the same thing.

This table is GENERATED from the `manual` rows of
[`athena/utils/deployment_inventory.py`](athena/utils/deployment_inventory.py)
and pinned against them by a test.

| Id | Step | What « done » looks like |
|---|---|---|
| `firebase-auth` | Firebase Auth : fournisseur mot de passe + lien courriel | activés dans la console, domaine du portail autorisé |
| `utilisateur-unique` | L'utilisateur unique, et son second facteur | un seul compte, l'adresse d'AUTHORIZED_USER_EMAIL, MFA inscrite |
| `seau-firebase-storage` | Seau Firebase Storage par défaut | initialisé dans la console, nom == FIREBASE_STORAGE_BUCKET |
| `app-check` | App Check + clé reCAPTCHA Enterprise | application web enregistrée, clé du domaine du portail incluse |
| `cloudflare` | Cloudflare : DNS, Full (Strict), Transform Rule, Configuration Rule | la Transform Rule zone-wide PROUVÉE par le traceur de requêtes AVANT que cf-origin-secret n'existe |
| `entra` | Entra ID : inscription d'application + permissions Graph | Mail.Send et Calendars.ReadWrite, consentement administrateur |
| `declencheur-cloud-build` | Déclencheur Cloud Build sur push vers main | connecté au dépôt, exécutant cloudbuild.yaml |

Each one fails in its own way when skipped, and the script prints that
consequence beside it. Three are worth repeating here because their failure is
**silent**: App Check fails OPEN, so the application works and the protection
simply does not exist; a Cloudflare Transform Rule created *after*
`cf-origin-secret` makes the site answer 403 everywhere with no deploy to
explain it; and an Entra permission change takes 30 minutes to 2 hours to
leave the Exchange cache, so « it still works » proves nothing about a
revocation you just made.

---

**See also:** [README.md](README.md) · [SECURITY.md](SECURITY.md) ·
[CLAUDE.md](CLAUDE.md) (core principles and specifications) ·
[OBSERVABILITY.md](OBSERVABILITY.md)
