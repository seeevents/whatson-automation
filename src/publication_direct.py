"""
Module de Publication DIRECT - logique metier (dedoublonnage, decision
creation/mise a jour, ecriture) en Python pur via le client MCP direct
(src/goodbarber_mcp_client.py), sans passer par l'agent Claude pour
l'orchestration. Ne garde des petits appels Claude ISOLES (pas d'outils
MCP attaches, donc peu couteux) que pour les taches necessitant une vraie
comprehension du langage : description SEO, categorie de type (DJ/Food/
etc), et synthese multi-sources.

Objectif explicite (demande utilisateur) : minimiser au maximum les
credits Anthropic, dans une logique de sobriete/ecologie autant que de
cout, tout en preservant la qualite des decisions difficiles.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta
from difflib import SequenceMatcher

from config import settings
from src import airtable_client, claude_client, geocoding, goodbarber_mcp_client, msgraph_client, publication_supabase
from src.publication import _report_to_client_and_tracking

logger = logging.getLogger("whatson.publication_direct")

# --- Categories fixes GoodBarber (confirmees stables) ---
CAT_TODAY = 10679997
CAT_THIS_WEEK = 10679998
CAT_LATER = 10680000
CAT_TOP_EVENTS = 10683231  # jamais toucher
CAT_TYPES = {
    "DJ": 16725017,
    "Food": 10680003,
    "Kids": 10680004,
    "Art": 10680005,
    "Sport": 10680006,
    "Dance": 10680007,
    "Wellness": 10680008,
    "Other": 10680009,
}

SEO_SYSTEM_PROMPT = """Write a SEO meta description for the given event in the given venue in Bali in approximately 120 characters in english and using SEO longtail keywords. Respond with ONLY a JSON object, nothing else, format: {"description": "..."}"""

CATEGORY_SYSTEM_PROMPT = """Tu classes un evenement dans UNE categorie de type parmi : DJ, Food, Kids, Art, Sport, Dance, Wellness, Other. Choisis DJ si un DJ ou artiste musical live est mentionne. Choisis Other si aucune categorie ne correspond clairement. Reponds avec UNIQUEMENT un objet JSON, format : {"category": "DJ|Food|Kids|Art|Sport|Dance|Wellness|Other"}"""

TIME_SYSTEM_PROMPT = """Extrait l'heure de DEBUT precise mentionnee dans ce texte d'evenement, si elle existe (ex: "doors open at 9pm" -> "21:00", "starts 8pm" -> "20:00", "from 6 to 9pm" -> "18:00"). Si AUCUNE heure precise n'est mentionnee (seulement une date ou un jour), reponds avec une chaine vide. Reponds avec UNIQUEMENT un objet JSON, format : {"time": "HH:MM" ou ""}"""


def _extract_instagram_username(url: str) -> str:
    """Extrait le nom d'utilisateur Instagram d'une URL, normalise (casse, slash final)."""
    if not url:
        return ""
    match = re.search(r"instagram\.com/([^/?]+)", url, re.IGNORECASE)
    return match.group(1).lower().rstrip("/") if match else ""


