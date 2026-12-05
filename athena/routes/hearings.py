"""Hearing / calendar routes — list, detail, create, edit, delete."""

import unicodedata
import uuid
from datetime import date, datetime, timedelta, timezone

from tz import mtl_to_utc, to_mtl

from flask import (
    Blueprint,
    Response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.routing import BuildError

from auth import login_required
from config import Config
from dav.sync import bump_ctag, collection_for, record_tombstone, relocate_resource
from models.audit_event import record_deletion
from models import transcription_reunion as tr_model
from security import safe_internal_redirect, sanitize
from services import disponibilites
from services import transcription_reunion
from utils import dav_classification, graph_teams, recurrence
from utils.client_lang import (
    CLIENT_LANGUAGE_REQUIRED,
    VALID_CLIENT_LANGUAGES,
    normalize_client_language,
    resolve_parties_client_language,
)
from utils.deadlines import today_mtl
from utils.graph import GraphError, GraphNotConfigured
from utils.logging_setup import (
    log_bookings_event,
    log_hearing_series_event,
    log_unexpected,
    sanitize_log_value,
)
from utils.rendez_vous_defaults import default_agenda_for_hearing_type
from utils.validators import normalize_email
from models.hearing import (
    FORUM_LABELS,
    HEARING_NOT_FOUND,
    HEARING_TYPE_COLORS,
    HEARING_TYPE_LABELS,
    HEARING_TITLE_SUGGESTIONS,
    MODALITE_LABELS,
    QUICK_LOCATIONS,
    REMINDER_LABELS,
    STATUS_LABELS,
    TRANSCRIPT_STATUS_LABELS,
    VALID_HEARING_TYPES,
    VALID_HEARING_TYPES_EXTRAJUDICIAIRE,
    VALID_HEARING_TYPES_JUDICIAIRE,
    VALID_MODALITES,
    VALID_REMINDER_MINUTES,
    VALID_STATUSES,
    before_day,
    civil_day_ceiling,
    civil_day_floor,
    create_hearing,
    create_hearing_series,
    delete_hearing,
    delete_series,
    forum_of,
    get_hearing,
    get_hearing_strict,
    list_hearings,
    list_hearings_in_range,
    list_hearings_window,
    list_series,
    occurrence_day,
    on_or_after_day,
    unlink_hearing,
    update_hearing,
    validate_hearing_data,
)
from models.concurrency import READ_UNAVAILABLE_ERROR
from models.dossier import (
    get_dossier,
    VALID_COURTS,
)
from models import document as document_model
from models import folder as folder_model
from models import note as note_model
from models import task as task_model
from utils import deadlines as deadlines_util
from models.partie import get_partie
from models.rendez_vous_reglages import get_rendez_vous_reglages
from routes import edit_conflict
from routes._helpers import (
    dossier_search_fragment,
    enrich_dossier_labels,
    is_htmx,
    parse_date_input,
    redirect_after_post,
    with_query,
)

hearings_bp = Blueprint("hearings", __name__, url_prefix="/audiences")


_is_htmx = is_htmx


_parse_date = parse_date_input


def _parse_datetime(date_str: str, time_str: str) -> datetime | None:
    """Parse separate date and time strings into a UTC datetime.

    The user enters times in Montreal local time; we convert to UTC
    before storage.
    """
    if not date_str or not date_str.strip():
        return None
    date_str = date_str.strip()
    time_str = (time_str or "").strip()
    try:
        if time_str:
            naive = datetime.strptime(
                f"{date_str} {time_str}", "%Y-%m-%d %H:%M"
            )
        else:
            naive = datetime.strptime(date_str, "%Y-%m-%d")
        return mtl_to_utc(naive)
    except ValueError:
        return None


def _parse_int(value: str, default: int = 0) -> int:
    """Parse string to int with a default fallback."""
    if not value or not value.strip():
        return default
    try:
        return int(value.strip())
    except (ValueError, TypeError):
        return default


def _form_dates(hearing: dict | None) -> dict:
    """The four date/time inputs of the hearing form, read in the convention
    the hearing is STORED in — so that saving the form unchanged writes the
    same slot back.

    A timed hearing is an instant: its date and times are the Montréal ones.
    An all-day hearing is a civil DATE stored at midnight UTC, whose end is
    EXCLUSIVE (RFC 5545, what the phone and the Outlook mirror read): its
    date is the UTC date — ``to_mtl`` would show the evening BEFORE, and the
    form used to write that earlier date back, moving the event one day
    earlier on every save — and « Date de fin » shows the LAST day, blank
    for a one-day event. ``_form_data`` reads that field back the same way.
    """
    out = {"start_date": "", "start_time": "09:00",
           "end_time": "10:00", "end_date": ""}
    if not hearing:
        return out
    start = hearing.get("start_datetime")
    end = hearing.get("end_datetime")
    if not isinstance(start, datetime):
        return out
    if hearing.get("all_day"):
        day = start.astimezone(timezone.utc).date()
        out["start_date"] = day.isoformat()
        if isinstance(end, datetime):
            end_day = end.astimezone(timezone.utc).date()
            if end_day - timedelta(days=1) > day:
                out["end_date"] = (end_day - timedelta(days=1)).isoformat()
        return out
    local_start = to_mtl(start)
    out["start_date"] = local_start.strftime("%Y-%m-%d")
    out["start_time"] = local_start.strftime("%H:%M")
    if isinstance(end, datetime):
        out["end_time"] = to_mtl(end).strftime("%H:%M")
    return out


def _template_context() -> dict:
    """Return shared template context for hearing views."""
    reglages = get_rendez_vous_reglages()
    teams_default_agendas = {
        t: default_agenda_for_hearing_type(reglages, t)
        for t in VALID_HEARING_TYPES_EXTRAJUDICIAIRE
    }
    teams_default_agendas_en = {
        t: default_agenda_for_hearing_type(reglages, t, lang="en")
        for t in VALID_HEARING_TYPES_EXTRAJUDICIAIRE
    }
    return {
        "form_dates": _form_dates,
        "hearing_type_labels": HEARING_TYPE_LABELS,
        "hearing_type_colors": HEARING_TYPE_COLORS,
        "hearing_title_suggestions": HEARING_TITLE_SUGGESTIONS,
        "status_labels": STATUS_LABELS,
        "reminder_labels": REMINDER_LABELS,
        "valid_hearing_types": VALID_HEARING_TYPES,
        # Two-tier vocabulary: the form filters types by the derived forum.
        "valid_hearing_types_judiciaire": VALID_HEARING_TYPES_JUDICIAIRE,
        "valid_hearing_types_extrajudiciaire": VALID_HEARING_TYPES_EXTRAJUDICIAIRE,
        "forum_labels": FORUM_LABELS,
        "forum_of": forum_of,
        "modalite_labels": MODALITE_LABELS,
        "valid_modalites": VALID_MODALITES,
        "valid_statuses": VALID_STATUSES,
        "valid_reminder_minutes": VALID_REMINDER_MINUTES,
        "valid_classifications": dav_classification.VALID_CLASSIFICATIONS,
        "classification_labels": dav_classification.CLASSIFICATION_LABELS_FR,
        "effective_classification": dav_classification.effective_classification,
        "valid_courts": VALID_COURTS,
        "quick_locations": QUICK_LOCATIONS,
        # Séries récurrentes. FREQUENCY_LABELS porte "" en tête (« Ne se
        # répète pas »), donc le select s'ouvre sur le cas non récurrent.
        "frequency_labels": recurrence.FREQUENCY_LABELS,
        "max_serie_occurrences": recurrence.MAX_SERIE_OCCURRENCES,
        "serie_id": "",
        "serie_rule": None,
        "serie_label": "",
        "teams_reunions_actif": bool(
            Config.TEAMS_REUNIONS_ACTIF and Config.teams_configured()
        ),
        "teams_default_agendas": teams_default_agendas,
        "teams_default_agendas_en": teams_default_agendas_en,
        "generer_teams": False,
        "teams_lang": "",
        "teams_attendee_emails": "",
        "teams_agenda": teams_default_agendas.get("consultation", ""),
        "message": "",
        "erreur": "",
    }


def _enrich_dossier_info(data: dict) -> tuple[dict, list[str]]:
    """Attach the denormalized dossier labels; return (data, errors).

    A hearing may legitimately have NO dossier (a standalone agenda event,
    synced under « Général »), so an unresolvable dossier_id can no longer
    be blanked: the model accepts "" and the court date would quietly move
    to « Général » — off the dossier's calendar tab, into another DAV
    collection on the phone — with a success redirect. « Aucun dossier
    choisi » and « dossier introuvable » must stay distinguishable, so the
    second is refused (the notes doctrine, routes/notes._enrich_dossier_info).
    An EMPTY id is still « no dossier ».
    """
    return enrich_dossier_labels(
        data,
        strict=True,
        resolver=get_dossier,
        not_found_error=(
            "Dossier introuvable. Choisissez un dossier existant, ou laissez "
            "le champ vide pour classer l'audience dans « Général »."
        ),
    )


def _form_data() -> dict:
    """Extract hearing fields from the submitted form."""
    f = request.form
    all_day = f.get("all_day") == "on"

    if all_day:
        start_dt = _parse_date(f.get("start_date", ""))
        # « Date de fin » is the LAST day of the event (what _form_dates
        # shows); storage keeps the EXCLUSIVE end the phone and the Outlook
        # mirror read — the midnight after it. Blank → one day (the model's
        # default end).
        end_dt = _parse_date(f.get("end_date", ""))
        if end_dt is not None:
            end_dt += timedelta(days=1)
    else:
        start_dt = _parse_datetime(f.get("start_date", ""), f.get("start_time", ""))
        end_dt = _parse_datetime(f.get("start_date", ""), f.get("end_time", ""))

    hearing_type = f.get("hearing_type", "audience")
    is_judiciaire = forum_of(hearing_type) == "judiciaire"

    out = {
        "dossier_id": f.get("dossier_id", "").strip(),
        "title": f.get("title", "").strip(),
        "hearing_type": hearing_type,
        "start_datetime": start_dt,
        "end_datetime": end_dt,
        "all_day": all_day,
        "location": f.get("location", "").strip(),
        "court": f.get("court", "").strip() if is_judiciaire else "",
        "judge": f.get("judge", "").strip() if is_judiciaire else "",
        "notes": f.get("notes", "").strip(),
        "reminder_minutes": _parse_int(f.get("reminder_minutes", ""), 1440),
        "status": f.get("status", "à_confirmer"),
        "modalite": f.get("modalite", "présentiel"),
        "conference_uri": f.get("conference_uri", "").strip(),
    }
    raw_cls = f.get("classification", "").strip()
    if raw_cls:
        out["classification"] = raw_cls
    return out


def _parse_day(value: str) -> "date | None":
    """A ``YYYY-MM-DD`` form value as a plain calendar date."""
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        return None


def _recurrence_from_form() -> tuple[str, "int | None", "date | None"]:
    """(fréquence, nombre, date de fin) — ("", None, None) si non récurrent.

    Exactement UNE borne est transmise, l'autre reste None : c'est
    ``recurrence.validate_rule`` qui refuse zéro ou deux bornes, en français,
    côté serveur. Le formulaire pose la même règle, mais un formulaire n'est
    pas une garde — ``_parse_int`` accepte les négatifs et les valeurs
    astronomiques, que le modèle borne indépendamment.
    """
    f = request.form
    frequence = f.get("frequence", "").strip()
    if not frequence:
        return "", None, None
    if f.get("fin_mode", "count") == "date":
        return frequence, None, _parse_day(f.get("fin_date", ""))
    return frequence, _parse_int(f.get("fin_count", ""), 0), None


# ── Dossier search (for autocomplete in forms) ───────────────────────────


@hearings_bp.route("/dossier-search")
@login_required
def dossier_search() -> str:
    """HTMX autocomplete endpoint for dossier selection."""
    return dossier_search_fragment(request.args.get("q", ""))


# ── List (Calendar view) ─────────────────────────────────────────────────


def _keep_calendar(hearing: dict) -> bool:
    """True when a hearing belongs in the Calendar view (Bookings, L2).

    The list functions already drop « refusée »; the Calendar additionally
    hides « annulée_client » (a client-cancelled reservation), keeping only
    confirmed events and « à_confirmer » imports (which render with a badge).
    """
    return (hearing.get("confirmation") or "") in ("", "à_confirmer")


def _matches_filters(
    hearing: dict, hearing_type_filter: str, status_filter: str
) -> bool:
    """Apply the optional type/status filters to one hearing.

    Mirrors the legacy list_hearings semantics: unknown filter values are
    ignored rather than matching nothing.
    """
    if (
        hearing_type_filter
        and hearing_type_filter in VALID_HEARING_TYPES
        and hearing.get("hearing_type") != hearing_type_filter
    ):
        return False
    if (
        status_filter
        and status_filter in VALID_STATUSES
        and hearing.get("status") != status_filter
    ):
        return False
    return True


@hearings_bp.route("/")
@login_required
def hearing_list() -> str:
    """Render the hearing calendar / list view."""
    view = request.args.get("view", "list")
    hearing_type_filter = request.args.get("type", "").strip()
    status_filter = request.args.get("status", "").strip()
    month_str = request.args.get("month", "")
    serie_id = request.args.get("serie", "").strip()

    now = datetime.now(timezone.utc)
    now_mtl = to_mtl(now)

    if serie_id:
        # Vue d'une seule chaîne : sans elle il n'y a aucun moyen de vérifier
        # qu'une action de série a fait ce qu'on lui a demandé, et la liste
        # ordinaire se coupe à 100 lignes sans commande pour aller plus loin.
        # Le contenu n'est pas filtré : on veut la chaîne ENTIÈRE.
        try:
            rows = list_series(serie_id)
        except Exception:
            rows = []
        aujourd_hui = today_mtl()
        upcoming = [
            r for r in rows if (occurrence_day(r) or aujourd_hui) >= aujourd_hui
        ]
        past = [
            r for r in rows if (occurrence_day(r) or aujourd_hui) < aujourd_hui
        ]
        past.reverse()
        ctx = _template_context()
        ctx.update(
            upcoming=upcoming,
            past=past,
            view="list",
            hearing_type_filter="",
            status_filter="",
            now=now,
            serie_id=serie_id,
            serie_rule=(rows[0].get("serie_rule") if rows else None),
            serie_label=recurrence.describe(
                rows[0].get("serie_rule") if rows else None
            ),
            message=sanitize(request.args.get("message", ""), max_length=300),
            erreur=sanitize(request.args.get("erreur", ""), max_length=300),
        )
        if _is_htmx():
            return render_template("hearings/_hearing_rows.html", **ctx)
        return render_template("hearings/list.html", **ctx)

    if view == "month":
        # Parse month param (YYYY-MM) or use current month (in Montreal tz)
        if month_str:
            try:
                year, month = int(month_str[:4]), int(month_str[5:7])
            except (ValueError, IndexError):
                year, month = now_mtl.year, now_mtl.month
        else:
            year, month = now_mtl.year, now_mtl.month

        # Build calendar grid data
        import calendar
        cal = calendar.Calendar(firstweekday=0)  # Monday first
        month_days = cal.monthdayscalendar(year, month)

        # The month's CIVIL days, first through last. The read opens at
        # civil_day_floor(first) (midnight UTC — an all-day hearing's start,
        # the earlier of a day's two starts) and ends at
        # civil_day_ceiling(last) (midnight Montréal after the last day);
        # every row is then placed by occurrence_day and KEPT only when that
        # day is in this month — the over-fetch brings back the previous
        # month's last evening and the next month's first all-day hearings.
        # The window was [1st 00:00 UTC, next 1st 00:00 UTC] with cells keyed
        # on to_mtl(start).day: every all-day hearing sat one cell early (the
        # 1st's in cell 30/31 of the SAME month), the previous month's last
        # evening landed in cell 30/31, and this month's last evening after
        # 20:00/19:00 was missing.
        first_day = date(year, month, 1)
        last_day = date(year, month, calendar.monthrange(year, month)[1])

        # The month range is pushed server-side (bounded read) instead of
        # streaming the whole collection; type/status filters then apply
        # in Python over the (small) month window.
        #
        # Bookings (L2): the Calendar shows confirmed + « à_confirmer » (badged)
        # but NOT annulée_client (decision D-L2-2). include_unconfirmed=True
        # surfaces them; _keep_calendar drops annulée_client. DavX5/MCP stay on
        # the default (confirmed only), so a pending reservation never syncs.
        hearings = []
        day_hearings: dict[int, list[dict]] = {}
        for h in list_hearings_in_range(
            civil_day_floor(first_day),
            civil_day_ceiling(last_day),
            include_unconfirmed=True,
        ):
            if not (
                _matches_filters(h, hearing_type_filter, status_filter)
                and _keep_calendar(h)
            ):
                continue
            day = occurrence_day(h)
            if day is None or (day.year, day.month) != (year, month):
                continue
            hearings.append(h)
            day_hearings.setdefault(day.day, []).append(h)

        # Prev / next month
        if month == 1:
            prev_month = f"{year - 1}-12"
        else:
            prev_month = f"{year}-{month - 1:02d}"
        if month == 12:
            next_month = f"{year + 1}-01"
        else:
            next_month = f"{year}-{month + 1:02d}"

        # French month name
        month_names = [
            "", "janvier", "février", "mars", "avril", "mai", "juin",
            "juillet", "août", "septembre", "octobre", "novembre", "décembre"
        ]
        month_label = f"{month_names[month]} {year}"

        ctx = _template_context()
        ctx.update(
            hearings=hearings,
            view=view,
            hearing_type_filter=hearing_type_filter,
            status_filter=status_filter,
            month_days=month_days,
            day_hearings=day_hearings,
            year=year,
            month=month,
            month_label=month_label,
            prev_month=prev_month,
            next_month=next_month,
            current_month=f"{year}-{month:02d}",
        )

        if _is_htmx():
            return render_template("hearings/_month_grid.html", **ctx)
        return render_template("hearings/list.html", **ctx)

    else:
        # List view. Not paginated (matching the existing UX), but bounded
        # server-side instead of streaming the whole collection: the next
        # 100 hearings from TODAY's civil day on (chronological) and, only
        # when a filter is active, the 100 most recent before it (reverse
        # chronological). Type/status filters apply in Python over each
        # bounded window.
        #
        # The split is by CIVIL day (occurrence_day), never by the instant
        # `now`: an all-day hearing is stored at midnight UTC — 20:00/19:00
        # the evening before in Montréal — so a window opened at `now`
        # dropped it from the evening before its own day. The upcoming read
        # starts at civil_day_floor(today) (midnight UTC, the earlier of the
        # day's two starts) and the past read ends before
        # civil_day_ceiling(yesterday) (midnight Montréal); the rows the two
        # reads share — the previous evening's timed hearings and today's
        # all-day ones — are sent to exactly one side by occurrence_day.
        # Today's timed hearings stay listed for the whole day, as on the
        # dossier tab, the dashboard and the MCP agenda.
        #
        # The default view is forward-looking: past hearings (and cancelled
        # future ones) surface ONLY through the type/status filters — the
        # collapsed « Passées » disclosure was removed 2026-07-23. Skipping
        # the past-window query when nothing will display it saves the reads.
        filters_active = bool(hearing_type_filter or status_filter)
        today = today_mtl()

        # Bookings (L2): include « à_confirmer » (badged) in the Calendar, but
        # drop annulée_client via _keep_calendar (D-L2-2). See the month view.
        upcoming_window = [
            h
            for h in on_or_after_day(
                list_hearings_window(
                    civil_day_floor(today),
                    direction="upcoming",
                    include_unconfirmed=True,
                ),
                today,
            )
            if _matches_filters(h, hearing_type_filter, status_filter)
            and _keep_calendar(h)
        ]

        # Cancelled future hearings belong with « Passées » (existing UX).
        upcoming = [
            h for h in upcoming_window if h.get("status") != "annulée"
        ]

        past: list[dict] = []
        if filters_active:
            past = [
                h for h in upcoming_window if h.get("status") == "annulée"
            ] + [
                h
                for h in before_day(
                    list_hearings_window(
                        civil_day_ceiling(today - timedelta(days=1)),
                        direction="past",
                        include_unconfirmed=True,
                    ),
                    today,
                )
                if _matches_filters(h, hearing_type_filter, status_filter)
                and _keep_calendar(h)
            ]
            # Past: reverse chronological
            past.sort(
                key=lambda h: h.get("start_datetime")
                or datetime.min.replace(tzinfo=timezone.utc),
                reverse=True,
            )

        ctx = _template_context()
        ctx.update(
            upcoming=upcoming,
            past=past,
            view=view,
            hearing_type_filter=hearing_type_filter,
            status_filter=status_filter,
            now=now,
            message=sanitize(request.args.get("message", ""), max_length=300),
            erreur=sanitize(request.args.get("erreur", ""), max_length=300),
        )

        if _is_htmx():
            return render_template("hearings/_hearing_rows.html", **ctx)
        return render_template("hearings/list.html", **ctx)


# ── Create ────────────────────────────────────────────────────────────────


def _collect_client_emails(dossier: dict) -> str:
    """Best-effort comma-separated client emails for Teams invite prefill."""
    emails: list[str] = []
    seen: set[str] = set()
    for pid in dossier.get("client_ids") or []:
        partie = get_partie(pid)
        if not partie:
            continue
        addr = normalize_email(partie.get("email") or "")
        if addr and addr not in seen:
            seen.add(addr)
            emails.append(addr)
    return ", ".join(emails)


def _resolve_dossier_client_language(dossier: dict) -> str:
    """Resolve unambiguous 'fr'/'en' language from dossier clients."""
    parties = [get_partie(pid) for pid in dossier.get("client_ids") or []]
    return resolve_parties_client_language(parties)


@hearings_bp.route("/new")
@login_required
def hearing_new() -> str:
    """Render the empty hearing form."""
    ctx = _template_context()
    dossier_id = request.args.get("dossier_id", "")
    prefilled = None
    teams_attendee_emails = ""
    teams_lang = ""
    if dossier_id:
        dossier = get_dossier(dossier_id)
        if dossier:
            prefilled = {
                "dossier_id": dossier["id"],
                "dossier_file_number": dossier.get("file_number", ""),
                "dossier_title": dossier.get("title", ""),
                "court": dossier.get("tribunal", ""),
            }
            teams_attendee_emails = _collect_client_emails(dossier)
            teams_lang = _resolve_dossier_client_language(dossier)
    agenda_map = (
        ctx["teams_default_agendas_en"]
        if teams_lang == "en"
        else ctx["teams_default_agendas"]
    )
    ctx.update(
        hearing=prefilled, errors=[],
        teams_attendee_emails=teams_attendee_emails,
        teams_lang=teams_lang,
        teams_agenda=agenda_map.get("consultation", ""),
        return_to=safe_internal_redirect(request.args.get("return_to"), ""),
    )
    return render_template("hearings/form.html", **ctx)


@hearings_bp.route("/", methods=["POST"])
@login_required
def hearing_create() -> str:
    """Handle new hearing form submission."""
    data = _form_data()
    data, link_errors = _enrich_dossier_info(data)
    return_to = safe_internal_redirect(request.form.get("return_to"), "")
    frequence, count, until = _recurrence_from_form()
    generer_teams = request.form.get("generer_teams") == "on"
    raw_teams_lang = request.form.get("teams_lang", "")
    raw_emails = request.form.get("teams_attendee_emails", "")
    raw_agenda = (
        request.form.get("teams_agenda", "")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .strip()
    )

    def _reject(errors: list[str]) -> str:
        ctx = _template_context()
        data["dossier_file_number"] = data.get(
            "dossier_file_number", request.form.get("dossier_display", "")
        )
        data["dossier_title"] = data.get("dossier_title", "")
        ctx.update(
            hearing=data,
            errors=errors,
            return_to=return_to,
            generer_teams=generer_teams,
            teams_lang=normalize_client_language(raw_teams_lang),
            teams_attendee_emails=raw_emails,
            teams_agenda=raw_agenda,
        )
        return render_template("hearings/form.html", **ctx)

    if link_errors:
        # Re-rendered at 200 like every refusal here: htmx swaps only 2xx.
        return _reject(link_errors)

    if generer_teams:
        if not (Config.TEAMS_REUNIONS_ACTIF and Config.teams_configured()):
            return _reject([
                "La génération automatique de réunions Microsoft Teams est désactivée ou incomplète."
            ])
        if forum_of(data.get("hearing_type", "")) != "extrajudiciaire":
            return _reject([
                "La génération automatique de réunions Teams est réservée aux événements extrajudiciaires."
            ])
        if data.get("modalite") != "visioconférence":
            return _reject([
                "La modalité doit être « Visioconférence » pour générer une réunion Teams."
            ])
        if data.get("all_day") or frequence:
            return _reject([
                "La génération automatique de réunions Teams ne s'applique pas aux journées entières ni aux séries."
            ])
        if data.get("status") == "annulée":
            return _reject([
                "Impossible de générer une réunion Teams pour un événement déjà marqué « annulée »."
            ])

        parsed_emails: list[str] = []
        seen_emails: set[str] = set()
        for tok in raw_emails.split(","):
            part = tok.strip()
            if not part:
                continue
            norm = normalize_email(part)
            if not norm:
                return _reject([
                    f"Adresse courriel d'invité invalide : « {sanitize(part, max_length=80)} »."
                ])
            if norm not in seen_emails:
                seen_emails.add(norm)
                parsed_emails.append(norm)

        teams_lang = normalize_client_language(raw_teams_lang)
        if teams_lang not in VALID_CLIENT_LANGUAGES:
            return _reject([CLIENT_LANGUAGE_REQUIRED])

        if not raw_agenda:
            raw_agenda = default_agenda_for_hearing_type(
                get_rendez_vous_reglages(),
                data.get("hearing_type", ""),
                lang=teams_lang,
            )
        if (
            len(raw_agenda) > 2000
            or "<" in raw_agenda
            or ">" in raw_agenda
            or sanitize(raw_agenda, max_length=2000) != raw_agenda
        ):
            return _reject([
                "L'ordre du jour minuté contient des chevrons (< ou >) ou dépasse 2 000 caractères."
            ])

        effective_end = (
            data["end_datetime"]
            or (
                data["start_datetime"] + timedelta(hours=1)
                if data.get("start_datetime")
                else None
            )
        )
        val_errors = validate_hearing_data({**data, "end_datetime": effective_end})
        if val_errors:
            return _reject(val_errors)

        try:
            teams_res = graph_teams.creer_reunion_teams(
                sujet=data["title"],
                debut_utc=data["start_datetime"],
                fin_utc=effective_end,
                ordre_du_jour=raw_agenda,
                courriels_invites=tuple(parsed_emails),
                transaction_id=f"pallas-teams-{uuid.uuid4()}",
                lang=teams_lang,
            )
        except (GraphError, GraphNotConfigured):
            log_bookings_event(
                "teams_reunion_erreur_graph", "failure", reason="create_failed"
            )
            return _reject([
                "Impossible de créer la réunion Microsoft Teams auprès de Microsoft Graph "
                "(vérifiez Paramètres → Rendez-vous). Aucun événement n'a été créé."
            ])

        data["end_datetime"] = effective_end
        data["conference_uri"] = teams_res["join_url"]
        data["source"] = "athena_teams"
        data["graph_event_id"] = teams_res["graph_event_id"]
        data["graph_ical_uid"] = teams_res["graph_ical_uid"]
        data["online_meeting_id"] = teams_res["online_meeting_id"]
        data["teams_agenda"] = raw_agenda
        data["attendee_emails"] = parsed_emails
        data["client_language"] = teams_lang
        data["transcript_status"] = (
            "en_attente" if teams_res["online_meeting_id"] else ""
        )

        hearing, errors = create_hearing(data)
        if errors:
            return _reject(errors)

        bump_ctag(collection_for(hearing.get("dossier_id")))
        log_bookings_event(
            "teams_reunion_creee",
            hearing_id=hearing["id"],
            options_appliquees=bool(teams_res["options_appliquees"]),
            invites_count=len(parsed_emails),
        )
        disponibilites.rafraichir_disponibilites_best_effort()
        if not teams_res["options_appliquees"]:
            return redirect_after_post(url_for(
                "hearings.hearing_detail",
                hearing_id=hearing["id"],
                return_to=return_to or None,
                message=(
                    "Réunion Teams créée au calendrier, mais les options de "
                    "transcription et de salle d'attente n'ont pas pu être appliquées "
                    "(vérifiez la politique Teams dans Paramètres → Rendez-vous)."
                ),
            ))
        return redirect_after_post(return_to or url_for("hearings.hearing_list"))

    if frequence:
        occurrences, errors = create_hearing_series(
            data, frequence, count=count, until=until
        )
        if errors:
            return _reject(errors)
        # Le CTag est bumpé DANS le lot (models.hearing.create_hearing_series)
        # — commit puis bump laisserait N audiences vivantes que DavX5 ne
        # resynchroniserait jamais.
        serie_id = occurrences[0]["serie_id"]
        log_hearing_series_event(
            "series_created",
            serie_id,
            occurrences=len(occurrences),
            dossier_id=occurrences[0].get("dossier_id", ""),
            frequence=frequence,
            ctag_bumped=True,
        )
        disponibilites.rafraichir_disponibilites_best_effort()
        # Vers la chaîne elle-même : la seule façon de VOIR ce qui vient
        # d'être créé, et la vérification que le lot a fait ce qu'on a demandé.
        return redirect_after_post(url_for(
            "hearings.hearing_list",
            serie=serie_id,
            message=f"Série créée — {len(occurrences)} occurrences.",
        ))

    hearing, errors = create_hearing(data)

    if errors:
        return _reject(errors)

    bump_ctag(collection_for(hearing.get("dossier_id")))
    disponibilites.rafraichir_disponibilites_best_effort()

    return redirect_after_post(return_to or url_for("hearings.hearing_list"))


# ── Detail ────────────────────────────────────────────────────────────────


@hearings_bp.route("/<hearing_id>")
@login_required
def hearing_detail(hearing_id: str) -> str:
    """Render the hearing detail view.

    ``?erreur=`` / ``?message=`` are the banners of an action sent back
    here — a refused delete or « Détacher », a chain with nothing left to
    delete: free text, sanitized, autoescaped (the calendar list's
    posture). They used to be put in the context and never rendered. A
    hearing this page cannot show — gone, or its read still failing —
    forwards both to the calendar, which prints them: never dropped on the
    way (the document page's rule)."""
    succes = sanitize(request.args.get("succes", ""), max_length=300)
    erreur = sanitize(request.args.get("erreur", ""), max_length=300)
    message = sanitize(request.args.get("message", ""), max_length=300)
    hearing = get_hearing(hearing_id)
    if not hearing:
        return redirect(url_for("hearings.hearing_list",
                                erreur=erreur or None,
                                message=message or None))

    ctx = _template_context()
    ctx["hearing"] = hearing
    ctx["return_to"] = safe_internal_redirect(request.args.get("return_to"), "")
    ctx["serie_label"] = recurrence.describe(hearing.get("serie_rule"))
    ctx["succes"] = succes
    ctx["message"] = message
    ctx["erreur"] = erreur
    ctx["transcript_status_labels"] = TRANSCRIPT_STATUS_LABELS
    ctx["transcription_reunion"] = (
        tr_model.get_transcription(hearing_id)
        if hearing.get("online_meeting_id")
        else None
    )

    dossier_id = hearing.get("dossier_id") or ""
    is_judiciaire = forum_of(hearing.get("hearing_type", "")) == "judiciaire"
    hearing_self_url = url_for("hearings.hearing_detail", hearing_id=hearing_id)

    def _optional_url(endpoint: str, **values) -> str:
        try:
            return url_for(endpoint, **values)
        except BuildError:
            return ""

    # Connected documents (dossier-linked events only)
    linked_docs: list[dict] = []
    docs_unavailable = False
    if dossier_id:
        try:
            linked_docs = [
                d for d in document_model.list_documents_for_hearing_strict(hearing_id)
                if (d.get("dossier_id") or "") == dossier_id
            ]
        except Exception:
            docs_unavailable = True
            linked_docs = []
        for d in linked_docs:
            d["_file_size_fmt"] = document_model.format_file_size(d.get("file_size", 0))
            d["_file_icon"] = document_model.get_file_icon(d.get("file_type", ""))
            d["_detail_url"] = _optional_url(
                "documents.document_detail", document_id=d["id"], return_to=hearing_self_url
            )
            d["_download_url"] = _optional_url(
                "documents.document_download", document_id=d["id"]
            )
        linked_doc_ids = {d["id"] for d in linked_docs}
        all_dossier_docs = document_model.list_documents(dossier_id=dossier_id)
        linkable_docs = [d for d in all_dossier_docs if d["id"] not in linked_doc_ids]
        folder_tree = folder_model.get_folder_tree(dossier_id)
        folder_options, default_upload_folder_id = _hearing_folder_options(
            folder_tree, dossier_id, is_judiciaire=is_judiciaire
        )
    else:
        linkable_docs = []
        folder_options = []
        default_upload_folder_id = ""

    # Connected notes (all events)
    notes_unavailable = False
    try:
        raw_notes = note_model.list_notes_for_hearing_strict(
            hearing_id, include_analyse=False
        )
        linked_notes = (
            [n for n in raw_notes if (n.get("dossier_id") or "") == dossier_id]
            if dossier_id
            else raw_notes
        )
    except Exception:
        notes_unavailable = True
        linked_notes = []
    for n in linked_notes:
        n["_detail_url"] = _optional_url(
            "notes.note_detail", note_id=n["id"], return_to=hearing_self_url
        )
    linked_note_ids = {n["id"] for n in linked_notes}
    candidate_notes = (
        note_model.list_notes(dossier_id=dossier_id, include_analyse=False)
        if dossier_id
        else note_model.list_notes_recent(dossier_id=None, include_analyse=False)
    )
    linkable_notes = [n for n in candidate_notes if n["id"] not in linked_note_ids]

    # Connected tasks (all events)
    tasks_unavailable = False
    try:
        raw_tasks = task_model.list_tasks_for_hearing_strict(hearing_id)
        linked_tasks = (
            [t for t in raw_tasks if (t.get("dossier_id") or "") == dossier_id]
            if dossier_id
            else raw_tasks
        )
    except Exception:
        tasks_unavailable = True
        linked_tasks = []
    today = deadlines_util.today_mtl()
    for t in linked_tasks:
        t["_overdue"] = t.get("status") not in (
            "terminée", "annulée"
        ) and deadlines_util.is_past_due(t.get("due_date"), today=today)
        t["_detail_url"] = _optional_url(
            "tasks.task_detail", task_id=t["id"], return_to=hearing_self_url
        )
    linked_task_ids = {t["id"] for t in linked_tasks}
    candidate_tasks = (
        task_model.list_tasks(dossier_id=dossier_id)
        if dossier_id
        else task_model.sort_tasks_for_display(
            task_model.list_tasks_by_status("à_faire")
            + task_model.list_tasks_by_status("en_cours")
        )
    )
    linkable_tasks = [t for t in candidate_tasks if t["id"] not in linked_task_ids]

    from routes.documents import UPLOAD_UNCERTAIN

    ctx.update(
        is_judiciaire=is_judiciaire,
        hearing_self_url=hearing_self_url,
        linked_docs=linked_docs,
        docs_unavailable=docs_unavailable,
        linkable_docs=linkable_docs,
        folder_options=folder_options,
        default_upload_folder_id=default_upload_folder_id,
        default_upload_category=(
            "procès_verbal_audience"
            if is_judiciaire
            else document_model.UPLOAD_DEFAULT_CATEGORY
        ),
        doc_category_choices=document_model.CATEGORY_CHOICES,
        doc_category_labels=document_model.CATEGORY_LABELS,
        televersement_config={"incertain": UPLOAD_UNCERTAIN},
        upload_open_url=_optional_url("documents.api_televersement"),
        upload_finalize_url=_optional_url("documents.api_finaliser"),
        new_note_url=_optional_url(
            "notes.note_new", hearing_id=hearing_id, return_to=hearing_self_url
        ),
        new_task_url=_optional_url(
            "tasks.task_new", hearing_id=hearing_id, return_to=hearing_self_url
        ),
        linked_notes=linked_notes,
        notes_unavailable=notes_unavailable,
        linkable_notes=linkable_notes,
        note_category_labels=note_model.CATEGORY_LABELS,
        linked_tasks=linked_tasks,
        tasks_unavailable=tasks_unavailable,
        linkable_tasks=linkable_tasks,
        task_status_labels=task_model.STATUS_LABELS,
        task_priority_colors=task_model.PRIORITY_COLORS,
    )
    return render_template("hearings/detail.html", **ctx)


def _hearing_folder_options(
    tree: list[dict], dossier_id: str, *, is_judiciaire: bool
) -> tuple[list[tuple[str, str]], str]:
    """Flatten *tree* into ``(id, indented_label)`` choices and locate Procès-verbaux."""
    options: list[tuple[str, str]] = []
    target_id = folder_model.node_folder_id(dossier_id, "proces_verbaux")
    pv_folder_id = ""
    fallback_pv_id = ""

    def _walk(nodes: list[dict], depth: int) -> None:
        nonlocal pv_folder_id, fallback_pv_id
        prefix = "— " * depth
        for node in nodes:
            fid = node.get("id", "")
            name = node.get("name", "")
            if fid:
                options.append((fid, f"{prefix}{name}"))
                if fid == target_id:
                    pv_folder_id = fid
                elif (
                    not fallback_pv_id
                    and unicodedata.normalize("NFC", name).strip().casefold()
                    == "procès-verbaux"
                ):
                    fallback_pv_id = fid
            _walk(node.get("children") or [], depth + 1)

    _walk(tree, 0)
    default_id = (pv_folder_id or fallback_pv_id) if is_judiciaire else ""
    return options, default_id


def _detach_cross_dossier_links_best_effort(
    hearing_id: str, new_dossier_id: str
) -> None:
    """Post-commit cleanup when a hearing moves dossiers: detach now-mismatched links."""
    try:
        for doc in document_model.list_documents_for_hearing_strict(hearing_id):
            if not new_dossier_id or (doc.get("dossier_id") or "") != new_dossier_id:
                document_model.set_document_hearing(doc["id"], None)
    except Exception:
        log_unexpected("hearing move: document unlink failed", hearing_id=hearing_id)
    if new_dossier_id:
        bumped: set[str] = set()
        try:
            for n in note_model.list_notes_for_hearing_strict(
                hearing_id, include_analyse=False
            ):
                if (n.get("dossier_id") or "") != new_dossier_id:
                    updated_n, _errs, changed = note_model.set_note_hearing(n["id"], None)
                    if changed and updated_n is not None:
                        col = collection_for(updated_n.get("dossier_id"))
                        if col not in bumped:
                            bump_ctag(col)
                            bumped.add(col)
        except Exception:
            log_unexpected("hearing move: note unlink failed", hearing_id=hearing_id)
        try:
            for t in task_model.list_tasks_for_hearing_strict(hearing_id):
                if (t.get("dossier_id") or "") != new_dossier_id:
                    updated_t, _errs, changed = task_model.set_task_hearing(t["id"], None)
                    if changed and updated_t is not None:
                        col = collection_for(updated_t.get("dossier_id"))
                        if col not in bumped:
                            bump_ctag(col)
                            bumped.add(col)
        except Exception:
            log_unexpected("hearing move: task unlink failed", hearing_id=hearing_id)


@hearings_bp.route("/<hearing_id>/documents/lier", methods=["POST"])
@login_required
def hearing_link_document(hearing_id: str):
    """Link an existing dossier document to this hearing."""
    return_to = safe_internal_redirect(request.form.get("return_to"), "")
    document_id = request.form.get("document_id", "").strip()
    if not document_id:
        return _back_to_hearing(
            hearing_id, return_to, erreur="Veuillez sélectionner un document."
        )
    try:
        hearing = get_hearing_strict(hearing_id)
    except Exception:
        return _back_to_hearing(hearing_id, return_to, erreur=READ_UNAVAILABLE_ERROR)
    if not hearing:
        return redirect_after_post(
            url_for("hearings.hearing_list", erreur=HEARING_NOT_FOUND)
        )
    _doc, errors, _changed = document_model.set_document_hearing(
        document_id, hearing_id
    )
    if errors:
        return _back_to_hearing(hearing_id, return_to, erreur=errors[0])
    return _back_to_hearing(
        hearing_id, return_to, succes="Document lié à l'événement."
    )


@hearings_bp.route("/<hearing_id>/documents/<document_id>/delier", methods=["POST"])
@login_required
def hearing_unlink_document(hearing_id: str, document_id: str):
    """Unlink a document from this hearing without deleting it."""
    return_to = safe_internal_redirect(request.form.get("return_to"), "")
    try:
        existing = document_model.get_document_strict(document_id)
    except Exception:
        return _back_to_hearing(hearing_id, return_to, erreur=READ_UNAVAILABLE_ERROR)
    if existing and (existing.get("hearing_id") or "") != hearing_id:
        return _back_to_hearing(
            hearing_id, return_to, erreur="Ce document n'est pas lié à cet événement."
        )
    _doc, errors, _changed = document_model.set_document_hearing(
        document_id, None, expected_etag=edit_conflict.submitted_etag()
    )
    if errors:
        return _back_to_hearing(hearing_id, return_to, erreur=errors[0])
    return _back_to_hearing(
        hearing_id, return_to, succes="Document dissocié de l'événement."
    )


@hearings_bp.route("/<hearing_id>/notes/lier", methods=["POST"])
@login_required
def hearing_link_note(hearing_id: str):
    """Link an existing note to this hearing."""
    return_to = safe_internal_redirect(request.form.get("return_to"), "")
    note_id = request.form.get("note_id", "").strip()
    if not note_id:
        return _back_to_hearing(
            hearing_id, return_to, erreur="Veuillez sélectionner une note."
        )
    try:
        hearing = get_hearing_strict(hearing_id)
    except Exception:
        return _back_to_hearing(hearing_id, return_to, erreur=READ_UNAVAILABLE_ERROR)
    if not hearing:
        return redirect_after_post(
            url_for("hearings.hearing_list", erreur=HEARING_NOT_FOUND)
        )
    note, errors, changed = note_model.set_note_hearing(note_id, hearing_id)
    if errors:
        return _back_to_hearing(hearing_id, return_to, erreur=errors[0])
    if changed and note is not None:
        bump_ctag(collection_for(note.get("dossier_id")))
    return _back_to_hearing(
        hearing_id, return_to, succes="Note liée à l'événement."
    )


@hearings_bp.route("/<hearing_id>/notes/<note_id>/delier", methods=["POST"])
@login_required
def hearing_unlink_note(hearing_id: str, note_id: str):
    """Unlink a note from this hearing without deleting it."""
    return_to = safe_internal_redirect(request.form.get("return_to"), "")
    try:
        existing = note_model.get_note_strict(note_id)
    except Exception:
        return _back_to_hearing(hearing_id, return_to, erreur=READ_UNAVAILABLE_ERROR)
    if existing and (existing.get("hearing_id") or "") != hearing_id:
        return _back_to_hearing(
            hearing_id, return_to, erreur="Cette note n'est pas liée à cet événement."
        )
    note, errors, changed = note_model.set_note_hearing(
        note_id, None, expected_etag=edit_conflict.submitted_etag()
    )
    if errors:
        return _back_to_hearing(hearing_id, return_to, erreur=errors[0])
    if changed and note is not None:
        bump_ctag(collection_for(note.get("dossier_id")))
    return _back_to_hearing(
        hearing_id, return_to, succes="Note dissociée de l'événement."
    )


@hearings_bp.route("/<hearing_id>/taches/lier", methods=["POST"])
@login_required
def hearing_link_task(hearing_id: str):
    """Link an existing task to this hearing."""
    return_to = safe_internal_redirect(request.form.get("return_to"), "")
    task_id = request.form.get("task_id", "").strip()
    if not task_id:
        return _back_to_hearing(
            hearing_id, return_to, erreur="Veuillez sélectionner une tâche."
        )
    try:
        hearing = get_hearing_strict(hearing_id)
    except Exception:
        return _back_to_hearing(hearing_id, return_to, erreur=READ_UNAVAILABLE_ERROR)
    if not hearing:
        return redirect_after_post(
            url_for("hearings.hearing_list", erreur=HEARING_NOT_FOUND)
        )
    task, errors, changed = task_model.set_task_hearing(task_id, hearing_id)
    if errors:
        return _back_to_hearing(hearing_id, return_to, erreur=errors[0])
    if changed and task is not None:
        bump_ctag(collection_for(task.get("dossier_id")))
    return _back_to_hearing(
        hearing_id, return_to, succes="Tâche liée à l'événement."
    )


@hearings_bp.route("/<hearing_id>/taches/<task_id>/delier", methods=["POST"])
@login_required
def hearing_unlink_task(hearing_id: str, task_id: str):
    """Unlink a task from this hearing without deleting it."""
    return_to = safe_internal_redirect(request.form.get("return_to"), "")
    try:
        existing = task_model.get_task_strict(task_id)
    except Exception:
        return _back_to_hearing(hearing_id, return_to, erreur=READ_UNAVAILABLE_ERROR)
    if existing and (existing.get("hearing_id") or "") != hearing_id:
        return _back_to_hearing(
            hearing_id, return_to, erreur="Cette tâche n'est pas liée à cet événement."
        )
    task, errors, changed = task_model.set_task_hearing(
        task_id, None, expected_etag=edit_conflict.submitted_etag()
    )
    if errors:
        return _back_to_hearing(hearing_id, return_to, erreur=errors[0])
    if changed and task is not None:
        bump_ctag(collection_for(task.get("dossier_id")))
    return _back_to_hearing(
        hearing_id, return_to, succes="Tâche dissociée de l'événement."
    )


@hearings_bp.route("/<hearing_id>/verifier-transcription", methods=["POST"])
@login_required
def hearing_verify_transcript(hearing_id: str):
    """Vérifie manuellement si une transcription/résumé Copilot Teams est disponible."""
    return_to = safe_internal_redirect(request.form.get("return_to"), "")
    operator_email = str(session.get("email") or Config.AUTHORIZED_USER_EMAIL or "")
    outcome, errors, _doc = transcription_reunion.verifier_une_reunion(
        hearing_id,
        user_id=operator_email,
        forcer_sans_attente=True,
    )
    if errors:
        return _back_to_hearing(hearing_id, return_to, erreur=" ".join(errors))
    if outcome == "a_revoir":
        return _back_to_hearing(
            hearing_id,
            return_to,
            succes="Notes et/ou transcription préparées dans la Réception (onglet Rendez-vous).",
        )
    if outcome == "aucune":
        return _back_to_hearing(
            hearing_id,
            return_to,
            message="Délai de 24 h dépassé sans transcription ni résumé Copilot disponible.",
        )
    if outcome in (tr_model.STATUS_VERSEE, tr_model.STATUS_ECARTEE):
        return _back_to_hearing(
            hearing_id,
            return_to,
            message="La transcription de cette réunion a déjà été traitée.",
        )
    return _back_to_hearing(
        hearing_id,
        return_to,
        message="Aucune transcription ni résumé Copilot n'est encore disponible sur Microsoft Teams.",
    )


# ── Edit ──────────────────────────────────────────────────────────────────


@hearings_bp.route("/<hearing_id>/edit")
@login_required
def hearing_edit(hearing_id: str) -> str:
    """Render the edit form pre-filled with hearing data."""
    hearing = get_hearing(hearing_id)
    if not hearing:
        return redirect(url_for("hearings.hearing_list"))

    ctx = _template_context()
    ctx.update(
        hearing=hearing, errors=[],
        return_to=safe_internal_redirect(request.args.get("return_to"), ""),
    )
    return render_template("hearings/form.html", **ctx)


@hearings_bp.route("/<hearing_id>", methods=["POST"])
@login_required
def hearing_update(hearing_id: str) -> str:
    """Handle edit form submission."""
    # Capture the old dossier BEFORE the write: reassigning a hearing moves it
    # between DAV collections, and the old one needs a tombstone or DavX5
    # keeps a duplicate copy of the court date forever. STRICTLY (finitions,
    # sync-4): the fail-open read answered a blip with « no dossier », and a
    # real dossier-to-dossier move then never tombstoned the old one. A read
    # that failed refuses the save.
    try:
        existing_hearing = get_hearing_strict(hearing_id)
        read_errors: list[str] = []
    except Exception:
        existing_hearing, read_errors = None, [READ_UNAVAILABLE_ERROR]
    old_dossier_id = existing_hearing.get("dossier_id") if existing_hearing else None

    # The version the form was rendered from (routes/edit_conflict.py):
    # None for a page opened before the field existed — the legacy,
    # unchecked save. A stale one is refused by the model, nothing written.
    expected = edit_conflict.submitted_etag()
    data = _form_data()
    data, link_errors = _enrich_dossier_info(data)
    link_errors = read_errors + link_errors
    return_to = safe_internal_redirect(request.form.get("return_to"), "")

    hearing, errors = (
        (None, link_errors) if link_errors
        else update_hearing(hearing_id, data, expected_etag=expected)
    )

    if errors:
        errors, conflict, data["etag"] = edit_conflict.resolve_refusal(
            errors,
            submitted=expected,
            reread=lambda: get_hearing(hearing_id),
            compare_url=url_for("hearings.hearing_detail", hearing_id=hearing_id),
        )
        data["id"] = hearing_id
        data["dossier_file_number"] = data.get("dossier_file_number", request.form.get("dossier_display", ""))
        data["dossier_title"] = data.get("dossier_title", "")
        ctx = _template_context()
        ctx.update(
            hearing=data, errors=errors, conflict=conflict, return_to=return_to
        )
        return render_template("hearings/form.html", **ctx)

    # A hearing moved between collections (dossier <-> dossier, or to/from
    # « Général ») tombstones + bumps the OLD one and un-tombstones + bumps
    # the new; otherwise one bump. The order lives in dav.sync
    # (relocation_plan). This route used to compare the RAW ids, so None
    # and "" — both « Général » — read as a move: a tombstone recorded
    # then removed in the same collection, and two bumps.
    new_dossier_id = hearing.get("dossier_id") or ""
    relocate_resource(
        hearing_id,
        old_dossier_id=old_dossier_id,
        new_dossier_id=new_dossier_id,
    )
    if (old_dossier_id or "") != new_dossier_id:
        _detach_cross_dossier_links_best_effort(hearing_id, new_dossier_id)
    disponibilites.rafraichir_disponibilites_best_effort()

    if (
        existing_hearing
        and existing_hearing.get("source") == "portail"
        and existing_hearing.get("portail_invitation_id")
    ):
        from models import portail_invitation

        inv_id = existing_hearing["portail_invitation_id"]
        if hearing.get("status") == "annulée":
            portail_invitation.mettre_a_jour_rdv(
                inv_id, etat_rdv="annule", statut="révoquée"
            )
        elif (
            hearing.get("start_datetime") != existing_hearing.get("start_datetime")
            or hearing.get("end_datetime") != existing_hearing.get("end_datetime")
        ):
            portail_invitation.mettre_a_jour_rdv(
                inv_id,
                slot_debut_utc=hearing.get("start_datetime"),
                slot_fin_utc=hearing.get("end_datetime"),
            )

    if (
        existing_hearing
        and existing_hearing.get("source") in ("athena_teams", "portail")
        and existing_hearing.get("graph_event_id")
        and Config.TEAMS_REUNIONS_ACTIF
        and Config.teams_configured()
    ):
        graph_event_id = existing_hearing["graph_event_id"]
        old_status = existing_hearing.get("status")
        new_status = hearing.get("status")
        if new_status == "annulée" and old_status != "annulée":
            try:
                graph_teams.annuler_reunion_teams(
                    graph_event_id,
                    lang=existing_hearing.get("client_language") or "fr",
                )
                log_bookings_event(
                    "teams_reunion_annulee", hearing_id=hearing_id
                )
            except (GraphError, GraphNotConfigured):
                log_bookings_event(
                    "teams_reunion_erreur_graph",
                    "failure",
                    hearing_id=hearing_id,
                    reason="cancel_failed",
                )
                return redirect_after_post(url_for(
                    "hearings.hearing_detail",
                    hearing_id=hearing_id,
                    return_to=return_to or None,
                    erreur=(
                        "Statut enregistré dans Athéna, mais la réunion Outlook "
                        "n'a pas pu être annulée — annulez-la manuellement."
                    ),
                ))
        elif (
            new_status != "annulée"
            and not hearing.get("all_day")
            and (
                hearing.get("title") != existing_hearing.get("title")
                or hearing.get("start_datetime") != existing_hearing.get("start_datetime")
                or hearing.get("end_datetime") != existing_hearing.get("end_datetime")
            )
        ):
            try:
                graph_teams.modifier_reunion_teams(
                    graph_event_id,
                    sujet=hearing["title"],
                    debut_utc=hearing["start_datetime"],
                    fin_utc=hearing["end_datetime"],
                )
                log_bookings_event(
                    "teams_reunion_modifiee", hearing_id=hearing_id
                )
            except (GraphError, GraphNotConfigured):
                log_bookings_event(
                    "teams_reunion_erreur_graph",
                    "failure",
                    hearing_id=hearing_id,
                    reason="update_failed",
                )
                return redirect_after_post(url_for(
                    "hearings.hearing_detail",
                    hearing_id=hearing_id,
                    return_to=return_to or None,
                    erreur=(
                        "Modifications enregistrées dans Athéna, mais la réunion "
                        "Outlook n'a pas pu être mise à jour — vérifiez-la dans Outlook."
                    ),
                ))

    return redirect_after_post(
        return_to or url_for("hearings.hearing_detail", hearing_id=hearing_id))


# ── Delete ────────────────────────────────────────────────────────────────

# « Cette occurrence et les suivantes » qui ne trouve rien à supprimer : rien
# n'a été détruit — dit sur la page de l'audience, jamais sur un onglet de
# dossier, dont les bandeaux ne sont que des codes fermés (il s'y perdait).
_NOTHING_TO_DELETE = "Aucune occurrence à venir à supprimer."


def _back_to_hearing(hearing_id: str, return_to: str, **banner: str):
    """The hearing's own page, its banner in the query string — where every
    refusal of a delete or a « Détacher » lands (the refusals lot,
    2026-11-06), its « Retour » kept. They used to land where a success
    lands — a dossier tab, whose banners are closed codes only, or the
    calendar —, the banner built with ``markupsafe.escape``, which is no
    URL encoding: « n'a » became « n&#39;a », whose ``&`` ended the
    parameter (« Cet élément n »). ``return_to`` has passed
    ``safe_internal_redirect`` where it was read: "" or an internal path."""
    return redirect_after_post(url_for(
        "hearings.hearing_detail", hearing_id=hearing_id,
        return_to=return_to or None, **banner,
    ))


def _delete_chain_from(hearing_id: str, hearing: dict, return_to: str) -> str:
    """« Cette occurrence et les suivantes » — jamais une occurrence passée.

    Une occurrence déjà tenue est le constat de ce qui a eu lieu ; le pivot
    est donc le plus TARDIF entre le jour de cette occurrence et aujourd'hui.
    ``return_to`` a passé ``safe_internal_redirect`` là où il a été lu
    (``hearing_delete``) : "" ou un chemin interne.

    Un refus, ou rien à supprimer, revient sur l'audience : le lot est
    atomique, elle est donc toujours là, et sa page le dit. Seule une
    suppression faite va où va un succès, « Série supprimée — N
    occurrences. » en bandeau.
    """
    serie_id = hearing["serie_id"]
    pivot = max(occurrence_day(hearing) or today_mtl(), today_mtl())

    rows, errors = delete_series(serie_id, from_date=pivot)
    if errors:
        # 2xx obligatoire : htmx n'échange que les 2xx, un fragment 4xx ne
        # paraîtrait jamais et le bouton semblerait mort.
        return _back_to_hearing(hearing_id, return_to, erreur=errors[0])
    if not rows:
        return _back_to_hearing(hearing_id, return_to,
                                message=_NOTHING_TO_DELETE)

    # UNE ligne au journal, jamais N : list_recent lit une fenêtre dure de
    # 200 filtrée en Python, donc N lignes évinceraient tout l'historique
    # de suppression du cabinet. Légitime parce que le lot est atomique.
    record_deletion(
        "hearing_series", serie_id,
        dossier_id=rows[0].get("dossier_id", "") or "",
        title=f"{len(rows)} occurrences",
        status=rows[0].get("status", ""),
    )
    log_hearing_series_event(
        "series_deleted",
        serie_id,
        occurrences=len(rows),
        dossier_id=rows[0].get("dossier_id", ""),
        ctag_bumped=True,
    )
    disponibilites.rafraichir_disponibilites_best_effort()

    return redirect_after_post(with_query(
        return_to or url_for("hearings.hearing_list"),
        message=f"Série supprimée — {len(rows)} occurrences.",
    ))


@hearings_bp.route("/<hearing_id>/detacher", methods=["POST"])
@login_required
def hearing_unlink(hearing_id: str) -> str:
    """Détacher une occurrence de sa série — elle devient autonome.

    Un refus revient sur l'audience, sa phrase entière en bandeau (elle
    était coupée à la première apostrophe, puis jamais affichée).
    L'audience est lue STRICTEMENT d'abord : une lecture ratée refuse, rien
    n'est tenté — la lecture « fail-open » du modèle l'aurait dite
    « Audience introuvable. », au-dessus de l'audience elle-même. La
    lecture ratée est journalisée, les identifiants seuls (la lecture
    « fail-open » l'était, elle aussi)."""
    return_to = safe_internal_redirect(request.form.get("return_to"), "")
    try:
        existing = get_hearing_strict(hearing_id)
    except Exception as exc:
        log_unexpected("hearing unlink: read failed", exc_info=False,
                       hearing_id=sanitize_log_value(hearing_id),
                       error_type=type(exc).__name__)
        return _back_to_hearing(hearing_id, return_to,
                                erreur=READ_UNAVAILABLE_ERROR)
    serie_id = (existing or {}).get("serie_id", "")

    updated, errors = unlink_hearing(hearing_id)
    if errors:
        return _back_to_hearing(hearing_id, return_to, erreur=errors[0])

    # L'appartenance a changé : la charge DAV n'émet pas serie_id, mais la
    # collection doit repasser au téléphone pour que l'etag suive.
    bump_ctag(collection_for(updated.get("dossier_id")))
    log_hearing_series_event(
        "series_unlinked",
        serie_id,
        hearing_id=hearing_id,
        dossier_id=updated.get("dossier_id", ""),
        ctag_bumped=True,
    )
    return redirect_after_post(
        return_to or url_for("hearings.hearing_detail", hearing_id=hearing_id))


@hearings_bp.route("/<hearing_id>/delete", methods=["POST"])
@login_required
def hearing_delete(hearing_id: str) -> str:
    """Delete a hearing, or a whole chain from this occurrence onward.

    ``scope`` is ``occurrence`` (default) or ``suivantes``. The serie_id is
    re-read from the STORED hearing, never taken from the form: "" is a
    stored value, so a stale page whose occurrence has since been detached
    would otherwise ask to delete the chain "" — every standalone hearing in
    the practice.

    A deletion, or a hearing already gone (``HEARING_NOT_FOUND`` — the
    phone or another tab deleted it: the intent is fulfilled), lands where
    the page came from, quietly. Any other refusal lands back on the
    HEARING, its French reason in the banner (the refusals lot,
    2026-11-06): it used to redirect exactly like a deletion — the court
    date and its copy on the phone still there — and to answer htmx a 422
    fragment htmx never swaps.
    """
    return_to = safe_internal_redirect(request.form.get("return_to"), "")
    if request.form.get("scope") == "suivantes":
        # The chain is named by the STORED hearing — read strictly: an
        # unreadable one refuses (a 2xx redirect carrying the banner), never
        # quietly falls back to deleting this ONE occurrence.
        try:
            stored = get_hearing_strict(hearing_id)
        except Exception:
            return _back_to_hearing(hearing_id, return_to,
                                    erreur=READ_UNAVAILABLE_ERROR)
        if stored and stored.get("serie_id"):
            return _delete_chain_from(hearing_id, stored, return_to)

    # The collection to tombstone comes from the document the MODEL read and
    # deleted (finitions, sync-4) — never from a separate fail-open
    # pre-read, whose blip tombstoned « Général » and left the court date
    # on the phone for good.
    existing_hearing: dict = {}
    success, error = delete_hearing(hearing_id, deleted_out=existing_hearing)
    dossier_id = existing_hearing.get("dossier_id")

    if success:
        record_tombstone(collection_for(dossier_id), hearing_id)
        bump_ctag(collection_for(dossier_id))
        # Append-only deletion trail (PA-G06).
        record_deletion(
            "hearing", hearing_id,
            dossier_id=dossier_id or "",
            title=(existing_hearing or {}).get("title", ""),
            status=(existing_hearing or {}).get("status", ""),
        )
        disponibilites.rafraichir_disponibilites_best_effort()
        if (
            existing_hearing.get("source") == "portail"
            and existing_hearing.get("portail_invitation_id")
        ):
            from models import portail_invitation

            portail_invitation.mettre_a_jour_rdv(
                existing_hearing["portail_invitation_id"],
                etat_rdv="annule",
                statut="révoquée",
            )
        if (
            existing_hearing.get("source") in ("athena_teams", "portail")
            and existing_hearing.get("graph_event_id")
            and existing_hearing.get("status") != "annulée"
            and Config.TEAMS_REUNIONS_ACTIF
            and Config.teams_configured()
        ):
            try:
                if existing_hearing.get("source") == "portail":
                    graph_teams.annuler_reunion_teams(
                        existing_hearing["graph_event_id"],
                        lang=existing_hearing.get("client_language") or "fr",
                    )
                else:
                    graph_teams.supprimer_reunion_teams(
                        existing_hearing["graph_event_id"]
                    )
                log_bookings_event(
                    "teams_reunion_annulee", hearing_id=hearing_id
                )
            except (GraphError, GraphNotConfigured):
                log_bookings_event(
                    "teams_reunion_erreur_graph",
                    "failure",
                    hearing_id=hearing_id,
                    reason="delete_failed",
                )

    if not success and error != HEARING_NOT_FOUND:
        return _back_to_hearing(hearing_id, return_to, erreur=error)
    return redirect_after_post(return_to or url_for("hearings.hearing_list"))


# ── Export ───────────────────────────────────────────────────────────────


_EXPORT_COLUMNS_CSV = [
    ("start_datetime", "Date"),
    ("title", "Titre"),
    ("dossier_file_number", "Dossier"),
    ("hearing_type", "Type"),
    ("location", "Lieu"),
    ("status", "Statut"),
]

_EXPORT_COLUMNS_PDF = [
    ("start_datetime", "Date", 1.0),
    ("title", "Titre", 2.0),
    ("dossier_file_number", "Dossier", 1.0),
    ("hearing_type", "Type", 1.0),
    ("location", "Lieu", 1.5),
    ("status", "Statut", 0.8),
]


def _get_export_hearings() -> list[dict]:
    """Fetch and pre-process hearings for export, respecting current filters."""
    from utils.export_csv import prepare_export_rows

    hearing_type_filter = request.args.get("type", "").strip()
    status_filter = request.args.get("status", "").strip()

    hearings = list_hearings(
        hearing_type_filter=hearing_type_filter or None,
        status_filter=status_filter or None,
    )
    return prepare_export_rows(
        hearings,
        label_maps={
            "hearing_type": HEARING_TYPE_LABELS,
            "status": STATUS_LABELS,
        },
    )


@hearings_bp.route("/export/csv")
@login_required
def export_csv_route() -> Response:
    """Export hearings as CSV."""
    from utils.export_csv import export_csv

    rows = _get_export_hearings()
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return export_csv(
        rows=rows,
        columns=_EXPORT_COLUMNS_CSV,
        filename=f"audiences_{date_str}.csv",
    )


@hearings_bp.route("/export/pdf")
@login_required
def export_pdf_route() -> Response:
    """Export hearings as PDF report."""
    from utils.export_pdf import export_pdf

    rows = _get_export_hearings()
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return export_pdf(
        rows=rows,
        columns=_EXPORT_COLUMNS_PDF,
        title="Audiences",
        filename=f"audiences_{date_str}.pdf",
    )
