import os, sys, json
sys.path.insert(0, os.getcwd())
from src import publication_supabase as ps
e = ps._request("GET", "events", params=[("select", "id_event,id_venue,title,date_time,latitude,longitude,market,source_type,event_instagram_url,created_at"), ("id_event", "eq.54ba787b-a941-419e-b8a2-2cfe3864ebc1")]) or []
print("::notice::EVENT", json.dumps(e, ensure_ascii=False)[:500])
if e:
    v = ps._request("GET", "venues", params=[("select", "id_venue,name,instagram_url,market,latitude,longitude,client_type"), ("id_venue", f"eq.{e[0]['id_venue']}")]) or []
    print("::notice::VENUE", json.dumps(v, ensure_ascii=False)[:500])
# autres venues hors Bali
vs = ps._request("GET", "venues", params=[("select", "id_venue,name,instagram_url,market,latitude,longitude"), ("limit", "3000")]) or []
from src import geo_guard as g
bad = [x for x in vs if g.coords_outside_bali(x.get("latitude"), x.get("longitude"))]
print(f"::notice::venues={len(vs)} hors Bali (coordonnees)={len(bad)}")
for x in bad[:25]:
    print(f"::notice::VENUE-HB {x['id_venue']} | {x['name']} | {x['market']} | {x['latitude']},{x['longitude']} | {x['instagram_url']}")
