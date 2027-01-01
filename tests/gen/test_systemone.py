"""The System One (Jev) client: typed request/response, and the transient/permanent split the
engine's fail-open and fail-closed state machines depend on."""
from __future__ import annotations

import json

import httpx
import pytest
import respx

from hive.gen.systemone import (
    VALIDATED_MODEL_ID,
    HttpSystemOne,
    SystemOnePermanent,
    SystemOneTransient,
    choice_question,
    encode_request,
    json_bytes,
    model_has_calibration_posture,
    noul_question,
    parse_choice,
    parse_declared_models,
    parse_noul,
    parse_response,
)

ENDPOINT = "https://api.typesafe.ai/v1/systemone"


@respx.mock
def test_ask_posts_and_returns_answers():
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json={
        "answers": {"q": {"type": "noul", "noul": 0.9}}, "usage": {"input_tokens": 5}}))
    resp = HttpSystemOne("k").ask("state", {"q": noul_question("?", "t", "f")}, model="jev-1.13.0")
    assert resp["answers"]["q"]["noul"] == 0.9
    sent = json.loads(route.calls[0].request.content)
    assert sent["model"] == "jev-1.13.0" and sent["state"] == "state"
    assert route.calls[0].request.headers["Authorization"] == "Bearer k"


def test_encode_request_is_compact_utf8_json():
    body = encode_request({"query": "café ✓"}, {"q": noul_question("?", "t", "f")}, "m")
    assert body == json.dumps({"state": {"query": "café ✓"}, "model": "m",
                               "questions": {"q": noul_question("?", "t", "f")}},
                              ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert "café ✓".encode() in body                        # UTF-8, never \u escapes


def test_json_bytes_is_the_wire_encoding_byte_for_byte():
    """`json_bytes` is the one size function for what leaves: it must agree exactly with
    `encode_request` on non-ASCII content, or a request budget and the bytes the client
    sends could disagree in the direction that packs a request over its budget."""
    payload = {"state": {"query": "café ✓"}, "model": "m",
               "questions": {"c0": noul_question("Déjà vu ?", "oui", "non")}}
    assert json_bytes(payload) == len(encode_request(payload["state"], payload["questions"],
                                                     payload["model"]))
    for value in ("", "é", "café ✓", "déjà vu naïve"):
        assert json_bytes(value) == len(json.dumps(value, ensure_ascii=False,
                                                   separators=(",", ":"),
                                                   allow_nan=False).encode("utf-8"))
    assert json_bytes("é") == 4                          # quotes + 2 UTF-8 bytes, no escapes


@respx.mock
def test_ask_sends_exactly_the_encoded_request():
    """The body on the wire is `encode_request`'s, whatever encoding the HTTP library would
    choose itself, so a request budget or an egress counter computed with it is exact."""
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json={"answers": {}}))
    questions = {"q": noul_question({"card": "Déjà vu", "question": "?"}, "t", "f")}
    HttpSystemOne("k").ask({"query": "naïve"}, questions, model="m")
    assert route.calls[0].request.content == encode_request({"query": "naïve"}, questions, "m")
    assert route.calls[0].request.headers["Content-Type"] == "application/json"


@respx.mock
def test_ask_401_is_permanent_and_not_retried():
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(401, text="bad key"))
    with pytest.raises(SystemOnePermanent):
        HttpSystemOne("k", retries=3, backoff_s=0).ask("s", {"q": noul_question("?", "t", "f")},
                                                        model="m")
    assert route.call_count == 1                       # permanent: retrying just burns budget


@respx.mock
def test_ask_422_is_permanent():
    respx.post(ENDPOINT).mock(return_value=httpx.Response(422, text="bad request"))
    with pytest.raises(SystemOnePermanent):
        HttpSystemOne("k", retries=1).ask("s", {"q": noul_question("?", "t", "f")}, model="m")


@respx.mock
def test_ask_429_retries_then_raises_transient():
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(429))
    with pytest.raises(SystemOneTransient):
        HttpSystemOne("k", retries=2, backoff_s=0).ask("s", {"q": noul_question("?", "t", "f")},
                                                        model="m")
    assert route.call_count == 2                        # retried, then gave up


@respx.mock
def test_ask_timeout_is_transient():
    respx.post(ENDPOINT).mock(side_effect=httpx.ConnectTimeout("slow"))
    with pytest.raises(SystemOneTransient):
        HttpSystemOne("k", retries=1).ask("s", {"q": noul_question("?", "t", "f")}, model="m")


@pytest.mark.parametrize("reply", [
    {"return_value": httpx.Response(200, text="<html>Sign in to the network</html>")},
    {"return_value": httpx.Response(200, content=b"\xff\xfe\x00")},
    {"side_effect": httpx.DecodingError("bad gzip")},
])
@respx.mock
def test_ask_a_body_that_cannot_be_read_as_json_is_transient(reply):
    respx.post(ENDPOINT).mock(**reply)
    with pytest.raises(SystemOneTransient):
        HttpSystemOne("k", retries=1).ask("s", {"q": noul_question("?", "t", "f")}, model="m")


