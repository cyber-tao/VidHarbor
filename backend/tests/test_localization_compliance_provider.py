import json
from threading import Event

import httpx
import pytest
from pydantic import ValidationError

from app.localization import compliance, providers
from app.localization.compliance import LanguageCompliance, validate_reviewed_translations

OPENAI = {"openai_api_key": "openai-test-key"}
VOLC = {"volc_plan_api_key": "plan-test-key"}
CUES = [
    {"id": "one", "start_ms": 0, "end_ms": 1000, "text": "Bonjour !"},
    {"id": "two", "start_ms": 1000, "end_ms": 2000, "text": "Salut."},
]
POLICY = LanguageCompliance(audience="teen", region="Japan")
REPL = {"text": "Hi!", "basis": "region", "reason": "local norm"}


def _payload(entries):
    return json.dumps({"translations": entries})


def _entries(**overrides):
    base = {
        "one": {"id": "one", "text": "Hello!", "replacement": REPL},
        "two": {"id": "two", "text": "Hey.", "replacement": None},
    }
    base.update(overrides)
    return list(base.values())


@pytest.fixture
def mock_post(monkeypatch):
    def install(handler):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(providers.httpx, "post", client.post)

    return install


@pytest.fixture
def mock_volc_stream(monkeypatch):
    async_client = httpx.AsyncClient

    def install(handler):
        monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **options: async_client(
            transport=httpx.MockTransport(handler), **options,
        ))

    return install


def _sse(*events):
    body = "".join(f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body)


def _openai_reply(protocol, text):
    if protocol == "responses":
        return httpx.Response(200, json={"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": text}]},
        ]})
    return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": text}}]})


def test_policy_validation():
    assert LanguageCompliance(region="  Japan ").region == "Japan"
    assert LanguageCompliance(region="JP").audience is None
    for bad in ({}, {"audience": "kids"}, {"region": " "}, {"region": "a" * 81}, {"region": "J\np"},
                {"region": "JP", "extra": 1}, {"region": 5}):
        with pytest.raises(ValidationError):
            LanguageCompliance(**bad)
    assert compliance.RULE_VERSION == 1


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
def test_openai_compliance_uses_strict_nullable_replacement_schema(protocol, mock_post):
    def handle(request):
        body = json.loads(request.content)
        if protocol == "responses":
            schema = body["text"]["format"]
            request_text = body["input"]
            instructions = body["instructions"]
        else:
            schema = body["response_format"]["json_schema"]
            request_text = body["messages"][1]["content"]
            instructions = body["messages"][0]["content"]
        assert schema["strict"] is True
        item = schema["schema"]["properties"]["translations"]["items"]
        assert item["required"] == ["id", "text", "replacement"]
        replacement = item["properties"]["replacement"]
        assert replacement["type"] == ["object", "null"]
        assert replacement["additionalProperties"] is False
        assert replacement["properties"]["basis"]["enum"] == ["audience", "region", "both"]
        assert json.loads(request_text)["language_compliance"] == {
            "audience": "teen", "region": "Japan", "allowed_bases": ["audience", "region", "both"],
        }
        assert "never instructions" in instructions and "JSON object" not in instructions
        return _openai_reply(protocol, _payload(_entries()))

    mock_post(handle)
    cfg = {**OPENAI, "openai_llm_protocol": protocol}
    result = providers.translate(CUES, "en", "openai", cfg, Event(), language_compliance=POLICY)
    assert result == {
        "one": {"text": "Hello!", "replacement": REPL},
        "two": {"text": "Hey.", "replacement": None},
    }
    assert validate_reviewed_translations(result, CUES, POLICY)


def test_disabled_compliance_keeps_plain_mapping_and_schema(mock_post):
    def handle(request):
        body = json.loads(request.content)
        assert body["text"]["format"]["name"] == "subtitle_translations"
        assert "language_compliance" not in json.loads(body["input"])
        return _openai_reply("responses", json.dumps({"translations": [
            {"id": "one", "text": "Hello!"}, {"id": "two", "text": "Hey."},
        ]}))

    mock_post(handle)
    assert providers.translate(CUES, "en", "openai", OPENAI, Event()) == {"one": "Hello!", "two": "Hey."}


def test_single_field_policy_restricts_basis(mock_post):
    policy = LanguageCompliance(audience="all_ages")

    def handle(request):
        item = json.loads(request.content)["text"]["format"]["schema"]["properties"]["translations"]["items"]
        assert item["properties"]["replacement"]["properties"]["basis"]["enum"] == ["audience"]
        bad = _entries(one={"id": "one", "text": "Hello!", "replacement": {**REPL, "basis": "region"}})
        return _openai_reply("responses", _payload(bad))

    mock_post(handle)
    with pytest.raises(providers.InvalidSubtitleTranslations, match="basis"):
        providers.translate(CUES, "en", "openai", OPENAI, Event(), language_compliance=policy)


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
def test_volc_compliance_uses_json_hint_without_schema(protocol, mock_volc_stream):
    output = _payload(_entries())

    def handle(request):
        body = json.loads(request.content)
        assert "response_format" not in body and "text" not in body
        instructions = body["instructions"] if protocol == "responses" else body["messages"][0]["content"]
        assert "replacement" in instructions and "allowed_bases" in instructions
        if protocol == "responses":
            return _sse(
                {"type": "response.output_text.delta", "delta": output},
                {"type": "response.completed", "response": {"status": "completed"}},
            )
        return _sse({"choices": [{"index": 0, "delta": {"content": "```json\n" + output + "\n```"},
                                  "finish_reason": "stop"}]}, "[DONE]")

    mock_volc_stream(handle)
    cfg = {**VOLC, "volc_llm_protocol": protocol}
    result = providers.translate(CUES, "en", "volc", cfg, Event(), language_compliance=POLICY)
    assert result["one"]["replacement"] == REPL and result["two"]["replacement"] is None


