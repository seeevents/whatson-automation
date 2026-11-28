"""Compare Sonnet vs Haiku (lecture seule, aucune ecriture) sur les lignes 'A valider' du moment :
extraction (legende -> titre/date) et Tri (Valide/Ignore). Affiche aussi le modele reel renvoye par l'API."""
import os, sys, json
sys.path.insert(0, os.getcwd())
from datetime import datetime
from config import settings
from src import airtable_client as at, claude_client as cc, extraction, tri

# 0) modeles reellement servis
for m in (settings.CLAUDE_MODEL, settings.CLAUDE_SMALL_MODEL):
    r = cc.call_claude("Reponds {\"ok\":1}", "test", max_tokens=20, model=m)
    print(f"::notice::modele demande={m} -> servi={r.get('model')} usage={r.get('usage')}")

rows = at.search_records(settings.AIRTABLE_TABLE_EVENTS,
    formula=f"{{Statut}} = '{settings.STATUT_A_VALIDER}'", max_records=400)
posts = [r for r in rows if (r["fields"].get(settings.FLD_LEGENDE) or "").strip()][:40]
print(f"::notice::lignes A valider={len(rows)} dont avec legende={len(posts)}")
SON, HAI = settings.CLAUDE_MODEL, settings.CLAUDE_SMALL_MODEL
agree_date = agree_titre = n = 0
for r in posts:
    cap = r["fields"].get(settings.FLD_LEGENDE) or ""
    ts = datetime.now(settings.BALI_TZ).isoformat()
    try:
        a = extraction._extract_from_caption(cap, ts, model=SON)
        b = extraction._extract_from_caption(cap, ts, model=HAI)
    except Exception as exc:
        print(f"::notice::ERR extraction {str(exc)[:120]}"); continue
    n += 1
    agree_date += (a.get("date") or "") == (b.get("date") or "")
    agree_titre += (a.get("titre") or "").strip().lower() == (b.get("titre") or "").strip().lower()
    if (a.get("date") or "") != (b.get("date") or ""):
        print(f"::notice::DIFF date | sonnet={a.get('date')!r} haiku={b.get('date')!r} | {cap[:90]!r}")
print(f"::notice::EXTRACTION n={n} date identique={agree_date}/{n} titre identique={agree_titre}/{n}")

# Tri : seulement les lignes que Python ne tranche pas seul
agree = m = 0; diffs = []
for r in rows[:150]:
    ok, _, _ = tri._try_python_classification(r)
    if ok: continue
    msg = tri._build_user_message(r)
    try:
        ra = cc.extract_json_from_response(cc.call_claude(tri.SYSTEM_PROMPT, msg, max_tokens=512, model=SON))
        rb = cc.extract_json_from_response(cc.call_claude(tri.SYSTEM_PROMPT, msg, max_tokens=512, model=HAI))
    except Exception as exc:
        print(f"::notice::ERR tri {str(exc)[:120]}"); continue
    m += 1
    same = ra.get("status") == rb.get("status")
    agree += same
    if not same:
        diffs.append((ra.get("status"), rb.get("status"), (r["fields"].get(settings.FLD_TITRE) or "")[:60]))
    if m >= 60: break
print(f"::notice::TRI (lignes passant par Claude) n={m} statut identique={agree}/{m}")
for d in diffs[:8]:
    print(f"::notice::DIFF tri | sonnet={d[0]} haiku={d[1]} | {d[2]}")