def test_question_builders():
    q = noul_question("Urgent?", "yes it is", "no")
    assert q["type"] == "noul" and q["criteria"] == {"true": "yes it is", "false": "no"}
    c = choice_question("Which?", {"a": "aa", "b": "bb"})
    assert c["type"] == "choice" and set(c["criteria"]) == {"a", "b"}


def test_answer_parsers():
    assert parse_noul({"type": "noul", "noul": 0.7}) == 0.7
    assert parse_noul({"nope": 1}) is None
    assert parse_noul(None) is None
    assert parse_choice({"type": "choice", "choice": "a",
                         "probabilities": {"a": 0.8, "b": 0.2}, "confidence": 0.7}) == (
        "a", {"a": 0.8, "b": 0.2}, 0.7)
    assert parse_choice({"choice": "a"}) is None       # missing probabilities/confidence
    assert parse_choice(None) is None


# --- the model-neutral contract: opaque model ids, requested/resolved, malformed ---

@respx.mock
def test_ask_passes_an_opaque_non_jev_model_identifier_untouched():
    """The contract has no model-name allowlist: a deliberately non-Jev id reaches the
    service via the `model` field exactly as configured."""
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json={
        "model": "acme-typer-3", "answers": {"q": {"type": "noul", "noul": 0.9}}}))
    resp = HttpSystemOne("k").ask("s", {"q": noul_question("?", "t", "f")}, model="acme-typer-3")
    sent = json.loads(route.calls[0].request.content)
    assert sent["model"] == "acme-typer-3"
    assert resp["model"] == "acme-typer-3"          # and the resolved id rides back


@respx.mock
def test_ask_reports_the_resolved_model_when_an_alias_answers():
    """An alias may resolve to a different versioned id; the response's model field reports
    the real one, without treating the resolution as corruption."""
    respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json={
        "model": "jev-1.13.0", "answers": {"q": {"type": "noul", "noul": 0.9}},
        "usage": {"input_tokens": 5}}))
    resp = HttpSystemOne("k").ask("s", {"q": noul_question("?", "t", "f")}, model="jev-latest")
    parsed = parse_response(resp)
    assert parsed is not None
    assert parsed.model == "jev-1.13.0"             # resolved id from the response
    assert parsed.input_tokens == 5


@respx.mock
def test_ask_unknown_model_is_a_permanent_validation_error():
    """A model id the service does not accept is a 422 validation failure: permanent, not
    retried, and the caller's read path degrades / consequential path abstains."""
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(422, text="unknown model"))
    with pytest.raises(SystemOnePermanent):
        HttpSystemOne("k", retries=3, backoff_s=0).ask("s", {"q": noul_question("?", "t", "f")},
                                                        model="not-a-real-model")
    assert route.call_count == 1


def test_parse_response_validates_the_wire_shape():
    ok = parse_response({"model": "jev-1.13.0",
                         "answers": {"q": {"type": "noul", "noul": 0.9}},
                         "usage": {"input_tokens": 4}})
    assert ok is not None and ok.answers["q"]["noul"] == 0.9 and ok.model == "jev-1.13.0"
    assert parse_response(None) is None                # not a dict
    assert parse_response({"usage": {}}) is None      # missing answers
    assert parse_response({"answers": []}) is None    # answers not a dict
    bare = parse_response({"answers": {"q": {"type": "noul", "noul": 0.9}}})
    assert bare is not None and bare.model is None     # model omitted -> unknown, not an error


def test_model_has_calibration_posture_is_an_explicit_declaration_not_an_allowlist():
    # The validated reference model always has a posture; any other id only when declared.
    assert model_has_calibration_posture(VALIDATED_MODEL_ID)
    assert model_has_calibration_posture("jev-1.13.0") is True
    assert model_has_calibration_posture("acme-typer-3") is False
    assert model_has_calibration_posture("acme-typer-3", declared={"acme-typer-3"}) is True
    # An id merely SHARING the jev prefix gets no posture from the prefix - exact id only.
    assert model_has_calibration_posture("jev-2.0.0") is False


def test_parse_declared_models_trims_entries_like_the_serve_side_setting():
    """The comma-separated declaration is trimmed identically hive-gen and hive-serve, so an
    operator's whitespace never turns a declared model into a mismatch between the two
    packages (e.g. `acme-typer-3 ` does not declare a different id than `acme-typer-3`)."""
    assert parse_declared_models(" acme-typer-3 , beta-2 ") == {"acme-typer-3", "beta-2"}
    assert parse_declared_models("acme-typer-3,") == {"acme-typer-3"}
    assert parse_declared_models("") == set()
    assert parse_declared_models(" , , ") == set()
    assert model_has_calibration_posture(
        "acme-typer-3", parse_declared_models(" acme-typer-3 , beta-2 ")) is True


# --- answer validation: a typed answer is a real probability, or it is not an answer ------

