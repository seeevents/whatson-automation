"""
Module d'extraction Brique 3 - portage des scenarios Make
"WhatsOn - Brique 3 - Collecte & Analyse - Batch N" / "Integration Apify
Direct - Batch N new". Traite un compte Instagram : scrape posts + stories,
extrait les infos d'evenement (texte pour posts, vision pour stories et
posts sans date), ecrit dans Airtable.
"""
from __future__ import annotations

import logging
from datetime import datetime

from config import settings
from src import accounts, airtable_client, apify_client, claude_client, date_extractor, dedup, gemini_client

logger = logging.getLogger("whatson.extraction")

POST_EXTRACTION_SYSTEM_PROMPT = """Tu es un extracteur de donnees d'evenements ultra-precis. Ton travail est d'analyser le texte d'un post ou d'une story Instagram et d'en extraire les informations cles pour un evenement a Bali. REGLE ABSOLUE, SANS AUCUNE EXCEPTION : ta reponse complete doit etre UNIQUEMENT l'objet JSON demande, rien d'autre. Jamais de phrase d'introduction, jamais de question, jamais de conclusion, jamais d'explication en dehors du champ "alerte", et jamais de balises markdown. Meme si le texte est vide, ambigu, absent d'information exploitable, ou si tu as le moindre doute : tu reponds quand meme avec l'objet JSON complet ci-dessous, en mettant tes doutes UNIQUEMENT dans le champ "alerte".
Format attendu (toujours ces 3 cles, jamais autre chose) :
{"titre": "Nom de l'event ou du DJ", "date": "YYYY-MM-DD", "alerte": "Message d'alerte si tu as un doute ou si le post ne concerne pas un evenement, sinon vide"}
IMPORTANT SUR LES DATES : les evenements a Bali se produisent dans le present ou le futur proche (annees courantes, y compris 2026 et au-dela) - c'est NORMAL et attendu, ne traite JAMAIS une date recente ou future comme invalide, suspecte ou anormale. Le champ "date" doit TOUJOURS etre soit un format YYYY-MM-DD strictement valide, soit une chaine vide "" si aucune date n'est determinable - ne mets JAMAIS un timestamp brut, un nombre, ou tout autre format dans ce champ, meme si tu as un doute sur la date : mets alors une chaine vide et explique ton doute dans le champ "alerte".
REGLE CRITIQUE - DATE SANS ANNEE PRECISEE (mois+jour seulement, ex: "Sept 19th-21st", "March 5") : n'utilise JAMAIS l'annee courante par defaut de maniere automatique. Utilise TOUJOURS la date de publication du post comme reference pour deduire l'annee correcte : l'evenement a presque toujours lieu PEU DE TEMPS APRES la publication (memes quelques semaines a quelques mois), pas necessairement dans l'annee de aujourd'hui. Si le post a ete publie il y a longtemps (l'annee de publication est differente de l'annee actuelle) et que la date mois+jour mentionnee tombe logiquement dans l'annee DE PUBLICATION (peu apres la publication), utilise cette annee-la, meme si ca rend l'evenement deja passe par rapport a aujourd'hui - dans ce cas, laisse le champ date rempli avec la date reelle passee (le systeme en aval la traitera comme perimee), NE LA DECALE JAMAIS artificiellement vers une annee future juste pour la rendre "a venir".
CAS CALENDRIER MULTI-EVENEMENTS : si le texte decrit plusieurs soirees/evenements differents sur UNE SEMAINE (ex: programme jour par jour), prefixe le titre par "This Week at [nom de la venue]", utilise comme date le premier jour concerne a partir d'aujourd'hui, et detaille le programme complet dans alerte. Si le texte couvre UN MOIS entier, prefixe plutot le titre par "This Month at [nom de la venue]", meme logique pour la date et le detail en alerte."""

# Prompt MINIMAL (economie de credits) - utilise UNIQUEMENT quand la date a
# deja ete determinee avec confiance par les regles Python (date_extractor),
# donc pas besoin de la logique complexe de raisonnement sur les dates/annees
# ci-dessus - juste le titre, en un appel bien plus court/rapide.
TITLE_ONLY_SYSTEM_PROMPT = """Tu es un extracteur de titre d'evenement. Analyse ce texte Instagram et extrait UNIQUEMENT le nom/titre de l'evenement, du DJ, ou de l'artiste mis en avant (ex: "Sunset Session with DJ Marco", "Live Jazz Night", "Quiz Night"). Reponds avec UNIQUEMENT un objet JSON, rien d'autre, format exact : {"titre": "..."}"""


def _extract_title_only(caption: str) -> str:
    """Appel Claude MINIMAL (economie de credits) - uniquement le titre,
    utilise quand la date est deja sure via les regles Python."""
    response = claude_client.call_claude(
        TITLE_ONLY_SYSTEM_PROMPT, f"Texte Instagram : {caption}", max_tokens=256,
        model=claude_client.SMALL_MODEL,
    )
    result = claude_client.extract_json_from_response(response)
    return result.get("titre", "")


