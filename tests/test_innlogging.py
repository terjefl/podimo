"""The saved token is used until Podimo rejects it; only then is there a new login."""

import json
from types import SimpleNamespace

import pytest

from podimo import main
from podimo.client import MAX_LOGINS, PodimoClient, Unauthorized
from podimo.config import Config
from podimo.utils import token_key

EMAIL, PASSWORD = "a@b.c", "pw"


def error(message, code):
    return {"data": None, "errors": [{"message": message, "extensions": {"exception": {"code": code}}}]}


REJECTED = error("Invalid authentication token", "unauthorized")
EPISODES = {"data": {"episodes": [], "podcast": {}}}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def config(tmp_path):
    return SimpleNamespace(
        yield_dir=str(tmp_path),
        auth=SimpleNamespace(email=EMAIL, password=PASSWORD, region="no", locale="no-NO"),
    )


@pytest.fixture
def podimo(monkeypatch):
    """A fake Podimo that accepts the tokens in ``valid`` and hands out "new" on login."""
    server = SimpleNamespace(valid={"new"}, login={"data": {"tokenWithCredentials": {"token": "new"}}}, calls=[])

    def post(url, headers, json, timeout):
        if "tokenWithCredentials" in json["query"]:
            server.calls.append("login")
            assert "authorization" not in headers
            body = server.login
        else:
            server.calls.append(headers.get("authorization"))
            body = EPISODES if headers.get("authorization") in server.valid else REJECTED
        return SimpleNamespace(status_code=200, json=lambda: body)

    monkeypatch.setattr(main.cloudscraper, "create_scraper", lambda: SimpleNamespace(post=post))
    return server


def token_file(config, content=None):
    path = main._token_path(config, token_key(EMAIL, PASSWORD))
    if content is not None:
        path.parent.mkdir(parents=True)
        path.write_text(content)
    return path


@pytest.mark.anyio
async def test_saved_token_is_used_however_old_it_is(config, podimo):
    podimo.valid = {"old"}
    token_file(config, json.dumps({"token": "old", "expires": 1}))  # file format before this change
    async with main.get_podimo_client(config) as client:
        await client.getPodcasts("p")
    assert podimo.calls == ["old"]


@pytest.mark.anyio
async def test_rejected_token_gives_one_login_and_a_retry(config, podimo):
    path = token_file(config, json.dumps({"token": "old"}))
    async with main.get_podimo_client(config) as client:
        await client.getPodcasts("p")
        await client.getPodcasts("q")
    assert podimo.calls == ["old", "login", "new", "new"]
    assert json.loads(path.read_text()) == {"token": "new"}


@pytest.mark.anyio
@pytest.mark.parametrize("content", [None, "not json", "[]"])
async def test_no_usable_token_logs_in_first(config, podimo, content):
    path = token_file(config, content)
    async with main.get_podimo_client(config) as client:
        await client.getPodcasts("p")
    assert podimo.calls == ["login", "new"]
    assert json.loads(path.read_text()) == {"token": "new"}


@pytest.mark.anyio
async def test_logins_are_limited_and_failed_login_keeps_the_saved_token(config, podimo):
    podimo.login = error("Wrong password", "unauthorized")
    path = token_file(config, json.dumps({"token": "old"}))
    async with main.get_podimo_client(config) as client:
        for _ in range(5):
            with pytest.raises(Unauthorized):
                await client.getPodcasts("p")
    assert podimo.calls.count("login") == MAX_LOGINS
    assert json.loads(path.read_text()) == {"token": "old"}


@pytest.mark.anyio
async def test_other_errors_do_not_cause_a_login(config, podimo, monkeypatch):
    monkeypatch.setitem(REJECTED["errors"][0]["extensions"]["exception"], "code", "internal")
    token_file(config, json.dumps({"token": "old"}))
    async with main.get_podimo_client(config) as client:
        with pytest.raises(RuntimeError, match="Invalid authentication token"):
            await client.getPodcasts("p")
    assert podimo.calls == ["old"]


@pytest.mark.parametrize(
    "errors, expected",
    [
        (None, ""),
        ("x", ""),
        ([{"code": 1}, None], ""),
        ([{"message": "No\n user a@b.c"}, {"message": "b"}, {"message": "b"}], " (No user <email>; b)"),
    ],
)
def test_error_summary(errors, expected):
    assert PodimoClient(EMAIL, PASSWORD, "no", "no-NO").errorSummary(errors) == expected


def test_config_with_the_removed_token_cache_time_still_loads():
    config = Config.from_yaml(
        "host: http://h\nauth: {email: a@b.c, password: pw}\npodcasts:\n  alpha: {podcast_id: a}\n"
        "api: {token_cache_time: 432000, inter_podcast_delay: 7}\n"
    )
    assert config.api.inter_podcast_delay == 7
