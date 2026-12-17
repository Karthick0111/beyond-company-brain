"""Embed any passages that are missing a vector: `python -m app.reindex`.
Needed only if you want it done before the app's own background backfill gets to it."""
from . import db, knowledge

if __name__ == "__main__":
    conn = db.connect()
    db.init(conn)
    print("embedded", knowledge.backfill(conn), "passages;", knowledge.index_status(conn))
