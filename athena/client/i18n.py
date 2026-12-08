"""Bilingual (FR / EN) string catalog and helpers for the client portal.

Pure stdlib module — zero imports from ``models``, ``config``, or ``security``
so the portal service-isolation boundary remains intact.
"""

from __future__ import annotations

COOKIE_NAME = "pa_portail_lang"
VALID_LANGS = ("fr", "en")


def normalize_lang(raw: object) -> str:
    """Return ``'fr'`` or ``'en'`` when *raw* identifies one; otherwise ``''``."""
    if not isinstance(raw, str):
        return ""
    low = raw.strip().lower()
    if low == "fr" or low.startswith("fr-") or low.startswith("fr_"):
        return "fr"
    if low == "en" or low.startswith("en-") or low.startswith("en_"):
        return "en"
    return ""


STRINGS: dict[str, dict[str, str]] = {
    "fr": {
        # Shell & footer
        "portal_title": "Portail sécurisé",
        "nav_lang_label": "Choix de langue",
        "footer_encrypted": "Transmission chiffrée — ce portail est réservé aux personnes invitées.",
        "footer_help_phone": "Une difficulté ? Joignez-nous au {phone}.",

        # Error handlers & error page
        "err_not_found": "Page introuvable.",
        "err_too_large": "Requête trop volumineuse.",
        "err_csrf": "Session invalide. Rechargez la page.",
        "err_invalid_or_expired": "Invitation invalide ou expirée.",
        "err_too_many": "Trop de demandes. Réessayez dans un moment.",
        "err_unavailable": "Service momentanément indisponible. Réessayez dans un instant.",
        "err_server": "Une erreur est survenue. Réessayez.",
        "err_page_title": "Erreur",
        "err_page_heading": "Une erreur est survenue",
        "err_page_fallback": "Réessayez plus tard.",
        "err_back_home": "Retour à l'entrée",

        # Entrée / sign-in / resend
        "entree_page_title": "Entrée",
        "entree_verify_heading": "Confirmez votre adresse",
        "entree_verify_intro": (
            "Pour confirmer votre identité, saisissez l'adresse courriel à laquelle "
            "l'invitation vous a été transmise."
        ),
        "entree_email_label": "Adresse courriel",
        "entree_continue": "Continuer",
        "entree_resume_heading": "Reprendre",
        "entree_resume_intro_prefix": "Ce navigateur est déjà identifié comme",
        "entree_not_me": "Ce n'est pas moi",
        "entree_link_broken": "Le lien ne fonctionne pas ? Demander un nouveau lien",
        "entree_resend_heading": "Nouveau lien",
        "entree_resend_intro": (
            "Les liens de connexion sont à usage unique et de courte durée. Saisissez "
            "l'adresse exacte à laquelle l'invitation vous a été transmise : un "
            "nouveau lien vous sera envoyé immédiatement."
        ),
        "entree_resend_email_label": "Adresse courriel de l'invitation",
        "entree_resend_btn": "Demander un nouveau lien",
        "entree_book_rdv_link": "Prendre rendez-vous en ligne",
        "renvoi_constant_reply": (
            "Si l'invitation est valide, un nouveau lien vient d'être transmis. "
            "Si vous ne recevez rien, joignez-nous au (514) 737-2525."
        ),

        # Documents upload page & APIs
        "docs_page_title": "Transmission de documents",
        "docs_heading": "Transmission de documents",
        "docs_formats_notice": (
            "Formats admis : PDF, images (JPEG, PNG, HEIC/HEIF, TIFF, WEBP, GIF, BMP), "
            "documents Office/OpenDocument/RTF, texte/CSV/MD, courriels (EML, MSG), "
            "archives (ZIP, 7Z, RAR), audio et vidéo. Taille maximale : {max_mb} Mo par fichier."
        ),
        "docs_remaining": "Il vous reste {count} fichier(s) pour cette transmission.",
        "docs_personal_warning": "Ce lien est strictement personnel et ne doit pas être transféré.",
        "docs_drop_prompt": "Glissez-déposez vos fichiers ici",
        "docs_or": "ou",
        "docs_choose_files": "choisissez des fichiers",
        "docs_submit": "Soumettre la transmission",
        "upload_bad_ext": (
            "Type de fichier non admis. Formats acceptés : PDF, images "
            "(JPEG, PNG, HEIC/HEIF, TIFF, WEBP, GIF, BMP), documents "
            "Office/OpenDocument/RTF, texte/CSV/MD, courriels (EML, MSG), "
            "archives (ZIP, 7Z, RAR), audio et vidéo."
        ),
        "upload_bad_size": "Chaque fichier doit faire entre 1 octet et {max_mb} Mo.",
        "upload_quota_files": "Nombre maximal de fichiers atteint pour cette transmission.",
        "upload_quota_volume": "Volume maximal de la transmission atteint.",
        "upload_open_error": "Erreur lors de l'ouverture du téléversement. Réessayez.",
        "final_no_batch": "Aucune transmission en cours.",
        "final_no_files": "Aucun fichier reçu.",
        "final_invalid_req": "Requête invalide.",
        "final_submit_error": "Erreur lors de la soumission. Réessayez.",

        # Confirmation page
        "conf_intake_title": "Formulaire transmis",
        "conf_docs_title": "Transmission reçue",
        "conf_intake_body": (
            "Votre formulaire a été transmis. Nous vous confirmerons la suite par courriel."
        ),
        "conf_edit_answers": "Corriger mes réponses",
        "conf_docs_body": (
            "Votre transmission a été reçue. Un accusé de réception vous sera transmis par courriel."
        ),
        "conf_close_page": "Vous pouvez fermer cette page.",

        # Intake / opening form & APIs
        "intake_page_title": "Ouverture de votre dossier",
        "intake_intro": (
            "Ces renseignements nous servent à ouvrir votre dossier. Comptez environ cinq minutes."
        ),
        "intake_already_submitted": (
            "Vous avez déjà transmis ce formulaire. Vous pouvez le corriger et le "
            "transmettre de nouveau : c'est la dernière version qui sera examinée."
        ),
        "intake_draft_found": "Des réponses commencées sur cet appareil ont été retrouvées.",
        "intake_draft_resume": "Les reprendre",
        "intake_draft_restart": "Recommencer",
        "intake_step_1": "1. Identité",
        "intake_step_2": "2. Coordonnées",
        "intake_step_3": "3. Parties adverses",
        "intake_step_4": "4. Révision",
        "intake_type_individual": "Personne physique",
        "intake_type_org": "Entreprise / organisme",
        "intake_first_name": "Prénom",
        "intake_last_name": "Nom",
        "intake_optional": "(facultatif)",
        "intake_dob": "Date de naissance",
        "intake_dob_hint": "Nous aide à vous distinguer d'un homonyme.",
        "intake_occupation": "Occupation",
        "intake_choose": "Choisissez",
        "intake_occupation_hint": "Les règles de la profession demandent à votre avocat de la consigner.",
        "intake_job_title": "Poste ou profession",
        "intake_org_name": "Dénomination sociale",
        "intake_neq": "NEQ",
        "intake_language": "Langue de communication",
        "intake_lang_fr": "Français",
        "intake_lang_en": "Anglais",
        "intake_email": "Courriel",
        "intake_email_hint": "C'est l'adresse à laquelle votre invitation a été transmise.",
        "intake_phone": "Téléphone",
        "intake_phone2": "Autre téléphone",
        "intake_address": "Adresse",
        "intake_address_placeholder": "Numéro et rue",
        "intake_unit": "Appartement",
        "intake_city": "Ville",
        "intake_province": "Province",
        "intake_postal": "Code postal",
        "intake_country": "Pays",
        "intake_adverse_warning_1": "Indiquez uniquement les ",
        "intake_adverse_warning_bold1": "noms",
        "intake_adverse_warning_mid": ". ",
        "intake_adverse_warning_bold2": "N'exposez pas votre situation",
        "intake_adverse_warning_2": (
            " ni les faits de l'affaire dans ce formulaire ; ils seront abordés avec votre avocat."
        ),
        "intake_adverse_intro": (
            "Qui sont les autres personnes ou entreprises concernées ? Cela nous "
            "permet de vérifier que nous n'avons aucun conflit d'intérêts."
        ),
        "intake_adverse_add": "+ Ajouter une partie",
        "intake_adverse_limit": (
            "Maximum de {max} parties. Vous pourrez compléter avec votre avocat."
        ),
        "intake_consent_text": (
            "Je consens à ce que {firm} recueille les renseignements fournis au présent "
            "formulaire aux fins de l'ouverture et de la gestion de mon dossier, de la "
            "vérification des conflits d'intérêts et des communications avec moi. Ces "
            "renseignements sont conservés de façon sécurisée au Québec/Canada et "
            "traités conformément aux obligations professionnelles de l'avocat et à "
            "la législation applicable sur la protection des renseignements personnels. "
            "Je peux retirer mon consentement en communiquant avec le cabinet, sous "
            "réserve des obligations légales de conservation."
        ),
        "intake_consent_firm_default": "le cabinet",
        "intake_prev": "Précédent",
        "intake_next": "Suivant",
        "intake_clear": "Effacer mes réponses sur cet appareil",
        "intake_err_occ_unknown": (
            "Occupation non reconnue. Rechargez la page : vos réponses sont conservées."
        ),
        "intake_err_field_invalid": "Réponse invalide au champ « {label} ».",
        "intake_err_field_max": "Le champ « {label} » dépasse {max} caractères.",
        "intake_err_field_chevrons": (
            "Le champ « {label} » ne peut pas contenir de texte entre « < » et « > »."
        ),
        "intake_err_org_required": "La dénomination sociale est requise.",
        "intake_err_last_name_required": "Le nom de famille est requis.",
        "intake_err_occupation_required": (
            "L'occupation est requise. Si le champ n'apparaît pas, rechargez la page : "
            "vos réponses sont conservées."
        ),
        "intake_err_phone_required": "Un numéro de téléphone est requis.",
        "intake_err_dob_invalid": (
            "La date de naissance est invalide (format AAAA-MM-JJ, jamais dans le futur)."
        ),
        "intake_err_consent_required": "Le consentement est requis pour transmettre le formulaire.",
        "intake_err_draft_too_large": (
            "Vos réponses dépassent la taille permise. Abrégez les précisions, puis réessayez."
        ),

        # Public & authenticated appointments (RDV)
        "rdv_public_page_title": "Prendre rendez-vous",
        "rdv_public_heading": "Demander un rendez-vous",
        "rdv_public_intro": (
            "Rencontre en visioconférence Microsoft Teams. La confirmation finale a lieu "
            "après vérification de votre adresse courriel et contrôle des conflits d'intérêts."
        ),
        "rdv_disabled": "La prise de rendez-vous en ligne est momentanément désactivée.",
        "rdv_call_us_short": "Joignez-nous au {phone}.",
        "rdv_public_no_slots": "Aucune disponibilité en ligne n'est affichée pour le moment.",
        "rdv_call_firm": "Veuillez communiquer avec le cabinet au {phone}.",
        "rdv_type_label": "Type de rendez-vous",
        "rdv_minutes_unit": "minutes",
        "rdv_date_label": "Date souhaitée",
        "rdv_time_label": "Heure (heure de Montréal)",
        "rdv_no_slots_for_type": "Aucun créneau disponible pour ce type.",
        "rdv_full_name": "Nom complet",
        "rdv_email": "Adresse courriel",
        "rdv_phone": "Téléphone",
        "rdv_adverse_label": "Nom de l'autre partie concernée",
        "rdv_adverse_placeholder": "Un nom ou une entreprise par ligne",
        "rdv_no_adverse": "Aucune partie adverse (p. ex. conseil préventif ou révision de contrat)",
        "rdv_subject_label": "Sujet général",
        "rdv_subject_placeholder": "p. ex. Litige commercial, vice caché, révision de bail",
        "rdv_subject_hint": (
            "N'inscrivez aucun fait détaillé ni renseignement confidentiel dans ce formulaire."
        ),
        "rdv_disclaimer_1": (
            "La soumission de cette demande ne crée aucune relation avocat-client avant "
            "vérification des conflits d'intérêts et confirmation écrite du cabinet."
        ),
        "rdv_disclaimer_2": (
            "L'enregistrement, la transcription et la prise de notes assistée par "
            "intelligence artificielle (Microsoft Teams) démarrent automatiquement "
            "lors de la rencontre ; vous pouvez demander d'y mettre fin en début d'appel."
        ),
        "rdv_submit_btn": "Vérifier mon courriel pour réserver",
        "rdv_success_title": "Demande reçue — vérifiez votre boîte de réception.",
        "rdv_success_body": (
            "Si la demande est recevable, un courriel contenant votre lien de "
            "vérification vient d'être envoyé. Cliquez sur ce lien pour retenir le créneau choisi."
        ),

        "rdv_manage_page_title": "Votre rendez-vous",
        "rdv_teams_duration": "Visioconférence Microsoft Teams ({minutes} minutes).",
        "rdv_holding_wait": (
            "Vérification de votre créneau en cours… Cette page se mettra à jour "
            "automatiquement dans un instant."
        ),
        "rdv_slot_taken_banner": (
            "Le créneau précédemment demandé n'est plus libre. Votre adresse courriel "
            "étant vérifiée, choisissez simplement un autre créneau ci-dessous."
        ),
        "rdv_manage_no_slots": "Aucune disponibilité n'est actuellement libre en ligne.",
        "rdv_points_label": "Points à aborder à l'ordre du jour",
        "rdv_points_placeholder": "Sujets ou questions que vous souhaitez ajouter à l'ordre du jour",
        "rdv_confirm_slot_btn": "Confirmer ce créneau",
        "rdv_saving": "Enregistrement en cours…",
        "rdv_scheduled_heading": "Rendez-vous prévu",
        "rdv_status_confirmed": "Confirmé",
        "rdv_status_pending": "En attente de confirmation",
        "rdv_confirmed_help": "Votre invitation Microsoft Teams vous a été transmise par courriel.",
        "rdv_pending_help": (
            "Votre créneau est retenu. Le cabinet vous transmettra l'invitation Teams après validation."
        ),
        "rdv_reschedule_open": "Déplacer ce rendez-vous",
        "rdv_reschedule_no_slots": "Aucun autre créneau n'est disponible en ligne pour le moment.",
        "rdv_new_date": "Nouvelle date",
        "rdv_new_time": "Nouvelle heure",
        "rdv_reschedule_confirm": "Valider le déplacement",
        "rdv_cancel_open": "Annuler ce rendez-vous",
        "rdv_cancel_prompt": "Confirmez-vous l'annulation définitive de ce rendez-vous ?",
        "rdv_cancel_confirm": "Oui, annuler mon rendez-vous",
        "rdv_updating": "Mise à jour en cours…",
        "rdv_cutoff_notice": (
            "Les modifications et annulations en ligne ne sont plus possibles dans les "
            "{hours} heures précédant le rendez-vous."
        ),
        "rdv_call_firm_short": "Veuillez appeler le cabinet au {phone}.",
        "rdv_cancelled_notice": "Ce rendez-vous a été annulé. Vous pouvez fermer cette page.",
        "rdv_inactive_notice": "Cette demande de rendez-vous n'est plus active.",

        "rdv_err_dispo_unavailable": "Les disponibilités ne sont pas accessibles pour le moment.",
        "rdv_err_invalid_type": "Veuillez choisir un type de rendez-vous offert.",
        "rdv_err_slot_unavailable": "Ce créneau n'est plus disponible. Veuillez en choisir un autre.",
        "rdv_err_name": "Veuillez indiquer votre nom complet (sans chevrons).",
        "rdv_err_email": "Veuillez indiquer une adresse courriel valide.",
        "rdv_err_phone": "Veuillez indiquer un numéro de téléphone valide.",
        "rdv_err_max_adverses": "Maximum {max} parties adverses peuvent être indiquées.",
        "rdv_err_adverse_invalid": "Nom de partie adverse invalide ou trop long.",
        "rdv_err_adverse_required": (
            "Veuillez nommer l'autre partie concernée (pour la vérification des "
            "conflits d'intérêts) ou cocher « Aucune partie adverse »."
        ),
        "rdv_err_subject": (
            "Veuillez indiquer brièvement le sujet général de votre demande "
            "(maximum 300 caractères, sans renseignements confidentiels)."
        ),
        "rdv_err_points": (
            "Les points à aborder ne doivent pas dépasser {max} caractères "
            "ni contenir de chevrons (< ou >)."
        ),
        "rdv_err_already_booked": "Ce rendez-vous est déjà enregistré.",
        "rdv_err_cannot_reschedule": "Ce rendez-vous ne peut pas être déplacé dans son état actuel.",
        "rdv_err_reschedule_cutoff": "Le délai minimal pour déplacer ce rendez-vous en ligne est dépassé.",
        "rdv_err_same_slot": "Veuillez choisir un créneau différent de l'actuel.",
        "rdv_err_cannot_cancel": "Ce rendez-vous ne peut pas être annulé dans son état actuel.",
        "rdv_err_cancel_cutoff": "Le délai minimal pour annuler ce rendez-vous en ligne est dépassé.",

        # JS bundles
        "js_entree_echec_ouverture": (
            "Impossible d'ouvrir la session avec ce lien. "
            "Vérifiez l'adresse saisie, ou demandez un nouveau lien ci-dessous."
        ),
        "js_entree_renvoi_ok": "Si l'invitation est valide, un nouveau lien vient d'être transmis.",
        "js_entree_trop_de_demandes": (
            "Trop de demandes. Réessayez dans une heure, ou joignez-nous directement."
        ),
        "js_entree_renvoi_echec": (
            "Impossible d'envoyer le lien pour l'instant. Réessayez dans quelques minutes."
        ),
        "js_entree_erreur_reseau": "Erreur de réseau. Vérifiez votre connexion et réessayez.",

        "js_docs_status_received": "reçu",
        "js_docs_status_rejected": "rejeté",
        "js_docs_status_queued": "en file",
        "js_docs_rejected_prefix": "rejeté : ",
        "js_docs_refused_default": "refusé",
        "js_docs_network_retry": "erreur réseau — réessayez",
        "js_docs_submit_network": "Erreur réseau. Réessayez.",
        "js_docs_unit_mb": "Mo",
        "js_docs_unit_kb": "ko",
        "js_docs_unit_b": "o",

        "js_intake_adverse_name_ph": "Nom de la personne ou de l’entreprise",
        "js_intake_adverse_precision_ph": "Lien avec vous (facultatif) — ex. « mon ancien employeur »",
        "js_intake_adverse_remove": "Retirer",
        "js_intake_adverse_empty": "Aucune partie indiquée. Vous pouvez passer cette étape.",
        "js_intake_adverse_summary": "Partie adverse",
        "js_intake_btn_submit": "Transmettre",
        "js_intake_err_org": "Veuillez indiquer la dénomination sociale.",
        "js_intake_err_last_name": "Veuillez indiquer votre nom de famille.",
        "js_intake_err_occupation": "Veuillez indiquer votre occupation.",
        "js_intake_err_dob_format": "La date de naissance doit être au format AAAA-MM-JJ.",
        "js_intake_err_dob_future": "La date de naissance ne peut pas être dans le futur.",
        "js_intake_err_phone": "Veuillez indiquer un numéro de téléphone.",
        "js_intake_err_consent": "Veuillez cocher le consentement pour transmettre le formulaire.",
        "js_intake_err_generic": "Une erreur est survenue. Réessayez dans un instant.",
        "js_intake_err_network": (
            "Erreur de réseau. Vos réponses sont conservées sur cet appareil — réessayez dans un instant."
        ),

        "js_rdv_pick_time": "Veuillez choisir une heure de rendez-vous.",
        "js_rdv_pick_new_slot": "Veuillez choisir un nouveau créneau.",
        "js_rdv_err_generic": "Une erreur est survenue.",
        "js_rdv_err_reschedule": "Impossible de déplacer le rendez-vous.",
        "js_rdv_err_cancel": "Impossible d'annuler ce rendez-vous.",
        "js_rdv_err_network": "Erreur de réseau. Veuillez réessayer.",
        "js_rdv_public_err_network": "Erreur de réseau. Veuillez réessayer dans un instant.",
    },
    "en": {
        # Shell & footer
        "portal_title": "Secure Portal",
        "nav_lang_label": "Language selection",
        "footer_encrypted": "Encrypted transmission — this portal is restricted to invited individuals.",
        "footer_help_phone": "Need help? Call us at {phone}.",

        # Error handlers & error page
        "err_not_found": "Page not found.",
        "err_too_large": "Request too large.",
        "err_csrf": "Invalid session. Please reload the page.",
        "err_invalid_or_expired": "Invalid or expired invitation.",
        "err_too_many": "Too many requests. Please try again shortly.",
        "err_unavailable": "Service temporarily unavailable. Please try again in a moment.",
        "err_server": "An error occurred. Please try again.",
        "err_page_title": "Error",
        "err_page_heading": "An error occurred",
        "err_page_fallback": "Please try again later.",
        "err_back_home": "Return to sign-in",

        # Entrée / sign-in / resend
        "entree_page_title": "Sign In",
        "entree_verify_heading": "Confirm your email address",
        "entree_verify_intro": (
            "To confirm your identity, enter the email address to which "
            "the invitation was sent."
        ),
        "entree_email_label": "Email address",
        "entree_continue": "Continue",
        "entree_resume_heading": "Resume",
        "entree_resume_intro_prefix": "This browser is already signed in as",
        "entree_not_me": "Not me",
        "entree_link_broken": "Link not working? Request a new link",
        "entree_resend_heading": "New link",
        "entree_resend_intro": (
            "Sign-in links are single-use and short-lived. Enter the exact email address "
            "to which the invitation was sent: a new link will be sent immediately."
        ),
        "entree_resend_email_label": "Invitation email address",
        "entree_resend_btn": "Request a new link",
        "entree_book_rdv_link": "Schedule an appointment online",
        "renvoi_constant_reply": (
            "If the invitation is valid, a new link has been sent. "
            "If you do not receive it, please call us at (514) 737-2525."
        ),

        # Documents upload page & APIs
        "docs_page_title": "Document Upload",
        "docs_heading": "Document Upload",
        "docs_formats_notice": (
            "Accepted formats: PDF, images (JPEG, PNG, HEIC/HEIF, TIFF, WEBP, GIF, BMP), "
            "Office/OpenDocument/RTF documents, text/CSV/MD, emails (EML, MSG), "
            "archives (ZIP, 7Z, RAR), audio, and video. Maximum size: {max_mb} MB per file."
        ),
        "docs_remaining": "You have {count} file(s) remaining for this upload.",
        "docs_personal_warning": "This link is strictly personal and must not be forwarded.",
        "docs_drop_prompt": "Drag and drop your files here",
        "docs_or": "or",
        "docs_choose_files": "choose files",
        "docs_submit": "Submit documents",
        "upload_bad_ext": (
            "File type not allowed. Accepted formats: PDF, images "
            "(JPEG, PNG, HEIC/HEIF, TIFF, WEBP, GIF, BMP), Office/OpenDocument/RTF "
            "documents, text/CSV/MD, emails (EML, MSG), archives (ZIP, 7Z, RAR), "
            "audio, and video."
        ),
        "upload_bad_size": "Each file must be between 1 byte and {max_mb} MB.",
        "upload_quota_files": "Maximum number of files reached for this upload.",
        "upload_quota_volume": "Maximum total upload size reached.",
        "upload_open_error": "Error starting file upload. Please try again.",
        "final_no_batch": "No active upload batch.",
        "final_no_files": "No files received.",
        "final_invalid_req": "Invalid request.",
        "final_submit_error": "Error submitting documents. Please try again.",

        # Confirmation page
        "conf_intake_title": "Form Submitted",
        "conf_docs_title": "Transmission Received",
        "conf_intake_body": (
            "Your form has been submitted. We will confirm next steps by email."
        ),
        "conf_edit_answers": "Edit my answers",
        "conf_docs_body": (
            "Your upload has been received. An acknowledgment will be sent to you by email."
        ),
        "conf_close_page": "You may close this page.",

        # Intake / opening form & APIs
        "intake_page_title": "Client File Opening",
        "intake_intro": (
            "This information helps us open your file. It takes about five minutes."
        ),
        "intake_already_submitted": (
            "You have already submitted this form. You may edit and resubmit it: "
            "the most recent version will be reviewed."
        ),
        "intake_draft_found": "Saved answers started on this device were found.",
        "intake_draft_resume": "Resume",
        "intake_draft_restart": "Start over",
        "intake_step_1": "1. Identity",
        "intake_step_2": "2. Contact",
        "intake_step_3": "3. Other parties",
        "intake_step_4": "4. Review",
        "intake_type_individual": "Individual",
        "intake_type_org": "Business / organization",
        "intake_first_name": "First name",
        "intake_last_name": "Last name",
        "intake_optional": "(optional)",
        "intake_dob": "Date of birth",
        "intake_dob_hint": "Helps us distinguish you from someone with the same name.",
        "intake_occupation": "Occupation",
        "intake_choose": "Choose",
        "intake_occupation_hint": (
            "Professional regulations require your lawyer to record your occupation."
        ),
        "intake_job_title": "Job title or profession",
        "intake_org_name": "Legal entity name",
        "intake_neq": "NEQ",
        "intake_language": "Preferred language of communication",
        "intake_lang_fr": "French",
        "intake_lang_en": "English",
        "intake_email": "Email",
        "intake_email_hint": "This is the address to which your invitation was sent.",
        "intake_phone": "Phone",
        "intake_phone2": "Secondary phone",
        "intake_address": "Address",
        "intake_address_placeholder": "Street number and name",
        "intake_unit": "Unit / Apt.",
        "intake_city": "City",
        "intake_province": "Province / State",
        "intake_postal": "Postal code",
        "intake_country": "Country",
        "intake_adverse_warning_1": "Provide only ",
        "intake_adverse_warning_bold1": "names",
        "intake_adverse_warning_mid": ". ",
        "intake_adverse_warning_bold2": "Do not describe your situation",
        "intake_adverse_warning_2": (
            " or the facts of your matter in this form; those will be discussed with your lawyer."
        ),
        "intake_adverse_intro": (
            "Who are the other people or businesses involved? This allows us to check "
            "for any conflict of interest."
        ),
        "intake_adverse_add": "+ Add a party",
        "intake_adverse_limit": (
            "Maximum of {max} parties. You can provide any others to your lawyer."
        ),
        "intake_consent_text": (
            "I consent to {firm} collecting the information provided in this form for "
            "the purpose of opening and managing my file, conducting conflict-of-interest "
            "checks, and communicating with me. This information is stored securely in "
            "Québec/Canada and handled in accordance with the lawyer's professional "
            "obligations and applicable personal information protection legislation. I may "
            "withdraw my consent by contacting the firm, subject to legal retention obligations."
        ),
        "intake_consent_firm_default": "the firm",
        "intake_prev": "Previous",
        "intake_next": "Next",
        "intake_clear": "Clear my answers on this device",
        "intake_err_occ_unknown": (
            "Unrecognized occupation. Reload the page: your answers are preserved."
        ),
        "intake_err_field_invalid": 'Invalid response for the field "{label}".',
        "intake_err_field_max": 'The field "{label}" exceeds {max} characters.',
        "intake_err_field_chevrons": (
            'The field "{label}" cannot contain text between "<" and ">".'
        ),
        "intake_err_org_required": "The legal entity name is required.",
        "intake_err_last_name_required": "Last name is required.",
        "intake_err_occupation_required": (
            "Occupation is required. If the field is missing, reload the page: "
            "your answers are preserved."
        ),
        "intake_err_phone_required": "A phone number is required.",
        "intake_err_dob_invalid": (
            "Date of birth is invalid (YYYY-MM-DD format, cannot be in the future)."
        ),
        "intake_err_consent_required": "Consent is required to submit the form.",
        "intake_err_draft_too_large": (
            "Your responses exceed the maximum allowed size. Please shorten any details and try again."
        ),

        # Public & authenticated appointments (RDV)
        "rdv_public_page_title": "Schedule an Appointment",
        "rdv_public_heading": "Request an Appointment",
        "rdv_public_intro": (
            "Microsoft Teams video meeting. Final confirmation occurs after email "
            "verification and a conflict-of-interest check."
        ),
        "rdv_disabled": "Online appointment scheduling is temporarily unavailable.",
        "rdv_call_us_short": "Please call us at {phone}.",
        "rdv_public_no_slots": "No online time slots are currently available.",
        "rdv_call_firm": "Please contact the firm at {phone}.",
        "rdv_type_label": "Appointment type",
        "rdv_minutes_unit": "minutes",
        "rdv_date_label": "Preferred date",
        "rdv_time_label": "Time (Montréal time)",
        "rdv_no_slots_for_type": "No time slots available for this appointment type.",
        "rdv_full_name": "Full name",
        "rdv_email": "Email address",
        "rdv_phone": "Phone",
        "rdv_adverse_label": "Name of the other party involved",
        "rdv_adverse_placeholder": "One person or company name per line",
        "rdv_no_adverse": "No opposing party (e.g., preventive advice or contract review)",
        "rdv_subject_label": "General subject",
        "rdv_subject_placeholder": "e.g., Commercial dispute, latent defect, lease review",
        "rdv_subject_hint": (
            "Do not include detailed facts or confidential information in this form."
        ),
        "rdv_disclaimer_1": (
            "Submitting this request does not create a lawyer-client relationship "
            "prior to conflict-of-interest clearance and written confirmation from the firm."
        ),
        "rdv_disclaimer_2": (
            "Recording, transcription, and AI-assisted note-taking (Microsoft Teams) "
            "start automatically during the meeting; you may ask to stop them at the "
            "beginning of the call."
        ),
        "rdv_submit_btn": "Verify my email to book",
        "rdv_success_title": "Request received — please check your inbox.",
        "rdv_success_body": (
            "If your request is eligible, an email containing your verification link "
            "has been sent. Click that link to hold your selected time slot."
        ),

        "rdv_manage_page_title": "Your Appointment",
        "rdv_teams_duration": "Microsoft Teams video meeting ({minutes} minutes).",
        "rdv_holding_wait": (
            "Verifying your time slot… This page will update automatically in a moment."
        ),
        "rdv_slot_taken_banner": (
            "The previously requested time slot is no longer available. Since your email "
            "is verified, simply choose another time slot below."
        ),
        "rdv_manage_no_slots": "No online time slots are currently available.",
        "rdv_points_label": "Topics to cover on the agenda",
        "rdv_points_placeholder": "Topics or questions you would like to add to the agenda",
        "rdv_confirm_slot_btn": "Confirm this time slot",
        "rdv_saving": "Saving…",
        "rdv_scheduled_heading": "Scheduled appointment",
        "rdv_status_confirmed": "Confirmed",
        "rdv_status_pending": "Pending confirmation",
        "rdv_confirmed_help": "Your Microsoft Teams invitation has been sent to you by email.",
        "rdv_pending_help": (
            "Your time slot is held. The firm will send you the Teams invitation after review."
        ),
        "rdv_reschedule_open": "Reschedule this appointment",
        "rdv_reschedule_no_slots": "No other online time slots are currently available.",
        "rdv_new_date": "New date",
        "rdv_new_time": "New time",
        "rdv_reschedule_confirm": "Confirm new time",
        "rdv_cancel_open": "Cancel this appointment",
        "rdv_cancel_prompt": "Are you sure you want to permanently cancel this appointment?",
        "rdv_cancel_confirm": "Yes, cancel my appointment",
        "rdv_updating": "Updating…",
        "rdv_cutoff_notice": (
            "Online changes and cancellations are no longer available within "
            "{hours} hours of the appointment."
        ),
        "rdv_call_firm_short": "Please call the firm at {phone}.",
        "rdv_cancelled_notice": "This appointment has been cancelled. You may close this page.",
        "rdv_inactive_notice": "This appointment request is no longer active.",

        "rdv_err_dispo_unavailable": "Availability is not accessible right now.",
        "rdv_err_invalid_type": "Please select an available appointment type.",
        "rdv_err_slot_unavailable": "This time slot is no longer available. Please choose another one.",
        "rdv_err_name": "Please enter your full name (without angle brackets).",
        "rdv_err_email": "Please enter a valid email address.",
        "rdv_err_phone": "Please enter a valid phone number.",
        "rdv_err_max_adverses": "A maximum of {max} other parties may be entered.",
        "rdv_err_adverse_invalid": "Other party name is invalid or too long.",
        "rdv_err_adverse_required": (
            'Please name the other party involved (for conflict-of-interest checks) or check "No opposing party".'
        ),
        "rdv_err_subject": (
            "Please briefly indicate the general subject of your request "
            "(maximum 300 characters, without confidential details)."
        ),
        "rdv_err_points": (
            "Agenda topics must not exceed {max} characters "
            "or contain angle brackets (< or >)."
        ),
        "rdv_err_already_booked": "This appointment has already been booked.",
        "rdv_err_cannot_reschedule": "This appointment cannot be rescheduled in its current state.",
        "rdv_err_reschedule_cutoff": (
            "The minimum notice period to reschedule this appointment online has passed."
        ),
        "rdv_err_same_slot": "Please choose a different time slot from your current one.",
        "rdv_err_cannot_cancel": "This appointment cannot be cancelled in its current state.",
        "rdv_err_cancel_cutoff": (
            "The minimum notice period for online cancellation has passed."
        ),

        # JS bundles
        "js_entree_echec_ouverture": (
            "Unable to sign in with this link. "
            "Check the email address entered, or request a new link below."
        ),
        "js_entree_renvoi_ok": "If the invitation is valid, a new link has been sent.",
        "js_entree_trop_de_demandes": (
            "Too many requests. Please try again in an hour, or contact us directly."
        ),
        "js_entree_renvoi_echec": (
            "Unable to send the link right now. Please try again in a few minutes."
        ),
        "js_entree_erreur_reseau": "Network error. Please check your connection and try again.",

        "js_docs_status_received": "received",
        "js_docs_status_rejected": "rejected",
        "js_docs_status_queued": "queued",
        "js_docs_rejected_prefix": "rejected: ",
        "js_docs_refused_default": "refused",
        "js_docs_network_retry": "network error — please retry",
        "js_docs_submit_network": "Network error. Please try again.",
        "js_docs_unit_mb": "MB",
        "js_docs_unit_kb": "KB",
        "js_docs_unit_b": "B",

        "js_intake_adverse_name_ph": "Name of person or business",
        "js_intake_adverse_precision_ph": 'Relationship to you (optional) — e.g. "my former employer"',
        "js_intake_adverse_remove": "Remove",
        "js_intake_adverse_empty": "No other parties listed. You may skip this step.",
        "js_intake_adverse_summary": "Other party",
        "js_intake_btn_submit": "Submit",
        "js_intake_err_org": "Please enter the legal entity name.",
        "js_intake_err_last_name": "Please enter your last name.",
        "js_intake_err_occupation": "Please select your occupation.",
        "js_intake_err_dob_format": "Date of birth must be in YYYY-MM-DD format.",
        "js_intake_err_dob_future": "Date of birth cannot be in the future.",
        "js_intake_err_phone": "Please enter a phone number.",
        "js_intake_err_consent": "Please check the consent box to submit the form.",
        "js_intake_err_generic": "An error occurred. Please try again in a moment.",
        "js_intake_err_network": (
            "Network error. Your answers are saved on this device — please try again in a moment."
        ),

        "js_rdv_pick_time": "Please select an appointment time.",
        "js_rdv_pick_new_slot": "Please select a new time slot.",
        "js_rdv_err_generic": "An error occurred.",
        "js_rdv_err_reschedule": "Unable to reschedule the appointment.",
        "js_rdv_err_cancel": "Unable to cancel this appointment.",
        "js_rdv_err_network": "Network error. Please try again.",
        "js_rdv_public_err_network": "Network error. Please try again in a moment.",
    },
}


