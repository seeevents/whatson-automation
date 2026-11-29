"""Garde-fous geographiques : un event hors de Bali ne doit jamais etre publie.
- coordonnees de la venue hors de la zone Bali (Jakarta, etc.)
- lieu hors Bali cite dans le texte (Jakarta/Djakarta, DWP, Surabaya...) sans aucun repere Bali."""
from __future__ import annotations

import re

# Zone couverte : Bali + Nusa Penida/Lembongan/Ceningan + Lombok + iles Gili (lat, lng)
BALI_LAT = (-9.10, -8.00)
BALI_LNG = (114.40, 116.90)

# Volontairement etroit : un lieu hors Bali doit etre cite COMME LIEU de l'event (in/at/@ ...) ou etre un
# festival/lieu connu hors Bali. "DJ from Jakarta", "London Hutchins" ou "Bangkok" seuls ne rejettent rien.
NON_BALI_STRONG = [
    r"\b(in|at|@)\s+d?jakarta\b", r"\bdjakarta\s+warehouse\b", r"\bdwp\s?\d{0,2}\b", r"\bwarehouse\s+project\b",
    r"\bjiexpo\b", r"\bkemayoran\b",
    r"\b(in|at|@)\s+(surabaya|bandung|jogja|yogyakarta|medan|makassar|sumba|flores)\b",
]
BALI_MARKERS = (
    r"\bbali\b", r"\bcanggu\b", r"\bseminyak\b", r"\bubud\b", r"\buluwatu\b", r"\bkuta\b", r"\blegian\b",
    r"\bsanur\b", r"\bjimbaran\b", r"\bnusa\s+(dua|penida|lembongan|ceningan)\b", r"\bpererenan\b",
    r"\bberawa\b", r"\bbatu\s+bolong\b", r"\becho\s+beach\b", r"\bumalas\b", r"\bpetitenget\b",
    r"\bdenpasar\b", r"\bungasan\b", r"\bbingin\b", r"\bpadang\s+padang\b", r"\btabanan\b",
    r"\bkerobokan\b", r"\bmunggu\b", r"\bcemagi\b", r"\bseseh\b", r"\blovina\b", r"\bamed\b",
    r"\bgili\b", r"\blombok\b", r"\bsenggigi\b", r"\bmandalika\b", r"\bkuta\s+lombok\b",
)
_STRONG = re.compile("|".join(NON_BALI_STRONG), re.I)
_BALI = re.compile("|".join(BALI_MARKERS), re.I)


def coords_outside_bali(lat, lng) -> bool:
    """True si des coordonnees valides tombent hors de la zone Bali. Coordonnees absentes -> False."""
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        return False
    return not (BALI_LAT[0] <= lat <= BALI_LAT[1] and BALI_LNG[0] <= lng <= BALI_LNG[1])


def text_outside_bali(text: str) -> str | None:
    """Renvoie le lieu hors Bali cite si le texte en nomme un ET ne contient aucun repere Bali
    (un lieu de Bali qui cite un DJ 'from Jakarta' n'est donc pas rejete). Sinon None."""
    if not text:
        return None
    m = _STRONG.search(text)
    if m and not _BALI.search(text):
        return m.group(0)
    return None
