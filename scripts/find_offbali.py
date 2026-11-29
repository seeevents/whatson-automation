"""Lecture seule : events 'scraped' recents de la V2 dont les coordonnees sont hors de Bali, ou dont le titre ressemble a une phrase."""
import os, sys
sys.path.insert(0, os.getcwd())
from src import publication_supabase as ps, geo_guard as g
ev = ps._request("GET", "events", params=[("select", "id_event,title,date_time,latitude,longitude,source_type,description,created_at"),
        ("source_type", "eq.scraped"), ("order", "created_at.desc"), ("limit", "1500")]) or []
bad = [e for e in ev if g.coords_outside_bali(e.get("latitude"), e.get("longitude"))]
print(f"::notice::scraped recents={len(ev)} hors Bali (coordonnees)={len(bad)}")
for e in bad[:20]:
    print(f"::notice::HORS-BALI {e['id_event']} | {e['title'][:70]} | {e['date_time'][:10]} | {e['latitude']},{e['longitude']} | cree {e['created_at'][:10]}")
txt = [e for e in ev if g.text_outside_bali(f"{e.get('title','')}\n{e.get('description') or ''}")]
print(f"::notice::texte hors Bali (titre/description)={len(txt)}")
for e in txt[:20]:
    print(f"::notice::TEXTE {e['id_event']} | {e['title'][:70]} | {e['date_time'][:10]}")
long = [e for e in ev if len((e.get('title') or '').split()) > 9 or (e.get('title') or '').endswith(('...', '…'))]
print(f"::notice::titres suspects (phrases)={len(long)}")
for e in long[:15]:
    print(f"::notice::TITRE {e['id_event']} | {e['title'][:100]} | {e['date_time'][:10]}")
