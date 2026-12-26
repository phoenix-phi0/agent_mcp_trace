def test_start(client):
    from py.install import TABLES
    from py.mount import entity_specs

    specs = entity_specs()
    assert client.get("/login").status_code == 200
    assert {table["name"] for table in TABLES} == set(specs)
    for name, spec in specs.items():
        guarded = any(c["name"] == "login_required" and "list" in c["operations"] for c in spec["components"])
        assert client.get("/api/" + name).status_code == (401 if guarded else 200)