def _extract_from_caption(caption: str, published_timestamp: str, model: str | None = None) -> dict[str, str]:
    user_message = (
        f"Analyse ce texte Instagram (type de contenu : Post) : {caption}\n"
        f"Sache que ce post a ete publie le : {published_timestamp}. Utilise cette date "
        f"de publication pour calculer precisement la date absolue de l'evenement si le "
        f"texte dit 'today', 'tomorrow', 'this Saturday', etc."
    )
    response = claude_client.call_claude(
        POST_EXTRACTION_SYSTEM_PROMPT, user_message, max_tokens=1024, model=model
    )
    return claude_client.extract_json_from_response(response)


def _write_event(
    venue_name: str,
    instagram_username: str,
    titre: str,
    date: str,
    alerte: str,
    image_url: str,
    caption_or_raw: str,
    fallback_date_source: str,
) -> None:
    final_date = date if date else fallback_date_source
    fields = {
        settings.FLD_VENUE_NAME: venue_name,
        settings.FLD_STATUT: settings.STATUT_A_VALIDER,
        settings.FLD_IMAGE_URL: image_url,
        settings.FLD_TITRE: titre,
        settings.FLD_ALERTE: alerte,
        settings.FLD_INSTAGRAM: instagram_username,
        settings.FLD_LEGENDE: caption_or_raw,
    }
    # Airtable (20 oct 2026) rejette desormais une date vide ("") avec un 422
    # "Cannot parse date value" : on omet le champ plutot que d'envoyer "".
    # Meme precaution pour l'URL image (champ de type url).
    if final_date:
        fields[settings.FLD_DATE] = final_date
    if not image_url:
        fields.pop(settings.FLD_IMAGE_URL)
    airtable_client.create_record(settings.AIRTABLE_TABLE_EVENTS, fields)


def process_post(account: accounts.Account, post: dict) -> None:
    """Traite un post: dedup -> extraction texte (hybride Python+Claude) -> fallback vision si besoin -> ecriture.
    Architecture hybride (economie de credits Anthropic) :
    - Date d'abord tentee en Python pur (date_extractor), ancree sur la date de publication du post.
    - Si confiance haute ET une date trouvee : appel Claude MINIMAL juste pour le titre.
    - Si confiance haute mais AUCUNE date trouvee : aucun appel Claude du tout (sera tres
      probablement Ignore par le Tri de toute facon, pas la peine de depenser un appel titre).
    - Si confiance basse (cas ambigu) : fallback sur l'extraction complete (comportement inchange).
    """
    post_url = post.get("url", "")
    if not post_url or dedup.already_processed(post_url):
        return
    claude_client.set_context("extraction", post_url)

    caption = post.get("caption", "") or ""
    timestamp = post.get("timestamp", "")
    fallback_date = ""
    reference_date = None
    if timestamp:
        try:
            dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            fallback_date = dt.strftime("%Y-%m-%d")
            reference_date = dt.date()
        except ValueError:
            pass
    if reference_date is None:
        reference_date = datetime.now(settings.BALI_TZ).date()

    date_result = date_extractor.extract_date(caption, reference_date)

    if date_result.confidence == "high" and date_result.date:
        # Date sure en Python : appel Claude MINIMAL, uniquement pour le titre
        try:
            titre = _extract_title_only(caption)
        except claude_client.ClaudeError as exc:
            logger.warning("Echec extraction titre minimal pour post %s: %s", post_url, exc)
            titre = ""
        date = date_result.date
        alerte = f"[PYTHON] {date_result.reason}"
    elif date_result.confidence == "high" and not date_result.date:
        # Confiant qu'il n'y a AUCUN signal temporel - zero appel Claude
        titre = ""
        date = ""
        alerte = "[PYTHON] aucun signal temporel detecte, probablement pas un evenement"
    else:
        # Cas ambigu : fallback sur l'extraction complete (comportement inchange, preserve la qualite)
        try:
            result = _extract_from_caption(caption, timestamp)
        except claude_client.ClaudeError as exc:
            logger.error("Echec extraction Claude pour post %s: %s", post_url, exc)
            return
        titre = result.get("titre", "")
        date = result.get("date", "")
        alerte = result.get("alerte", "")

    images = post.get("images", []) or []

    if not date and images:
        try:
            vision_result = gemini_client.extract_from_images(images, caption, timestamp)
        except gemini_client.GeminiError as exc:
            logger.error("Echec fallback vision pour post %s: %s", post_url, exc)
            vision_result = {}
        if vision_result:
            titre = vision_result.get("titre") or titre
            date = vision_result.get("date", "")
            alerte = f"[VISION FALLBACK GEMINI] {vision_result.get('alerte', '')}"

    _write_event(
        venue_name=account.venue_name,
        instagram_username=post.get("ownerUsername", ""),
        titre=titre,
        date=date,
        alerte=alerte,
        image_url=post.get("displayUrl", ""),
        caption_or_raw=caption,
        fallback_date_source=fallback_date,
    )
    dedup.mark_processed(post_url)
    method = "Python+titre-minimal" if date_result.confidence == "high" and date_result.date else (
        "Python-seul (sans date)" if date_result.confidence == "high" else "Claude complet (fallback)"
    )
    logger.info("Post traite: %s (%s, methode=%s)", post_url, "avec date" if date else "sans date", method)


