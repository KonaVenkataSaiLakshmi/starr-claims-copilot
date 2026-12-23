"""Claude calls: what is sent, and what the officer sees when a reply is cut off, declined, empty or fails. No network, no key."""
import json

import httpx
import pytest

from app.graph import classify_intent
from app.config import Settings
from app.llm import (AnthropicLLM, IncompleteReply, NoLLM, OpenAICompatLLM, answer, cross_check_policy, explain_lines,
                     make_llm)

LINE = {"label": "Room rent", "billed": 9000, "payable": 5000, "reason": "Capped at 5,000 per day.", "clauses": ["4.1"]}
CLAUSES = {"4.1": "Room rent is limited to INR 5,000 per day."}
CLAIM = {"pages": [{"page": 1, "type": "bill", "text": "Surgeon fee 20,000\nTreating doctor: R Mehta"}], "fields": {}}
SAID = {"explanation": "Capped by the room limit.", "quotes": ["limited to INR 5,000 per day", "made up words"]}
QUESTION = "Which doctor treated the patient?"

BAD_REPLIES = {
    "cut off": {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "The doctor was"}]},
    "thinking only": {"stop_reason": "max_tokens", "content": [{"type": "thinking", "thinking": ""}]},
    "declined": {"stop_reason": "refusal", "content": []},
    "empty": {"stop_reason": "end_turn", "content": [{"type": "text", "text": " "}]},
}


def fake(reply: dict | None = None, status: int = 200):
    """A real AnthropicLLM whose HTTP layer returns `reply`; sent bodies are kept in .sent"""
    llm = AnthropicLLM("claude-sonnet-5-6", "test-key")
    llm.sent = []

    def handler(req: httpx.Request) -> httpx.Response:
        llm.sent.append(json.loads(req.content))
        return httpx.Response(status, json={"usage": {"input_tokens": 100, "output_tokens": 40}, **(reply or {})})

    llm.http = httpx.Client(transport=httpx.MockTransport(handler))
    return llm