def tr(key: str, lang: str = "fr", **kwargs: object) -> str:
    """Look up localized portal copy for *key* and interpolate optional kwargs."""
    table = STRINGS["en" if lang == "en" else "fr"]
    text = table[key]
    return text.format(**kwargs) if kwargs else text


_RDV_NOTICE_PAIRS: tuple[tuple[str, str], ...] = (
    (
        "Le délai minimal pour déplacer ce rendez-vous est dépassé.",
        "The minimum notice period to reschedule this appointment has passed.",
    ),
    (
        "Ce créneau vient d'être pris. Votre rendez-vous initial est maintenu.",
        "This time slot was just taken. Your original appointment remains unchanged.",
    ),
    (
        "Le délai minimal d'annulation en ligne est dépassé.",
        "The minimum notice period for online cancellation has passed.",
    ),
)

_RDV_NOTICE_TO_FR = {en: fr for fr, en in _RDV_NOTICE_PAIRS}
_RDV_NOTICE_TO_EN = {fr: en for fr, en in _RDV_NOTICE_PAIRS}


def translate_rdv_notice(msg: object, lang: str = "fr") -> str:
    """Translate a known persisted ``dernier_report_echec`` notice to *lang*."""
    text = str(msg or "").strip()
    if not text:
        return ""
    if lang == "en":
        return _RDV_NOTICE_TO_EN.get(text, text)
    return _RDV_NOTICE_TO_FR.get(text, text)


