import os, sys
sys.path.insert(0, os.getcwd())
from src import publication_supabase as ps
for h, n, ctx in [("revolver.bali","Revolver Bali",""),("revolver.bali","Revolver Bali","Tonight at Revolver Canggu with DJ"),("revolver.bali","Revolver Bali","Seminyak party"),
                  ("hardrockcafebali","Hard Rock Cafe",""),("hardrockcafebali","Hard Rock Cafe","Live at the Airport stage")]:
    v, r = ps._find_venue(h, n, ctx)
    print(f"::notice::{h} | ctx={ctx!r} -> {(v or {}).get('name')} linked={(v or {}).get('linked_venue_id')} reason={r}")
rows = ps._request("GET", "venues", params={"select": ps.VENUE_COLUMNS, "instagram_url": "ilike.*instagram.com/revolver.bali*"})
for x in rows: print(f"::notice::ROW {x['name']} hidden={x.get('is_hidden')} linked={x.get('linked_venue_id')}")
