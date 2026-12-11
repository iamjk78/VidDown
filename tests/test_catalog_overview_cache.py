"""Přehled katalogu (GET /api/catalog) se drží v cache 2 s, ale po každém zápisu do katalogu musí být hned aktuální."""
from tests.test_catalog import client  # noqa: F401  (fixtura)
from tests.test_subscriptions import rt  # noqa: F401  (fixtura, kterou client potřebuje)


def test_overview_cache_is_dropped_after_write(client):
    c, s = client
    with s.db.conn() as cx:
        cx.execute("insert into catalog_sources(id,url,status,added_at,title,folder) values (1,'https://s.example/a','done',1,'A','A')")
        cx.execute("insert into catalog_sources(id,url,status,added_at,title,folder) values (2,'https://s.example/b','done',1,'B','B')")
    assert len(c.get("/api/catalog").json()["sources"]) == 2                       # naplní cache
    assert c.delete("/api/catalog/sources/1").status_code == 200
    assert [x["id"] for x in c.get("/api/catalog").json()["sources"]] == [2]       # bez invalidace by vrátilo 2 zdroje
    assert c.get("/api/catalog").json()["details"]["paused"] is False
    assert c.post("/api/catalog/pause", json={"paused": True}).status_code == 200
    assert c.get("/api/catalog").json()["details"]["paused"] is True               # po pauze hned vidět