@pytest.mark.parametrize("value", [0, 1, 0.0, 0.37, 1.0])
def test_parse_noul_accepts_a_probability(value):
    assert parse_noul({"type": "noul", "noul": value}) == float(value)


@pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"), -0.01, 1.01, "0.9",
                                   None])
def test_parse_noul_rejects_anything_that_is_not_a_probability(value):
    """A bool is an int in Python and NaN compares false with everything, so either would be
    applied as a score (and NaN would scramble a sort) unless refused here."""
    assert parse_noul({"type": "noul", "noul": value}) is None


def test_parse_noul_rejects_an_answer_typed_as_another_question():
    assert parse_noul({"type": "choice", "noul": 0.9}) is None
    assert parse_noul({"noul": 0.9}) == 0.9          # the type may be omitted, but not wrong


_CHOICE = {"type": "choice", "choice": "a", "probabilities": {"a": 0.7, "b": 0.3},
           "confidence": 0.6}


def test_parse_choice_returns_the_stated_distribution_without_an_option_allowlist():
    """Whether an option belonged to the offered set is the caller's policy, not the wire
    shape: a well-formed choice answer parses whatever options it names."""
    assert parse_choice(_CHOICE) == ("a", {"a": 0.7, "b": 0.3}, 0.6)
    stray = {**_CHOICE, "probabilities": {"a": 0.7, "z": 0.3}}
    assert parse_choice(stray) == ("a", {"a": 0.7, "z": 0.3}, 0.6)


@pytest.mark.parametrize("changes", [
    {"type": "noul"},
    {"choice": "missing"},
    {"choice": "b"},
    {"probabilities": {}},
    {"probabilities": {"a": 0.5, "b": 0.5}},
    {"probabilities": {"a": 0.7, "b": 0.2}},
    {"probabilities": {"a": 0.8, "b": 0.3}},
    {"probabilities": {"a": 0.7, 1: 0.3}},
])
def test_parse_choice_rejects_invalid_or_ambiguous_distribution(changes):
    assert parse_choice({**_CHOICE, **changes}) is None


@pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"),
                                   float("-inf"), -0.01, 1.01, "0.3", None, 10**400])
@pytest.mark.parametrize("field", ["confidence", "probability"])
def test_parse_choice_rejects_invalid_numbers_without_dropping_entries(value, field):
    changes = ({"confidence": value} if field == "confidence"
               else {"probabilities": {"a": 0.7, "b": value}})
    assert parse_choice({**_CHOICE, **changes}) is None


def test_parse_choice_validates_the_complete_offered_option_set():
    assert parse_choice(_CHOICE, options={"a", "b"}) == ("a", {"a": 0.7, "b": 0.3}, 0.6)
    assert parse_choice(_CHOICE, options={"a", "z"}) is None
    assert parse_choice(_CHOICE, options={"a", "b", "none"}) is None
    assert parse_choice(_CHOICE, options={"a"}) is None


def test_parse_choice_accepts_optional_type_and_rounding_without_renormalizing():
    answer = {"choice": "a", "probabilities": {"a": 0.7, "b": 0.3000001}, "confidence": 0.6}
    assert parse_choice(answer) == ("a", {"a": 0.7, "b": 0.3000001}, 0.6)


def test_parse_response_with_questions_requires_exactly_the_asked_answers():
    """Given the questions it answers, a response is valid only when it answers exactly those,
    each well formed for its type. A missing, unasked, or malformed answer makes the whole
    response malformed: a partial judgment is never applied as though complete. The exact
    contract is the relevance batch's - every question a Noul - so a batch asked anything
    else fails closed rather than trusting an unvalidated shape."""
    questions = {"c0": noul_question("?", "t", "f"), "c1": noul_question("?", "t", "f")}
    good = {"c0": {"type": "noul", "noul": 0.9}, "c1": {"type": "noul", "noul": 0.1}}
    assert parse_response({"answers": good}, questions) is not None
    missing = {k: v for k, v in good.items() if k != "c1"}
    assert parse_response({"answers": missing}, questions) is None
    assert parse_response({"answers": {**good, "c9": {"type": "noul", "noul": 0.5}}},
                          questions) is None
    assert parse_response({"answers": {**good, "c1": {"type": "noul", "noul": 7}}},
                          questions) is None
    not_noul = {"c0": good["c0"], "c1": choice_question("Which?", {"a": "aa"})}
    assert parse_response({"answers": {**good, "c1": {"type": "choice", "choice": "a",
                           "probabilities": {"a": 1.0}, "confidence": 1.0}}},
                          not_noul) is None


def test_noul_question_accepts_structured_instructions():
    """A code-built question can carry its own data beside the question text, so one request
    can ask the same question about several candidates against one shared state."""
    q = noul_question({"card": "Title\nDescription", "question": "Does `card` help?"}, "t", "f")
    assert q["instructions"] == {"card": "Title\nDescription", "question": "Does `card` help?"}
