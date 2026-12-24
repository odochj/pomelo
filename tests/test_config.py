"""A bad database URL stops start-up without logging the password in it."""

import traceback

import pytest
from fastapi.testclient import TestClient

from pomelo.app import app

BAD_URLS = [
    "postgres://pomelo:hunter2@localhost/home",
    "postgresql://pomelo:hunter2 x@localhost/home",
    "postgresql://pomelo:hunter2%zz@localhost/home",
    "postgresql://pomelo:hunter2/x@localhost/home",
    "postgresql://pomelo:x/hunter2@localhost/home",
    "postgresql://pomelo:x@localhost/home?hunter2",
    "postgresql://pomelo:12/hunter2@localhost/home",
    "postgresql://pomelo:x@hunter2@localhost/home",
]


def start_up_error(monkeypatch, tmp_path) -> str:
    monkeypatch.chdir(tmp_path)  # no .env
    with pytest.raises(Exception) as error, TestClient(app):
        pass
    return "".join(traceback.format_exception(error.value))


@pytest.mark.parametrize("url", BAD_URLS)
def test_a_bad_url_is_not_repeated(monkeypatch, tmp_path, url):
    monkeypatch.setenv("POMELO_POSTGRES_URL", url)

    error = start_up_error(monkeypatch, tmp_path)

    assert "POMELO_POSTGRES_URL" in error
    assert "hunter2" not in error


def test_a_missing_url_is_named(monkeypatch, tmp_path):
    monkeypatch.delenv("POMELO_POSTGRES_URL", raising=False)

    assert "POMELO_POSTGRES_URL" in start_up_error(monkeypatch, tmp_path)
