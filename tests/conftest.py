from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import cli
from app.config import Settings
from app.db import make_engine, make_session_factory
from app.main import create_app

PASSWORD = "sostos-kodikos-123"


@pytest.fixture
def settings(tmp_path, monkeypatch) -> Settings:
    monkeypatch.setenv("TEACHOS_DATA_DIR", str(tmp_path / "data"))
    return Settings(data_dir=tmp_path / "data")


@pytest.fixture
def initialized(settings) -> Settings:
    assert cli.main(["init", "--username", "kostas", "--password", PASSWORD]) == 0
    return settings


@pytest.fixture
def factory(initialized):
    engine = make_engine(initialized.db_path)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def client(initialized):
    app = create_app(initialized, start_scheduler=False)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def logged_in(client):
    r = client.post("/login", data={"username": "kostas", "password": PASSWORD},
                    follow_redirects=False)
    assert r.status_code == 303
    return client
