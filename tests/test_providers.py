import json
from pathlib import Path

import httpx
import pytest
from conftest import FakeGmail, message
from test_integrations import response as jev_response
from test_openai import decision_response

from better_email import cli
from better_email.domain import AppError, Policy
from better_email.engine import learn
from better_email.local import Secrets
from better_email.store import Store


@pytest.fixture
def calls(monkeypatch):
    requests = []

    def send(client, request, **kwargs):
        requests.append(request)
        if request.url.host == "api.openai.com":
            return httpx.Response(200, json=decision_response())
        assert request.url.host == "api.typesafe.ai"
        return httpx.Response(200, json=jev_response())

    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setenv("BETTER_EMAIL_SECRETS_BACKEND", "file")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    return requests


def test_provider_switch_resets_model_only(tmp_path):
    example = cli.read_policy(Path("config.example.toml"))
    assert (example.provider, example.model) == ("openai", "gpt-6-luna")
    path = tmp_path / "profile.toml"
    path.write_text('provider = "openai"')
    legacy = {"model": "jev-1.13.0", "min_probability": 0.99}
    switched = cli.read_policy(path, legacy)
    assert switched.model == "gpt-6-luna"
    assert switched.min_probability == 0.99
    path.write_text('provider = "jev"')
    assert cli.read_policy(path, switched.data()).model == "jev-latest"
    assert cli.read_policy(path, legacy).model == "jev-1.13.0"
    path.write_text('provider = "openai"\nmodel = "jev-latest"')
    with pytest.raises(AppError, match="model"):
        cli.read_policy(path)
    path.write_text('provider = "unknown"')
    with pytest.raises(AppError, match="provider"):
        cli.read_policy(path)


def test_auth_and_synthetic_probe_isolate_keys_and_profile(tmp_path, monkeypatch, capsys, calls):
    args = ["--data-dir", str(tmp_path)]
    config = tmp_path / "profile.toml"
    config.write_text(
        'provider = "openai"\npreferences = "SECRET"\n[profile]\nfull_name = "SECRET"\n'
        '[[rules]]\nsender = "offers@example.com"\nsubject_contains = "oferta"\ncategory = "spam"'
    )
    probe = [*args, "--config", str(config), "probe"]
    monkeypatch.setenv("TYPESAFE_API_KEY", "SECRET_JEV")
    assert cli.main(probe) == 1
    assert "auth openai" in capsys.readouterr().err
    assert not calls
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "SECRET_OPENAI")
    assert cli.main([*args, "auth", "openai"]) == 0
    assert Secrets(tmp_path).get("openai") == "SECRET_OPENAI"
    assert cli.main(probe) == 0
    assert calls[0].headers["Authorization"] == "Bearer SECRET_OPENAI"
    monkeypatch.setenv("OPENAI_API_KEY", "SECRET_ENV")
    assert cli.main(probe) == 0
    assert calls[1].headers["Authorization"] == "Bearer SECRET_ENV"
    for request in calls:
        assert request.url.host == "api.openai.com"
        assert b"SECRET" not in request.content
        state = json.loads(request.content)["input"][0]["content"][0]["data"]
        assert set(state["email"]) == {"sender", "subject"}
        assert state["examples"] == []
    output = capsys.readouterr()
    assert "SECRET" not in output.out + output.err


def test_unchanged_legacy_policy_keeps_cached_version_on_relearn(store):
    policy = Policy(body_words=0)
    _, legacy = learn(store, policy)
    legacy["format"] = 2
    del legacy["policy"]["provider"]
    legacy["questions"]["category"]["type"] = "choice"
    legacy["questions"]["sufficient_evidence"]["type"] = "noul"
    old_id = store.save_version(legacy)
    store.set_meta("active_version", old_id)
    assert learn(store, policy, activate=True) == (old_id, legacy)
    assert store.get_meta("active_version") == old_id
    assert learn(store, Policy(body_words=0, preferences="New policy"))[0] != old_id
    assert learn(store, Policy(body_words=0, provider="openai"))[0] != old_id


def test_preview_switch_and_legacy_rollback(tmp_path, monkeypatch, capsys, calls):
    gmail = FakeGmail([message()])
    gmail.close = lambda: None
    monkeypatch.setattr(cli, "Gmail", lambda creds, save: gmail)
    monkeypatch.setattr(cli, "credentials_from_json", lambda data: None)
    Secrets(tmp_path).set_many({"gmail": "fake", "openai": "openai-key", "jev": "jev-key"})
    args = ["--data-dir", str(tmp_path)]
    store = Store(tmp_path / "state.sqlite3")
    _, old = learn(store, Policy(body_words=0))
    old["format"] = 2
    del old["policy"]["provider"]
    old["questions"]["category"]["type"] = "choice"
    old["questions"]["category"]["instructions"] = "Historical instructions"
    old["questions"]["sufficient_evidence"]["type"] = "noul"
    old_id = store.save_version(old)
    store.set_meta("active_version", old_id)
    store.close()
    assert cli.main([*args, "preview"]) == 0
    assert json.loads(calls[0].content)["questions"] == old["questions"]
    config = tmp_path / "profile.toml"
    config.write_text('provider = "openai"')
    configured = [*args, "--config", str(config)]
    assert cli.main([*configured, "preview", "--reclassify"]) == 1
    assert len(calls) == 1
    assert cli.main([*configured, "learn", "--activate"]) == 0
    assert cli.main([*args, "preview", "--reclassify"]) == 0
    assert cli.main([*args, "preview", "--reclassify"]) == 0
    assert len(calls) == 2
    assert "OpenAI" in capsys.readouterr().err
    assert cli.main([*args, "versions"]) == 0
    versions = json.loads(capsys.readouterr().out)
    assert versions["active"] != old_id
    assert {v["provider"] for v in versions["versions"]} == {"openai", "jev"}
    assert cli.main([*args, "activate", old_id]) == 0
    assert cli.main([*args, "preview", "--reclassify"]) == 0
    assert [r.url.host for r in calls] == ["api.typesafe.ai", "api.openai.com", "api.typesafe.ai"]
    assert not gmail.mutations


def test_compare_resolves_each_versions_provider_before_sending(tmp_path, calls, capsys):
    store = Store(tmp_path / "state.sqlite3")
    baseline, _ = learn(store, Policy(body_words=0))
    _, snapshot = learn(store, Policy(provider="openai"))
    snapshot["holdout"] = [
        dict(message().content(), message_id="a", thread_id="a", category="spam", body_excerpt="Hi")
    ]
    candidate = store.save_version(snapshot)
    store.close()
    args = ["--data-dir", str(tmp_path), "evaluate", "--version", candidate, "--compare", baseline]
    vault = Secrets(tmp_path)
    vault.set("openai", "openai-key")
    assert cli.main(args) == 1
    assert not calls
    vault.set("jev", "jev-key")
    assert cli.main(args) == 0
    versions = json.loads(capsys.readouterr().out)["versions"]
    assert versions[candidate]["provider"] == "openai"
    assert versions[baseline]["provider"] == "jev"
    assert versions[candidate]["metrics"]["input_tokens"] == 410
    assert versions[baseline]["metrics"]["input_tokens"] == 300
    openai, jev = calls
    assert openai.headers["Authorization"] == "Bearer openai-key"
    assert jev.headers["Authorization"] == "Bearer jev-key"
    assert (
        json.loads(openai.content)["input"][0]["content"][0]["data"]["email"]["body_excerpt"]
        == "Hi"
    )
    assert "body_excerpt" not in json.loads(jev.content)["state"]["email"]
