"""Login failures: fall back to the previous token, and show Podimo's own error message."""

import json
from types import SimpleNamespace

import pytest

from podimo import main
from podimo.client import PodimoClient
from podimo.utils import token_key

EMAIL, PASSWORD = "a@b.c", "pw"
GUEST_DISABLED = {"data": None, "errors": [{"message": "Guest sign-in is disabled"}]}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def config(tmp_path):
    return SimpleNamespace(
        yield_dir=str(tmp_path),
        auth=SimpleNamespace(email=EMAIL, password=PASSWORD, region="no", locale="no-NO"),
        api=SimpleNamespace(token_cache_time=100),
    )


def fake_scraper(monkeypatch, body):
    calls = []

    def post(*args, **kwargs):
        calls.append(kwargs["json"]["query"])
        return SimpleNamespace(status_code=200, json=lambda: body)

    monkeypatch.setattr(main.cloudscraper, "create_scraper", lambda: SimpleNamespace(post=post))
    return calls


def cache_token(config, expires):
    path = main._token_path(config, token_key(EMAIL, PASSWORD))
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"token": "old", "expires": expires}))
    return path


@pytest.mark.anyio
async def test_failed_login_falls_back_to_expired_token(config, monkeypatch, capsys):
    calls = fake_scraper(monkeypatch, GUEST_DISABLED)
    path = cache_token(config, expires=1)
    before = path.read_text()
    async with main.get_podimo_client(config) as client:
        assert client.token == "old"
    assert len(calls) == 1 and "Guest sign-in is disabled" in capsys.readouterr().out
    assert path.read_text() == before  # still expired, so the next run tries to log in again


@pytest.mark.anyio
async def test_failed_login_without_token_raises_with_podimos_message(config, monkeypatch):
    fake_scraper(monkeypatch, GUEST_DISABLED)
    with pytest.raises(RuntimeError, match="Guest sign-in is disabled"):
        async with main.get_podimo_client(config):
            pass


@pytest.mark.anyio
async def test_successful_login_replaces_expired_token(config, monkeypatch):
    async def login(self):
        self.token = "new"

    monkeypatch.setattr(PodimoClient, "podimoLogin", login)
    path = cache_token(config, expires=1)
    async with main.get_podimo_client(config) as client:
        assert client.token == "new"
    assert json.loads(path.read_text())["token"] == "new"


@pytest.mark.parametrize(
    "errors, expected",
    [
        (None, ""),
        ("x", ""),
        ([{"code": 1}, None], ""),
        ([{"message": "No\n user a@b.c"}, {"message": "b"}], " (No user <email>; b)"),
    ],
)
def test_error_summary(errors, expected):
    assert PodimoClient(EMAIL, PASSWORD, "no", "no-NO").errorSummary(errors) == expected