def _stickers_text(story: dict) -> str:
    """Textes/liens presents dans les stickers de la story (utile pour billets, mentions)."""
    out: list[str] = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k in ("url", "link_title", "display_url", "text", "title", "username", "name") and isinstance(v, str):
                    if v and not v.startswith("https://scontent") and len(v) < 300:
                        out.append(v)
                else:
                    walk(v)
        elif isinstance(o, list):
            for i in o:
                walk(i)

    for key in ("story_link_stickers", "story_bloks_stickers", "story_hashtags", "story_locations", "reel_mentions"):
        walk(story.get(key))
    seen, uniq = set(), []
    for t in out:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return " | ".join(uniq)[:600]


def process_story(account: accounts.Account, story: dict) -> None:
    """Traite une story: dedup -> vision (toujours, pas de legende fiable) -> ecriture."""
    username = (story.get("user") or {}).get("username", "")
    pk = story.get("pk", "")
    story_url = f"https://www.instagram.com/stories/{username}/{pk}/"

    if not pk or dedup.already_processed(story_url):
        return

    image_candidates = [
        c.get("url") for c in (story.get("image_versions2") or {}).get("candidates", []) if c.get("url")
    ]
    if not image_candidates:
        return

    taken_at = story.get("taken_at")
    fallback_date = ""
    published_timestamp = ""
    if taken_at:
        try:
            dt = datetime.fromtimestamp(int(taken_at))
            fallback_date = dt.strftime("%Y-%m-%d")
            published_timestamp = dt.isoformat()
        except (ValueError, TypeError):
            pass

    video_url = ""
    for v in (story.get("video_versions") or []):
        if v.get("url"):
            video_url = v["url"]
            break
    stickers_text = _stickers_text(story)

    try:
        vision_result = gemini_client.extract_from_story(
            image_candidates[:1],
            video_url=video_url,
            stickers_text=stickers_text,
            venue_name=account.venue_name,
            published_timestamp=published_timestamp,
        )
    except gemini_client.GeminiError as exc:
        logger.error("Echec vision pour story %s: %s", story_url, exc)
        return

    # Rien d'exploitable (repost, ambiance, pub sans annonce) : on ne cree pas de ligne vide
    if not (vision_result.get("titre") or vision_result.get("alerte")):
        dedup.mark_processed(story_url)
        logger.info("Story sans evenement: %s", story_url)
        return

    # IMPORTANT: toujours utiliser l'image de couverture fixe (image_versions2), jamais l'URL
    # video - GoodBarber rejette les .mp4 comme thumbnail (silencieusement, garde l'ancienne image).
    # Instagram fournit toujours une image de couverture fixe avec le texte du flyer visible,
    # meme pour les stories video - inutile d'extraire une frame de la video nous-memes.
    media_url = image_candidates[0] if image_candidates else ""

    _write_event(
        venue_name=account.venue_name,
        instagram_username=username,
        titre=vision_result.get("titre", ""),
        date=vision_result.get("date", ""),
        alerte=f"[GEMINI VISION] {vision_result.get('alerte', '')}",
        image_url=media_url,
        caption_or_raw="",
        fallback_date_source=fallback_date,
    )
    dedup.mark_processed(story_url)
    logger.info("Story traitee: %s", story_url)


def process_account(account: accounts.Account) -> None:
    """Traite un compte complet: posts puis stories."""
    logger.info("Traitement du compte: %s (%s)", account.venue_name, account.instagram_url)

    posts = apify_client.scrape_posts(account.instagram_url)
    for post in posts:
        process_post(account, post)

    username = account.instagram_url.rstrip("/").split("/")[-1]
    stories = apify_client.scrape_stories(username)
    for story in stories:
        process_story(account, story)


def process_account_pinned(account: accounts.Account) -> None:
    """Passage hebdo : uniquement les posts EPINGLES (souvent anciens, donc rates
    par le filtre '2 days' du scrape quotidien). Pas de stories. Le dedup
    (Instagram_Items_Vus) evite de retraiter un post deja vu ; le Tri ecarte
    ensuite les events dont la date est passee."""
    logger.info("Passage epingles: %s (%s)", account.venue_name, account.instagram_url)
    posts = apify_client.scrape_posts(account.instagram_url, limit=4, newer_than=None)
    pinned = [p for p in posts if p.get("isPinned")]
    logger.info("%s: %d post(s) epingle(s) sur %d", account.venue_name, len(pinned), len(posts))
    for post in pinned:
        process_post(account, post)
