import os, sys, collections
sys.path.insert(0, os.getcwd())
from config import settings
from src import airtable_client as at
rows = at.search_records(settings.AIRTABLE_TABLE_EVENTS,
    formula=f"FIND('introuvable dans le back-office', {{{settings.FLD_ALERTE}}})", max_records=500)
c = collections.Counter((r["fields"].get(settings.FLD_VENUE_NAME), r["fields"].get(settings.FLD_INSTAGRAM)) for r in rows)
print(f"::notice::lignes en attente (venue introuvable) = {len(rows)}")
for (n, h), k in c.most_common(25):
    print(f"::notice::{k} x | {n} | {h}")
rows2 = at.search_records(settings.AIRTABLE_TABLE_EVENTS,
    formula=f"FIND('plusieurs venues correspondent', {{{settings.FLD_ALERTE}}})", max_records=100)
for r in rows2[:8]:
    print(f"::notice::AMBIGU | {r['fields'].get(settings.FLD_VENUE_NAME)} | {r['fields'].get(settings.FLD_INSTAGRAM)}")