def _slugify(text: str) -> str:
    """Convertit un titre en slug URL (minuscules, tirets). GoodBarber ne
    rafraichit JAMAIS le slug automatiquement sur une mise a jour - il faut
    le renvoyer explicitement a chaque fois pour que l'URL reste synchro
    avec le titre courant (sinon elle reste figee sur le tout premier
    titre de creation, potentiellement tres ancien apres plusieurs
    mises a jour)."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:200]


def _compute_date_category(event_date_str: str) -> int:
    """Reproduit la formule de categorie de date (Today/This Week/Later)."""
    if not event_date_str:
        return CAT_LATER
    try:
        event_date = datetime.strptime(str(event_date_str)[:10], "%Y-%m-%d").date()
    except ValueError:
        return CAT_LATER
    today = datetime.now(settings.BALI_TZ).date()
    if event_date == today:
        return CAT_TODAY
    days_until_sunday = 7 - today.isoweekday()
    end_of_week = today + timedelta(days=days_until_sunday)
    if event_date <= end_of_week:
        return CAT_THIS_WEEK
    return CAT_LATER


def _bali_to_goodbarber_iso(date_str: str, hour: int = 20, minute: int = 0) -> str:
    """
    Convertit une date (YYYY-MM-DD) + heure Bali en chaine ISO avec le
    fuseau GoodBarber (UTC+2, Bali = UTC+8 -> soustraire 6h). Par defaut
    20h Bali si aucune heure precise n'est connue (allDay gere separement).
    """
    dt_bali = datetime.strptime(date_str, "%Y-%m-%d").replace(hour=hour, minute=minute)
    dt_goodbarber = dt_bali - timedelta(hours=6)
    return dt_goodbarber.strftime("%Y-%m-%dT%H:%M:%S+02:00")


SEO_HASHTAGS = " #seeeventsbali #ifyouseeyouknow"


def _generate_seo_description(titre: str, venue: str) -> str:
    """Petit appel Claude isole (pas d'outils MCP) - uniquement la description SEO.
    Ajoute toujours les hashtags de marque a la fin (regle n°6, oublies dans
    la version initiale de Publication Direct - corrige le 24 aout 2026)."""
    try:
        response = claude_client.call_claude(
            SEO_SYSTEM_PROMPT,
            f"Event: {titre}\nVenue: {venue}, Bali",
            max_tokens=300,
            model=claude_client.SMALL_MODEL,
        )
        result = claude_client.extract_json_from_response(response)
        description = result.get("description", "")
    except claude_client.ClaudeError as exc:
        logger.warning("Echec generation SEO pour '%s': %s", titre, exc)
        description = f"Join {titre} at {venue} in Bali - live event, great vibes, don't miss out."
    return description + SEO_HASHTAGS


def _classify_type_category(titre: str, caption: str) -> int:
    """Petit appel Claude isole (pas d'outils MCP) - uniquement la categorie de type."""
    try:
        response = claude_client.call_claude(
            CATEGORY_SYSTEM_PROMPT,
            f"Titre: {titre}\nTexte: {caption}",
            max_tokens=100,
            model=claude_client.SMALL_MODEL,
        )
        result = claude_client.extract_json_from_response(response)
        category_name = result.get("category", "Other")
        return CAT_TYPES.get(category_name, CAT_TYPES["Other"])
    except claude_client.ClaudeError as exc:
        logger.warning("Echec classification categorie pour '%s': %s", titre, exc)
        return CAT_TYPES["Other"]


def _extract_event_time(caption: str) -> tuple[int, int] | None:
    """Petit appel Claude isole - extrait une heure precise (heure, minute)
    si mentionnee dans le texte, sinon None (l'event reste allDay)."""
    if not caption:
        return None
    try:
        response = claude_client.call_claude(TIME_SYSTEM_PROMPT, f"Texte: {caption}", max_tokens=50, model=claude_client.SMALL_MODEL)
        result = claude_client.extract_json_from_response(response)
        time_str = result.get("time", "")
        if not time_str or ":" not in time_str:
            return None
        hour, minute = time_str.split(":")
        return int(hour), int(minute)
    except (claude_client.ClaudeError, ValueError) as exc:
        logger.warning("Echec extraction heure: %s", exc)
        return None


def _extract_category_ids(event: dict) -> list[int]:
    """Extrait les IDs de categories depuis la structure imbriquee 'sections'
    renvoyee par GoodBarber (sections[].categories[].id), pas un simple
    champ 'categories' comme on pourrait le supposer."""
    ids = []
    for section in event.get("sections", []):
        for cat in section.get("categories", []):
            if "id" in cat:
                ids.append(cat["id"])
    return ids


def _title_similarity(a: str, b: str) -> float:
    """Similarite de texte simple (0-1), en Python pur - utilisee pour la
    detection de doublon potentiel (ex: event cree manuellement sans urlEvent)."""
    return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


async def _find_existing_event(
    client, venue_name: str, instagram_handle: str, titre: str = "", date_str: str = ""
) -> tuple[dict | None, str]:
    """
    Dedoublonnage en Python pur : cherche un event existant pour cette venue.
    Retourne (candidat_confirme_ou_None, note_doublon_potentiel).
    La note est non-vide si un candidat NON confirme (urlEvent absent/different)
    mais avec un titre tres similaire existe deja a la MEME date - signale
    plutot que fusionne automatiquement (trop risque de melanger deux
    evenements reellement differents), pour que l'equipe verifie manuellement.
    """
    target_username = instagram_handle.lower().rstrip("/")
    unconfirmed_same_date_similar = None

    for search_term in (venue_name, instagram_handle):
        if not search_term:
            continue
        result = goodbarber_mcp_client.parse_tool_result(
            await client.call_tool("cms_list_events", {"search": [search_term], "per_page": 20})
        )
        candidates = result.get("items", result.get("events", []))
        for candidate in candidates[:5]:  # plafond, evite trop d'appels get_event
            url_event = candidate.get("urlEvent", "")
            if not url_event:
                detail = goodbarber_mcp_client.parse_tool_result(
                    await client.call_tool("cms_get_event", {"id": candidate["id"]})
                )
                url_event = detail.get("urlEvent", "")
            if _extract_instagram_username(url_event) == target_username:
                return candidate, ""

            # Pas de correspondance confirmee - verifie si c'est un doublon
            # potentiel (meme date + titre tres similaire, ex: event cree
            # manuellement sans urlEvent renseigne).
            candidate_date = str(candidate.get("sortDate", ""))[:10]
            if titre and date_str and candidate_date == date_str:
                similarity = _title_similarity(titre, candidate.get("title", ""))
                if similarity > 0.5:
                    unconfirmed_same_date_similar = candidate

    if unconfirmed_same_date_similar:
        note = (
            f"DOUBLON POTENTIEL: event existant similaire trouve (id {unconfirmed_same_date_similar['id']}, "
            f"titre '{unconfirmed_same_date_similar.get('title', '')}') a la meme date - verifier manuellement."
        )
        return None, note

    return None, ""


async def publish_one_async(client, record: dict) -> dict:
    """
    Publie une ligne Airtable sur GoodBarber, en Python pur (dedoublonnage,
    decision creation/mise a jour, ecriture), avec petits appels Claude
    isoles uniquement pour SEO et categorie de type.
    Retourne {"status": "CREATED"|"UPDATED"|"ERROR", "goodbarber_id": int|None, "message": str}
    """
    f = record["fields"]
    venue_name = f.get(settings.FLD_VENUE_NAME, "")
    instagram = f.get(settings.FLD_INSTAGRAM, "")
    titre = f.get(settings.FLD_TITRE, "")
    date_str = f.get(settings.FLD_DATE, "")
    caption = f.get(settings.FLD_LEGENDE, "")
    image_url = f.get(settings.FLD_IMAGE_URL, "")

    if not date_str:
        return {"status": "ERROR", "goodbarber_id": None, "message": "Aucune date - impossible de publier."}

    date_category = _compute_date_category(date_str)
    type_category = _classify_type_category(titre, caption)
    seo_description = _generate_seo_description(titre, venue_name)
    event_time = _extract_event_time(caption)
    # Evite "X at Venue at Venue" si le titre extrait contient deja le nom
    # de la venue (arrive parfois selon comment Brique 3 a extrait le titre).
    if venue_name and venue_name.lower() in titre.lower():
        full_title = titre
    else:
        full_title = f"{titre} at {venue_name}"
    meta_title = f"{full_title} by SEE Events Bali"
    slug = _slugify(full_title)

    if event_time:
        hour, minute = event_time
        sort_date_iso = _bali_to_goodbarber_iso(date_str, hour=hour, minute=minute)
        end_date_iso = _bali_to_goodbarber_iso(date_str, hour=23, minute=59)
        all_day = False
    else:
        sort_date_iso = _bali_to_goodbarber_iso(date_str)
        end_date_iso = _bali_to_goodbarber_iso(date_str, hour=23, minute=59)
        all_day = True

    existing_ref, doublon_note = await _find_existing_event(client, venue_name, instagram, titre, date_str)

    if existing_ref:
        event_id = existing_ref["id"]
        # Recupere TOUJOURS le detail complet (sections/categories) via
        # cms_get_event - la recherche cms_list_events peut renvoyer des
        # donnees partielles, on ne veut jamais construire l'update sur
        # des infos incompletes.
        existing = goodbarber_mcp_client.parse_tool_result(
            await client.call_tool("cms_get_event", {"id": event_id})
        )
        current_categories = _extract_category_ids(existing)
        non_date_categories = [c for c in current_categories if c not in (CAT_TODAY, CAT_THIS_WEEK, CAT_LATER)]
        new_categories = list(set(non_date_categories + [date_category, type_category]))
        if CAT_TOP_EVENTS in current_categories and CAT_TOP_EVENTS not in new_categories:
            new_categories.append(CAT_TOP_EVENTS)

        update_args = {
            "id": event_id,
            "title": full_title,
            "categories": new_categories,
            "sortDate": sort_date_iso,
            "endDate": end_date_iso,
            "allDay": all_day,
            "meta": {"title": meta_title[:250], "description": seo_description[:500000]},
            "urlEvent": f"https://www.instagram.com/{instagram}/" if instagram else None,
            "slug": slug,
        }
        # Backfill adresse/GPS si l'event reutilise n'en a jamais eu (cree avant
        # l'ajout du geocodage, ou geocodage ayant echoue a l'epoque) - sinon le
        # bug "coordonnees 0,0 / pas d'adresse" persiste indefiniment sur les
        # containers reutilises, meme apres plusieurs mises a jour.
        existing_address = existing.get("address") or ""
        existing_lat = existing.get("latitude") or 0
        existing_lng = existing.get("longitude") or 0
        if not existing_address.strip() or (existing_lat == 0 and existing_lng == 0):
            geo = geocoding.geocode_venue(venue_name)
            if geo:
                update_args["address"] = geo["address"]
                update_args["latitude"] = geo["latitude"]
                update_args["longitude"] = geo["longitude"]

        update_args = {k: v for k, v in update_args.items() if v is not None}
        await client.call_tool("cms_update_event", update_args)

        paragraphs = goodbarber_mcp_client.parse_tool_result(
            await client.call_tool("cms_list_event_paragraphs", {"id": event_id})
        )
        text_paragraphs = [p for p in paragraphs.get("items", []) if p.get("type") == "text"]
        new_content = f'<span style="color:#FFFFFF">{caption}</span>'

        # Determine si l'event existant concerne probablement le MEME
        # evenement reel (fusion multi-sources legitime, ex: plusieurs posts
        # sur la meme soiree) ou si c'est une reutilisation de conteneur pour
        # un evenement DIFFERENT (cas normal du dedoublonnage - Regle n1:
        # reutiliser le plus perime). Dans ce second cas, l'ancien contenu
        # (flyers, texte) n'a plus rien a voir et doit etre REMPLACE, pas
        # fusionne - sinon les anciens flyers/descriptifs s'accumulent
        # indument (signale par Katia le 3 sept 2026).
        existing_sort_date = str(existing.get("sortDate", ""))[:10]
        is_same_event = False
        if existing_sort_date and date_str:
            try:
                d1 = datetime.strptime(existing_sort_date, "%Y-%m-%d").date()
                d2 = datetime.strptime(date_str, "%Y-%m-%d").date()
                is_same_event = abs((d1 - d2).days) <= 2
            except ValueError:
                is_same_event = False

        if text_paragraphs:
            existing_content = text_paragraphs[0].get("content", "")
            if is_same_event and caption and caption not in existing_content:
                # Fusion : ajoute le nouveau texte a la suite de l'existant
                # plutot que de l'ecraser (cas festivals multi-posts sur le
                # meme evenement).
                merged_content = f'{existing_content}<br/>{new_content}' if existing_content else new_content
            elif is_same_event:
                merged_content = existing_content or new_content
            else:
                # Conteneur reutilise pour un evenement different: remplace
                # entierement l'ancien texte, ne le fusionne pas.
                merged_content = new_content
            await client.call_tool(
                "cms_update_event_paragraph",
                {"id": event_id, "paragraph_id": text_paragraphs[0]["id"], "content": merged_content},
            )
        else:
            await client.call_tool(
                "cms_create_event_paragraph", {"id": event_id, "type": "text", "content": new_content}
            )

        # Multi-images : si le MEME evenement recoit une nouvelle image
        # (autre artiste/source), l'ajoute en plus. Si c'est un conteneur
        # reutilise pour un evenement different, supprime d'abord les
        # anciennes photos (anciens flyers sans rapport) avant d'ajouter
        # la nouvelle.
        existing_photos = [p for p in paragraphs.get("items", []) if p.get("type") == "photo"]
        if not is_same_event and existing_photos:
            for photo in existing_photos:
                await client.call_tool(
                    "cms_delete_event_paragraph", {"id": event_id, "paragraph_id": photo["id"]}
                )
            existing_photos = []
        if image_url:
            already_present = any(image_url in (p.get("originalThumbnail") or "") for p in existing_photos)
            if not already_present and len(existing_photos) < 8:
                await client.call_tool(
                    "cms_create_event_paragraph",
                    {"id": event_id, "type": "photo", "originalThumbnail": image_url, "isThumbnail": True},
                )

        result = {
            "status": "UPDATED", "goodbarber_id": event_id,
            "message": f"Evenement mis a jour (id {event_id}).", "event_time": event_time,
        }
        _report_to_client_and_tracking(record, result["status"], result["message"], event_id)
        return result

    else:
        geo = geocoding.geocode_venue(venue_name)
        create_args = {
            "title": full_title,
            "categories": [date_category, type_category],
            "sortDate": sort_date_iso,
            "endDate": end_date_iso,
            "allDay": all_day,
            "meta": {"title": meta_title[:250], "description": seo_description[:500000]},
            "urlEvent": f"https://www.instagram.com/{instagram}/" if instagram else None,
        }
        if geo:
            create_args["address"] = geo["address"]
            create_args["latitude"] = geo["latitude"]
            create_args["longitude"] = geo["longitude"]
        create_args = {k: v for k, v in create_args.items() if v is not None}

        created = goodbarber_mcp_client.parse_tool_result(
            await client.call_tool("cms_create_event", create_args)
        )
        event_id = created.get("id")

        content_html = f'<span style="color:#FFFFFF">{caption}</span>'
        await client.call_tool("cms_create_event_paragraph", {"id": event_id, "type": "text", "content": content_html})
        if image_url:
            await client.call_tool(
                "cms_create_event_paragraph",
                {"id": event_id, "type": "photo", "originalThumbnail": image_url, "isThumbnail": True},
            )

        base_message = f"Nouvel evenement cree (id {event_id})."
        message = f"{base_message} {doublon_note}".strip() if doublon_note else base_message
        result = {"status": "CREATED", "goodbarber_id": event_id, "message": message, "event_time": event_time}
        _report_to_client_and_tracking(record, result["status"], result["message"], event_id)
        return result


async def _run_all_async(client, records: list[dict]) -> dict[str, int]:
    """Traite tous les enregistrements SEQUENTIELLEMENT dans une seule
    session MCP (evite le cout de reconnexion ~5-10s par enregistrement)."""
    summary: dict[str, int] = {}
    supabase_summary: dict[str, int] = {}
    total = len(records)
    for i, record in enumerate(records, start=1):
        record_id = record["id"]
        try:
            result = await publish_one_async(client, record)
            status = result["status"]
            fields = {settings.FLD_ALERTE: result["message"]}
            # Publication V2 (Supabase) en parallele de GoodBarber : uniquement
            # si GoodBarber a reussi, et sans JAMAIS le perturber (le module
            # absorbe toute erreur). Le resultat V2 est ajoute au champ Alerte
            # (ex: "V2: venue ... introuvable") pour que l'equipe le voie.
            if status in ("CREATED", "UPDATED"):
                v2 = publication_supabase.publish_to_supabase(record, result.get("event_time"))
                supabase_summary[v2["status"]] = supabase_summary.get(v2["status"], 0) + 1
                fields[settings.FLD_ALERTE] = f'{result["message"]} | {v2["message"]}'
            if status == "ERROR":
                fields[settings.FLD_STATUT] = settings.STATUT_VALIDE
            else:
                fields[settings.FLD_STATUT] = settings.STATUT_RAPPORTE
                fields[settings.FLD_GOODBARBER_ID] = str(result["goodbarber_id"]) if result["goodbarber_id"] else ""
            airtable_client.update_record(settings.AIRTABLE_TABLE_EVENTS, record_id, fields)
            final_status = fields[settings.FLD_STATUT]
        except Exception as exc:
            logger.exception("Echec non-capture pour %s - remis en Valide", record_id)
            airtable_client.update_record(
                settings.AIRTABLE_TABLE_EVENTS,
                record_id,
                {
                    settings.FLD_STATUT: settings.STATUT_VALIDE,
                    settings.FLD_ALERTE: f"ECHEC AUTOMATIQUE (Publication Direct) : {exc}. A traiter manuellement.",
                },
            )
            final_status = settings.STATUT_VALIDE

        summary[final_status] = summary.get(final_status, 0) + 1
        if i % 10 == 0 or i == total:
            logger.info("Progression: %d/%d traitees (%s)", i, total, summary)

    if supabase_summary:
        logger.info("Publication V2 (Supabase): %s", supabase_summary)
    return summary


def _fetch_records_to_process(dry_run_record_ids: list[str] | None) -> list[dict]:
    """Recupere les enregistrements encore 'Validé' a traiter. Utilisee au
    demarrage ET a chaque tentative de reprise (ne re-recupere jamais les
    lignes deja marquees 'Rapporté' par une tentative precedente)."""
    if dry_run_record_ids:
        records = []
        for rid in dry_run_record_ids:
            found = airtable_client.search_records(
                settings.AIRTABLE_TABLE_EVENTS,
                formula=f"AND(RECORD_ID()='{rid}', {{Statut}} = '{settings.STATUT_VALIDE}')",
                max_records=1,
            )
            if found:
                records.append(found[0])
        return records
    return airtable_client.search_records(
        settings.AIRTABLE_TABLE_EVENTS,
        formula=f"{{Statut}} = '{settings.STATUT_VALIDE}'",
        max_records=settings.MAX_RECORDS_PER_RUN,
    )


def _run_v2_only(dry_run_record_ids: list[str] | None = None) -> dict[str, int]:
    """
    Publication V2 seule (GoodBarber arrete) : aucune session MCP, donc plus
    aucune dependance a GoodBarber. Les lignes dont la venue est introuvable /
    ambigue dans le back-office restent 'Validé' (reprises automatiquement a
    chaque run, des que l'equipe cree la venue) tant que l'event n'est pas
    passe ; ensuite elles passent en 'Rapporté'.
    """
    records = _fetch_records_to_process(dry_run_record_ids)
    logger.info("Publication V2 seule: %d ligne(s) a traiter", len(records))
    today = datetime.now(settings.BALI_TZ).date().isoformat()
    summary: dict[str, int] = {}
    v2_summary: dict[str, int] = {}

    for record in records:
        record_id = record["id"]
        f = record["fields"]
        date_str = f.get(settings.FLD_DATE, "") or ""
        try:
            caption = f.get(settings.FLD_LEGENDE, "") or ""
            # lazy : l'appel Claude (heure) n'a lieu que si la venue est trouvee dans la V2
            v2 = publication_supabase.publish_to_supabase(record, lambda: _extract_event_time(caption))
            v2_status = v2["status"]
            v2_summary[v2_status] = v2_summary.get(v2_status, 0) + 1

            if v2_status in ("created", "updated"):
                _report_to_client_and_tracking(
                    record, "CREATED" if v2_status == "created" else "UPDATED", v2["message"], ""
                )
                new_status = settings.STATUT_RAPPORTE
            elif v2_status == "skipped_outside_bali":
                new_status = settings.STATUT_IGNORE
            elif v2_status in ("skipped_manual_exists", "skipped_invalid"):
                new_status = settings.STATUT_RAPPORTE
            elif v2_status in ("skipped_no_venue", "skipped_ambiguous_venue"):
                # En attente de la creation / correction de la venue dans le back-office
                new_status = settings.STATUT_VALIDE if (date_str and date_str >= today) else settings.STATUT_RAPPORTE
            else:  # skipped_not_configured, error -> on reessaiera au prochain run
                new_status = settings.STATUT_VALIDE
            airtable_client.update_record(
                settings.AIRTABLE_TABLE_EVENTS, record_id,
                {settings.FLD_STATUT: new_status, settings.FLD_ALERTE: v2["message"]},
            )
        except Exception as exc:
            logger.exception("Echec publication V2 pour %s - reste 'Validé'", record_id)
            new_status = settings.STATUT_VALIDE
            try:
                airtable_client.update_record(
                    settings.AIRTABLE_TABLE_EVENTS, record_id,
                    {settings.FLD_ALERTE: f"ECHEC AUTOMATIQUE (Publication V2) : {exc}. Sera reessaye au prochain run."},
                )
            except Exception:
                logger.exception("Impossible d'ecrire l'alerte pour %s", record_id)
        summary[new_status] = summary.get(new_status, 0) + 1

    logger.info("Publication V2 seule terminee: %s | detail V2: %s", summary, v2_summary)
    print(f"::notice::Publication V2: {v2_summary}")
    return summary


def run(dry_run_record_ids: list[str] | None = None, max_session_retries: int = 3) -> dict[str, int]:
    """
    Publie toutes les lignes 'Validé' actuelles via le client MCP direct
    (sans agent Claude pour l'orchestration - petits appels Claude isoles
    uniquement pour SEO/categorie/heure). Si `dry_run_record_ids` est
    fourni, ne traite que ces IDs precis (test isole).

    Resilience : une session MCP couvre potentiellement des dizaines de
    minutes pour un gros volume - si un incident reseau transitoire fait
    tomber la connexion en cours de route (observe le 25 aout 2026), on
    ouvre une NOUVELLE session et on reprend sur ce qui reste encore
    'Validé', plutot que de perdre tout le travail deja accompli.
    """
    if not settings.GOODBARBER_ENABLED:
        return _run_v2_only(dry_run_record_ids)

    combined_summary: dict[str, int] = {}
    total_seen = 0

    for attempt in range(1, max_session_retries + 1):
        records = _fetch_records_to_process(dry_run_record_ids)
        if not records:
            break
        total_seen += len(records)
        logger.info(
            "Publication Direct (tentative %d/%d): %d ligne(s) restante(s) a traiter",
            attempt, max_session_retries, len(records),
        )
        try:
            summary = goodbarber_mcp_client.run_in_session(
                lambda client: _run_all_async(client, records), step_timeout=3600.0
            )
            for status, count in summary.items():
                combined_summary[status] = combined_summary.get(status, 0) + count
            break  # tout s'est bien passe (ou les echecs individuels sont deja geres/comptes)
        except goodbarber_mcp_client.GoodBarberMCPError as exc:
            logger.error(
                "Session MCP interrompue (tentative %d/%d): %s - %s",
                attempt, max_session_retries, exc,
                "nouvelle tentative sur les lignes restantes" if attempt < max_session_retries else "abandon",
            )
            if attempt < max_session_retries:
                # Delai croissant avant de reessayer (30s, 60s...) - laisse le
                # temps a un incident reseau transitoire de se resorber plutot
                # que de re-frapper immediatement un service en difficulte
                # (observe le 28 aout 2026: 3 tentatives en 15s, toutes echouees).
                wait_seconds = 30 * attempt
                logger.info("Attente de %ds avant la prochaine tentative...", wait_seconds)
                time.sleep(wait_seconds)
            if attempt == max_session_retries:
                # Les lignes non traitees restent 'Validé' - rien n'est perdu,
                # elles seront reprises au prochain run.
                combined_summary["SESSION_INTERROMPUE"] = combined_summary.get("SESSION_INTERROMPUE", 0) + 1

    logger.info("Publication Direct terminee: %s (sur %d ligne(s) vues au total)", combined_summary, total_seen)
    return combined_summary
