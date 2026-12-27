"""Routes, through the real app."""
import logging

import pytest
from fastapi.testclient import TestClient

from app import auth
from app.logsetup import _HealthcheckFilter
from app.metadata import record_download
from app.models import Work


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    for key, value in {
        "DOWNLOADS_DIR": tmp_path / "dl", "CONFIG_DIR": tmp_path / "cfg", "FLAT_DOWNLOADS": "true",
        "ADMIN_PASSWORD": "testtest1", "AO3_BASE_URL": "http://127.0.0.1:9", "MAX_RETRIES": "0",
    }.items():
        monkeypatch.setenv(key, str(value))
    from app import main
    guard = next(m for m in main.app.user_middleware if m.cls is auth.AuthMiddleware)
    monkeypatch.setitem(guard.kwargs, "db_path", tmp_path / "cfg" / "app.db")
    main.app.middleware_stack = None
    auth._failures.clear()
    with TestClient(main.app) as client:
        client.cfg, client.dl = tmp_path / "cfg", tmp_path / "dl"
        yield client


def login(client, username="admin", password="testtest1"):
    return client.post("/login", data={"username": username, "password": password}, follow_redirects=False)


def test_unknown_user_costs_a_password_check_too(app_client, monkeypatch, caplog):
    checks = []
    real = auth.bcrypt.checkpw
    monkeypatch.setattr(auth.bcrypt, "checkpw", lambda *a: checks.append(1) or real(*a))
    monkeypatch.setattr(logging.getLogger("ficfetch"), "propagate", True)
    assert login(app_client, "hunter2secret").status_code == 401
    assert login(app_client, "admin", "wrong-password").status_code == 401
    assert login(app_client, "nobody", "nul\0byte").status_code == 401
    assert len(checks) == 3
    assert "hunter2secret" not in caplog.text and "wrong-password" not in caplog.text
    assert "Failed login for account 'admin'" in caplog.text
    assert login(app_client).status_code == 303


def test_library_lists_each_format_and_survives_a_vanishing_file(app_client, monkeypatch):
    login(app_client)
    work = Work(work_id="1", title="T")
    for fmt in ("epub", "pdf"):
        record_download(app_client.cfg, work, f"T.{fmt}", fmt)
    (app_client.dl / "T.pdf").write_bytes(b"%PDF-")
    (app_client.dl / "gone.epub").symlink_to("nowhere")  # listed, but can't be examined
    files = app_client.get("/api/downloads").json()["categories"][0]["files"]
    assert [(f["filename"], f["present"], f["entry"]["format"]) for f in files] == [
        ("T.epub", False, "epub"), ("T.pdf", True, "pdf"),
    ]
    assert app_client.delete("/api/downloads/_root/T.pdf").json()["metadata_removed"]
    files = app_client.get("/api/downloads").json()["categories"][0]["files"]
    assert [f["filename"] for f in files] == ["T.epub"]


def test_only_owner_or_admin_changes_the_queue(app_client):
    from app import db, main
    login(app_client)
    settings = main.app.state.settings
    for name in ("one", "two"):
        db.create_user(settings.db_path, name, now="2026", password_hash=auth.hash_password("password1"))
    login(app_client, "one", "password1")
    body = {"works": [{"work_id": str(n), "title": "T"} for n in (1, 2, 3)], "category": "c"}
    assert app_client.post("/api/download", json=body).json() == {"queued": 3}
    items = app_client.get("/api/queue").json()["items"]
    first, batch = items[0]["item_id"], items[0]["batch_id"]
    login(app_client, "two", "password1")
    assert len(app_client.get("/api/queue").json()["items"]) == 3
    assert app_client.post(f"/api/queue/{first}/remove").status_code == 403
    assert app_client.post(f"/api/queue/{first}/retry").status_code == 403
    assert app_client.post(f"/api/queue/batch/{batch}/remove").json() == {"removed": 0}
    login(app_client)
    assert app_client.post(f"/api/queue/{first}/remove").json() == {"removed": 1}
    assert app_client.post(f"/api/queue/{first}/remove").status_code == 404
    assert app_client.post("/api/queue/retry-failed").json() == {"queued": 0}
    assert app_client.post("/api/queue/clear").json() == {"removed": 0}
    body["works"][0]["work_id"] = "../../etc"
    assert app_client.post("/api/download", json=body).status_code == 422


def test_healthcheck_filter():
    def record(path, status):
        return logging.LogRecord("a", 20, "", 0, '%s - "%s %s HTTP/%s" %d', ("c", "GET", path, "1.1", status), None)

    f = _HealthcheckFilter()
    assert not f.filter(record("/healthz", 200))
    assert f.filter(record("/healthz", 500)) and f.filter(record("/", 200))