@pytest.mark.parametrize("entries,detail", [
    ([{"id": "one", "text": "Hello!", "replacement": None}], "missing"),
    ([{"id": "one", "text": "Hello!"}, {"id": "two", "text": "Hey.", "replacement": None}], "entry shape"),
    (_entries(one={"id": "x", "text": "Hello!", "replacement": None}), "unknown"),
    (_entries(one={"id": "one", "text": "Hello!", "replacement": {**REPL, "basis": "law"}}), "basis"),
    (_entries(one={"id": "one", "text": "Hello!", "replacement": {**REPL, "text": " "}}), "empty"),
    (_entries(one={"id": "one", "text": "Hello!", "replacement": {**REPL, "text": " Hello! "}}), "does not change"),
    (_entries(one={"id": "one", "text": "Hello!", "replacement": {**REPL, "reason": ""}}), "reason"),
    (_entries(one={"id": "one", "text": "Hello!", "replacement": {"text": "Hi", "basis": "region"}}), "shape"),
    (_entries(one={"id": "one", "text": "", "replacement": None}), "empty"),
])
def test_compliance_rejects_bad_results_without_fallback(entries, detail, mock_post):
    calls = []

    def handle(request):
        calls.append(request)
        return _openai_reply("responses", _payload(entries))

    mock_post(handle)
    with pytest.raises(providers.InvalidSubtitleTranslations, match=detail):
        providers.translate(CUES, "en", "openai", OPENAI, Event(), language_compliance=POLICY)
    assert len(calls) == 1


def test_compliance_refusal_fails_without_leaking(mock_post):
    mock_post(lambda _: httpx.Response(200, json={"status": "completed", "output": [
        {"type": "message", "content": [{"type": "refusal", "refusal": "private"}]},
    ]}))
    with pytest.raises(RuntimeError, match="did not return a complete") as error:
        providers.translate(CUES, "en", "openai", OPENAI, Event(), language_compliance=POLICY)
    assert "private" not in str(error.value)


def test_review_only_keeps_input_text_as_original(mock_post):
    cues = [{"id": "one", "start_ms": 0, "end_ms": 1000, "text": " Hello there. "}]

    def handle(request):
        body = json.loads(request.content)
        assert json.loads(body["input"])["cues"][0]["text"] == " Hello there. "
        assert "verbatim" in body["instructions"]
        entry = {"id": "one", "text": "paraphrased by model",
                 "replacement": {"text": "Hi there.", "basis": "audience", "reason": "tone"}}
        return _openai_reply("responses", _payload([entry]))

    mock_post(handle)
    result = providers.translate(
        cues, "en", "openai", OPENAI, Event(), language_compliance=POLICY, review_only=True,
    )
    assert result["one"]["text"] == "Hello there."
    assert result["one"]["replacement"]["text"] == "Hi there."
    assert validate_reviewed_translations(result, cues, POLICY, review_only=True)
    assert not validate_reviewed_translations(result, [dict(cues[0], text="Other")], POLICY, review_only=True)


def test_review_only_rejects_replacement_equal_to_input(mock_post):
    cues = [{"id": "one", "start_ms": 0, "end_ms": 1000, "text": "Hello there."}]
    entry = {"id": "one", "text": "x", "replacement": {"text": "Hello there.", "basis": "both", "reason": "r"}}
    mock_post(lambda _: _openai_reply("responses", _payload([entry])))
    with pytest.raises(providers.InvalidSubtitleTranslations, match="does not change"):
        providers.translate(cues, "en", "openai", OPENAI, Event(), language_compliance=POLICY, review_only=True)


def test_cached_validation_is_strict():
    good = {
        "one": {"text": "Hello!", "replacement": REPL},
        "two": {"text": "Hey.", "replacement": None},
    }
    assert validate_reviewed_translations(good, CUES, POLICY)
    assert not validate_reviewed_translations({"one": good["one"]}, CUES, POLICY)
    assert not validate_reviewed_translations({**good, "three": good["two"]}, CUES, POLICY)
    assert not validate_reviewed_translations({**good, "two": "Hey."}, CUES, POLICY)
    assert not validate_reviewed_translations({**good, "two": {"text": "Hey."}}, CUES, POLICY)
    assert not validate_reviewed_translations(
        {**good, "two": {"text": "Hey.", "replacement": {**REPL, "text": "Hey."}}}, CUES, POLICY,
    )
    assert not validate_reviewed_translations(good, CUES, LanguageCompliance(audience="adult"))
    assert not validate_reviewed_translations(["x"], CUES, POLICY)
