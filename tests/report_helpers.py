def queued_report(store, call_id):
    return store.db.execute("SELECT text FROM outbox WHERE call_id=?", (call_id,)).fetchone()[0]
