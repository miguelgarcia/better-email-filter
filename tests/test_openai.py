import json
from dataclasses import replace

import httpx
import pytest
from conftest import FakeGmail, message

from better_email.domain import CATEGORIES, AppError, Policy, RemoteError
from better_email.engine import Engine, learn
from better_email.evaluation import evaluate
from better_email.openai import OpenAI


def decision_response():
    return {
        "model": "gpt-6-luna",
        "answers": [
            {
                "type": "choice",
                "name": "category",
                "choice": "spam",
                "confidence": 0.9,
                "probabilities": [
                    {"value": "spam", "probability": 0.95},
                    {"value": "important", "probability": 0.02},
                    {"value": "ignore", "probability": 0.03},
                ],
            },
            {"type": "predicate", "name": "sufficient_evidence", "probability": 0.6},
        ],
        "usage": {"input_tokens": 410, "output_tokens": 10, "total_tokens": 420},
    }


@pytest.mark.parametrize("words", [0, 2])
def test_decisions_http_contract_and_privacy(store, words):
    policy = Policy(
        provider="openai",
        body_words=words,
        preferences="Prioritize phone bills.",
        profile={"full_name": "Alex Taylor"},
        evidence_gate=True,
    )
    _, snapshot = learn(store, policy)
    email = replace(message("SECRET_ID"), body_excerpt="Hola Alex SECRET", body_status="available")
    snapshot["train"] = [
        {
            "message_id": "SECRET_EXAMPLE",
            "thread_id": "SECRET_THREAD",
            "sender": email.sender,
            "subject": "Oferta",
            "category": "spam",
            "body_excerpt": "Other excerpt SECRET",
            "body_status": "available",
            "language": "SECRET_LANGUAGE",
            "snippet": "SECRET_SNIPPET",
        }
    ]

    def handler(request):
        assert request.method == "POST"
        assert str(request.url) == "https://api.openai.com/v1/decisions"
        assert request.headers["Authorization"] == "Bearer synthetic-key"
        assert b"SECRET" not in request.content
        payload = json.loads(request.content)
        assert set(payload) == {"model", "input", "questions"}
        assert payload["model"] == "gpt-6-luna"
        (user,) = payload["input"]
        assert user["role"] == "user"
        (part,) = user["content"]
        assert part["type"] == "input_json"
        state = part["data"]
        assert state["email"] == email.content(words)
        assert state["profile"] == policy.profile
        (example,) = state["examples"]
        assert set(example) == {*email.content(words), "category"}
        assert example["category"] == "spam"
        if words:
            assert example["body_excerpt"] == "Other excerpt"
            assert example["body_truncated"]
        category, evidence = payload["questions"]
        assert (category["name"], category["type"]) == ("category", "choice")
        assert [c["value"] for c in category["choices"]] == list(CATEGORIES)
        assert all(c["description"] for c in category["choices"])
        assert (evidence["name"], evidence["type"]) == ("sufficient_evidence", "predicate")
        assert all(policy.preferences in q["instructions"] for q in [category, evidence])
        raw = decision_response()
        raw["answers"].reverse()  # Match by name, independent of order.
        return httpx.Response(200, json=raw)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        result = OpenAI("synthetic-key", http).classify(email, snapshot)
    assert result.category == "spam"
    assert result.model == "gpt-6-luna"
    assert result.probabilities == {"spam": 0.95, "important": 0.02, "ignore": 0.03}
    assert (result.confidence, result.evidence) == (0.9, 0.6)
    assert result.review_reasons == ["insufficient_evidence"]
    assert (result.input_tokens, result.output_tokens) == (410, 10)
    assert result.example_ids == ["SECRET_EXAMPLE"]


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda a: a.pop(),
        lambda a: a[0].update(type="refusal"),
        lambda a: a[1].update(type="refusal"),
        lambda a: a[1].update(name="category"),
        lambda a: a[1].update(probability=True),
        lambda a: a[0].update(choice="SECRET"),
        lambda a: a[0].update(choice="important"),
        lambda a: a[0].update(confidence=float("nan")),
        lambda a: a[0]["probabilities"].append({"value": "spam", "probability": 0.95}),
        lambda a: a[0]["probabilities"][0].update(value="ignore"),
        lambda a: a[0]["probabilities"][0].update(probability=0.1),
    ],
)
def test_invalid_or_refused_decisions_fail_closed(corrupt):
    raw = decision_response()
    corrupt(raw["answers"])
    with pytest.raises(AppError, match="OpenAI returned an invalid classification") as error:
        OpenAI.parse_response(raw, Policy(provider="openai"))
    assert "SECRET" not in str(error.value)


def test_local_rules_and_incomplete_headers_skip_openai(store):
    rule = {"sender": "offers@example.com", "subject_contains": "oferta", "category": "ignore"}
    _, snapshot = learn(store, Policy(provider="openai", rules=[rule]))
    transport = httpx.MockTransport(lambda request: pytest.fail("Unexpected API call"))
    with httpx.Client(transport=transport) as http:
        client = OpenAI("fake", http)
        assert client.classify(message(), snapshot).reason == "explicit_rule"
        assert client.classify(message(subject=""), snapshot).reason == "incomplete_metadata"
        _, legacy = learn(store, Policy())
        with pytest.raises(AppError, match="provider"):
            client.classify(message(), legacy)


def test_transient_rate_limit_retries(store):
    _, snapshot = learn(store, Policy(provider="openai"))
    replies = iter([httpx.Response(429), httpx.Response(200, json=decision_response())])
    sleeps = []
    with httpx.Client(transport=httpx.MockTransport(lambda req: next(replies))) as http:
        decision = OpenAI("fake", http, sleep=sleeps.append).classify(message(), snapshot)
    assert sleeps == [1]
    assert not decision.review


@pytest.mark.parametrize("operation", ["preview", "evaluate"])
def test_exhausted_credits_stop_batch_without_retry_or_disclosure(store, operation):
    vid, snapshot = learn(store, Policy(provider="openai", body_words=0))
    calls = []

    def handler(request):
        calls.append(request)
        error = {"code": "credit_balance_exhausted", "message": "SECRET"}
        return httpx.Response(429, json={"error": error})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = OpenAI("fake", http, sleep=lambda _: pytest.fail("Unexpected retry"))
        engine = Engine(store, FakeGmail([message("a"), message("b")]), client)
        engine.sync()
        with pytest.raises(RemoteError, match="credit_balance_exhausted") as exc:
            if operation == "preview":
                engine.preview()
            else:
                samples = [
                    dict(message().content(), message_id=i, thread_id=i, category="spam")
                    for i in ("a", "b")
                ]
                evaluate(lambda provider: client, {vid: snapshot}, samples)
    assert len(calls) == 1
    assert "SECRET" not in str(exc.value)
    assert not store.rows("SELECT * FROM predictions")
