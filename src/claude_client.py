"""
Connecteur API Anthropic - remplace les appels HTTP bruts vers
api.anthropic.com que Make faisait via http:ActionSendData.

Supporte optionnellement mcp_servers (ex: GoodBarber) pour les cas
où Claude doit agir directement sur un outil externe (Publication),
et un mode simple texte->JSON pour les cas de classification (Tri).
"""
from __future__ import annotations

import json
import logging
import re
import time
import atexit
import contextvars
from collections import defaultdict
from typing import Any

import requests

from config.settings import ANTHROPIC_API_KEY, CLAUDE_MODEL, CLAUDE_SMALL_MODEL

logger = logging.getLogger("whatson.claude")

API_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
MAX_RETRIES = 3


SMALL_MODEL = CLAUDE_SMALL_MODEL  # a passer en model=... pour les petites taches


_ctx: contextvars.ContextVar[tuple[str, str]] = contextvars.ContextVar("claude_ctx", default=("?", ""))
_totals: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0, 0, 0])


def set_context(step: str, item: str = "") -> None:
    """Etiquette les appels suivants (etape + identifiant du post/ligne) pour le suivi des couts."""
    _ctx.set((step, item))


def _record_usage(resp_json: dict[str, Any], requested_model: str) -> None:
    u = resp_json.get("usage") or {}
    step, item = _ctx.get()
    model = resp_json.get("model") or requested_model
    i, o = u.get("input_tokens", 0), u.get("output_tokens", 0)
    cr, cw = u.get("cache_read_input_tokens", 0), u.get("cache_creation_input_tokens", 0)
    logger.info("CLAUDE_USAGE step=%s model=%s in=%s out=%s cache_read=%s cache_write=%s item=%s",
                step, model, i, o, cr, cw, item[:120])
    t = _totals[(step, model)]
    t[0] += 1; t[1] += i; t[2] += o; t[3] += cr; t[4] += cw


@atexit.register
def log_usage_summary() -> None:
    for (step, model), t in sorted(_totals.items()):
        logger.info("CLAUDE_SUMMARY step=%s model=%s appels=%d in=%d out=%d cache_read=%d cache_write=%d",
                    step, model, *t)


class ClaudeError(Exception):
    """Erreur lors d'un appel à l'API Anthropic."""


def call_claude(
    system_prompt: str,
    user_message: str,
    max_tokens: int = 2048,
    mcp_servers: list[dict[str, Any]] | None = None,
    mcp_beta: bool = False,
    model: str | None = None,
) -> dict[str, Any]:
    """
    Appelle l'API Messages d'Anthropic. Retourne la réponse JSON brute
    (le champ `content` contient la liste des blocs de réponse).
    """
    if not ANTHROPIC_API_KEY:
        raise ClaudeError("ANTHROPIC_API_KEY manquant dans l'environnement.")

    headers = {
        "x-api-key": ANTHROPIC_API_KEY,
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }
    if mcp_servers or mcp_beta:
        headers["anthropic-beta"] = "mcp-client-2025-04-04"

    body: dict[str, Any] = {
        "model": model or CLAUDE_MODEL,
        "max_tokens": max_tokens,
        "system": [{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": user_message}],
    }
    if mcp_servers:
        body["mcp_servers"] = mcp_servers

    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.post(API_URL, headers=headers, json=body, timeout=300)
            if resp.status_code == 429:
                wait = 5 * attempt
                logger.warning("Anthropic rate-limit (429), retry dans %ss", wait)
                time.sleep(wait)
                continue
            if resp.status_code == 400 and "credit balance" in resp.text.lower():
                raise ClaudeError(
                    "Crédit API Anthropic insuffisant - recharger sur console.anthropic.com/settings/billing"
                )
            if not resp.ok:
                # Capture le corps de la réponse pour un diagnostic précis (Anthropic renvoie
                # un message d'erreur JSON détaillé, perdu si on se contente de raise_for_status).
                raise ClaudeError(f"{resp.status_code} {resp.reason}: {resp.text[:1000]}")
            data = resp.json()
            try:
                _record_usage(data, body['model'])
            except Exception:  # noqa: BLE001 - le suivi ne doit jamais casser un appel
                pass
            return data
        except requests.RequestException as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                time.sleep(3 * attempt)
    raise ClaudeError(f"Echec après {MAX_RETRIES} tentatives: {last_error}") from last_error


def extract_json_from_response(response: dict[str, Any]) -> dict[str, Any]:
    """
    Extrait le premier objet JSON valide trouvé dans les blocs texte de la
    réponse (équivalent de la formule Make
    `substring(text; indexOf(text; "{"))` mais plus robuste : cherche la
    dernière accolade fermante correspondante plutôt que de couper au
    premier "{" seul, qui casse si le JSON contient des objets imbriqués.
    """
    text_blocks = [b.get("text", "") for b in response.get("content", []) if b.get("type") == "text"]
    full_text = "".join(text_blocks)

    start = full_text.find("{")
    if start == -1:
        raise ClaudeError(f"Aucun JSON trouvé dans la réponse: {full_text[:200]!r}")

    # Recherche de l'accolade fermante correspondante (comptage de profondeur)
    depth = 0
    for i, char in enumerate(full_text[start:], start=start):
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                candidate = full_text[start : i + 1]
                try:
                    return json.loads(candidate)
                except json.JSONDecodeError as exc:
                    raise ClaudeError(f"JSON invalide extrait: {candidate[:300]!r}") from exc

    raise ClaudeError(f"JSON non terminé dans la réponse: {full_text[:200]!r}")