def js_bundle(page: str, lang: str = "fr") -> dict[str, str]:
    """Return the localized JS message dictionary for a portal template."""
    l = "en" if lang == "en" else "fr"
    if page == "entree":
        return {
            "echec_ouverture": tr("js_entree_echec_ouverture", l),
            "renvoi_ok": tr("js_entree_renvoi_ok", l),
            "indisponible": tr("err_unavailable", l),
            "trop_de_demandes": tr("js_entree_trop_de_demandes", l),
            "renvoi_echec": tr("js_entree_renvoi_echec", l),
            "erreur_reseau": tr("js_entree_erreur_reseau", l),
        }
    if page == "documents":
        return {
            "status_received": tr("js_docs_status_received", l),
            "status_rejected": tr("js_docs_status_rejected", l),
            "status_queued": tr("js_docs_status_queued", l),
            "rejected_prefix": tr("js_docs_rejected_prefix", l),
            "refused_default": tr("js_docs_refused_default", l),
            "network_retry": tr("js_docs_network_retry", l),
            "submit_error": tr("final_submit_error", l),
            "submit_network": tr("js_docs_submit_network", l),
            "unit_mb": tr("js_docs_unit_mb", l),
            "unit_kb": tr("js_docs_unit_kb", l),
            "unit_b": tr("js_docs_unit_b", l),
        }
    if page == "ouverture":
        return {
            "label_prenom": tr("intake_first_name", l),
            "label_nom": tr("intake_last_name", l),
            "label_date_naissance": tr("intake_dob", l),
            "label_occupation": tr("intake_occupation", l),
            "label_poste": tr("intake_job_title", l),
            "label_denomination": tr("intake_org_name", l),
            "label_neq": tr("intake_neq", l),
            "label_langue": "Language" if l == "en" else "Langue",
            "label_courriel": tr("intake_email", l),
            "label_telephone": tr("intake_phone", l),
            "label_telephone2": tr("intake_phone2", l),
            "label_adresse_rue": tr("intake_address", l),
            "label_adresse_app": tr("intake_unit", l),
            "label_adresse_ville": tr("intake_city", l),
            "label_adresse_province": tr("intake_province", l),
            "label_adresse_code_postal": tr("intake_postal", l),
            "label_adresse_pays": tr("intake_country", l),
            "lang_fr_val": tr("intake_lang_fr", l),
            "lang_en_val": tr("intake_lang_en", l),
            "adverse_name_ph": tr("js_intake_adverse_name_ph", l),
            "adverse_precision_ph": tr("js_intake_adverse_precision_ph", l),
            "adverse_remove": tr("js_intake_adverse_remove", l),
            "adverse_empty": tr("js_intake_adverse_empty", l),
            "adverse_summary": tr("js_intake_adverse_summary", l),
            "btn_next": tr("intake_next", l),
            "btn_submit": tr("js_intake_btn_submit", l),
            "err_org": tr("js_intake_err_org", l),
            "err_last_name": tr("js_intake_err_last_name", l),
            "err_occupation": tr("js_intake_err_occupation", l),
            "err_dob_format": tr("js_intake_err_dob_format", l),
            "err_dob_future": tr("js_intake_err_dob_future", l),
            "err_phone": tr("js_intake_err_phone", l),
            "err_consent": tr("js_intake_err_consent", l),
            "err_generic": tr("js_intake_err_generic", l),
            "err_network": tr("js_intake_err_network", l),
        }
    if page == "rdv_public":
        return {
            "pick_time": tr("js_rdv_pick_time", l),
            "err_generic": tr("err_server", l),
            "err_network": tr("js_rdv_public_err_network", l),
        }
    if page == "rendez_vous":
        return {
            "pick_time": tr("js_rdv_pick_time", l),
            "pick_new_slot": tr("js_rdv_pick_new_slot", l),
            "err_generic": tr("js_rdv_err_generic", l),
            "err_reschedule": tr("js_rdv_err_reschedule", l),
            "err_cancel": tr("js_rdv_err_cancel", l),
            "err_network": tr("js_rdv_err_network", l),
        }
    raise KeyError(f"Unknown portal page bundle: {page!r}")


__all__ = [
    "COOKIE_NAME",
    "STRINGS",
    "VALID_LANGS",
    "js_bundle",
    "normalize_lang",
    "tr",
    "translate_rdv_notice",
]