def good(text: str) -> dict:
    return {"stop_reason": "end_turn", "content": [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": text}]}


def test_request_leaves_room_for_thinking_and_sends_no_rejected_settings():
    llm = fake(good("The doctor was R Mehta [p.1]"))
    out = answer(llm, QUESTION, CLAIM)
    assert (out["answer"], out["citations"], out["mode"]) == ("The doctor was R Mehta [p.1]", [1], "llm")
    body = llm.sent[0]
    assert body["output_config"] == {"effort": "low"} and body["max_tokens"] >= 4000
    assert not {"temperature", "top_p", "top_k", "thinking"} & set(body)


@pytest.mark.parametrize("name", BAD_REPLIES)
def test_incomplete_reply_is_raised_with_its_usage(name):
    with pytest.raises(IncompleteReply) as e:
        fake(BAD_REPLIES[name]).complete("s", "u")
    assert (e.value.usage.input_tokens, e.value.usage.output_tokens) == (100, 40)


@pytest.mark.parametrize("name", BAD_REPLIES)
def test_officer_gets_built_in_answers_and_cost_is_kept(name):
    out = answer(fake(BAD_REPLIES[name]), QUESTION, CLAIM)
    assert out["answer"] == answer(NoLLM(), QUESTION, CLAIM)["answer"] and "R Mehta" in out["answer"]
    assert out["mode"] == "extractive" and out["usage"].output_tokens == 40
    (ex,), usage = explain_lines(fake(BAD_REPLIES[name]), [LINE], CLAUSES)
    assert ex["text"] == LINE["reason"] and not ex["assisted"] and usage.output_tokens == 40
    intent, mode, usage = classify_intent("hello there", fake(BAD_REPLIES[name]))
    assert (intent, mode, usage.output_tokens) == ("doc_qa", "default", 40)


def test_failed_call_falls_back_in_chat():
    out = answer(fake(status=529), QUESTION, CLAIM)
    assert out["mode"] == "extractive" and "R Mehta" in out["answer"] and out["usage"].output_tokens == 0


def test_explanation_that_is_not_json_uses_the_engine_reason_and_counts_cost():
    (ex,), usage = explain_lines(fake(good("Sorry, no JSON")), [LINE], CLAUSES)
    assert ex["text"] == LINE["reason"] and not ex["assisted"] and usage.output_tokens == 40


def test_good_explanation_and_label_are_used():
    (ex,), _ = explain_lines(fake(good(json.dumps({"lines": [{"n": 0, **SAID}]}))), [LINE], CLAUSES)
    assert ex["assisted"] and ex["text"] == "Capped by the room limit." and ex["quotes"] == ["limited to INR 5,000 per day"]
    llm = fake(good("policy"))
    assert classify_intent("hello there", llm)[:2] == ("policy", "llm") and llm.sent[0]["max_tokens"] >= 1024


def test_policy_cross_check_reports_an_incomplete_reply():
    class Policy:
        clauses = CLAUSES
        cataract_sublimit, copay_pct = 40000, 10

    assert "unavailable" in cross_check_policy(fake(BAD_REPLIES["cut off"]), Policy())[0]


def test_a_claim_is_one_call_and_skipped_lines_keep_the_engine_reason():
    lines = [{**LINE, "clauses": []}, LINE, {**LINE, "label": "Surgery", "reason": "Engine words."}]
    llm = fake(good(json.dumps({"lines": [{"n": 1, **SAID}, {"n": 0, **SAID}, {"n": 9, **SAID}]})))
    out, _ = explain_lines(llm, lines, CLAUSES)
    assert len(llm.sent) == 1 and [x["assisted"] for x in out] == [False, True, False] and out[2]["text"] == "Engine words."


# ------------------------------------------------------------------ Groq
def groq(reply: dict | None = None, status: int = 200, headers: dict | None = None):
    llm = make_llm(Settings(llm_provider="groq", llm_api_key="test-key", llm_model="", llm_base_url=""))
    llm.sent = []

    def handler(req: httpx.Request) -> httpx.Response:
        llm.sent.append((str(req.url), req.headers["authorization"], json.loads(req.content)))
        return httpx.Response(status, headers=headers, json={"usage": {"prompt_tokens": 100, "completion_tokens": 40}, **(reply or {})})

    llm.http = httpx.Client(transport=httpx.MockTransport(handler))
    return llm


def said(text, finish="stop") -> dict:
    return {"choices": [{"finish_reason": finish, "message": {"role": "assistant", "content": text, "reasoning": "hidden thoughts"}}]}


def test_groq_request_and_answer():
    llm = groq(said("R Mehta [p.1]"))
    out = answer(llm, QUESTION, CLAIM)
    assert (out["answer"], out["citations"], out["mode"], out["usage"].output_tokens) == ("R Mehta [p.1]", [1], "llm", 40)
    url, auth, body = llm.sent[0]
    assert url == "https://api.groq.com/openai/v1/chat/completions" and auth == "Bearer test-key"
    assert body["model"] == "openai/gpt-oss-120b" and body["reasoning_effort"] == "low" and body["max_completion_tokens"] <= 2500


@pytest.mark.parametrize("reply", [said("The doc", "length"), said(None), said("", "content_filter"), {"choices": []}])
def test_groq_incomplete_reply_uses_the_built_in_answer(reply):
    out = answer(groq(reply), QUESTION, CLAIM)
    assert out["mode"] == "extractive" and "R Mehta" in out["answer"] and out["usage"].output_tokens == 40


def test_groq_rate_limit_stops_further_calls_until_the_wait_is_over():
    llm = groq(status=429, headers={"retry-after": "30"})
    for _ in range(3):
        assert answer(llm, QUESTION, CLAIM)["mode"] == "extractive"
    assert len(llm.sent) == 1
    llm.blocked_until = 0
    answer(llm, QUESTION, CLAIM)
    assert len(llm.sent) == 2


def test_long_claim_is_trimmed_for_groq_and_the_model_is_told():
    pages = [{"page": n, "type": "bill", "text": f"filler {n} " * 400} for n in range(1, 9)] + [{"page": 9, "type": "summary", "text": "Treating doctor: R Mehta treated the patient"}]
    llm = groq(said("R Mehta [p.9]"))
    answer(llm, QUESTION, {"pages": pages, "fields": {}})
    sent = llm.sent[0][2]["messages"][1]["content"]
    assert len(sent) < 13_000 and "[page 9 - summary]" in sent and "Not shown for length: pages" in sent
    claude = fake(good("x"))
    answer(claude, QUESTION, {"pages": pages, "fields": {}})
    assert "Not shown" not in claude.sent[0]["messages"][0]["content"]


@pytest.mark.parametrize("provider,key,kind", [("groq", "sk-ant-x", NoLLM), ("anthropic", "gsk_x", NoLLM), ("groq", "", NoLLM), ("openai", "k", NoLLM),
                                               ("groq", "gsk_x", OpenAICompatLLM), ("anthropic", "sk-ant-x", AnthropicLLM)])
def test_provider_choice_never_sends_a_key_to_the_wrong_company(provider, key, kind):
    assert type(make_llm(Settings(llm_provider=provider, llm_api_key=key, llm_model="m", llm_base_url=""))) is kind
