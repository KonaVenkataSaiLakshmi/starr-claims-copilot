"""Claude calls: what is sent, and what the officer sees when a reply is cut off, declined, empty or fails. No network, no key."""
import json

import httpx
import pytest

from app.graph import classify_intent
from app.config import Settings
from app.llm import (AnthropicLLM, IncompleteReply, NoLLM, OpenAICompatLLM, answer, cross_check_policy, explain_lines,
                     make_llm, review_claim)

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
def test_officer_gets_built_in_answers_and_cost_is_kept(name, monkeypatch):
    monkeypatch.setattr("app.llm.time.sleep", lambda s: None)
    out = answer(fake(BAD_REPLIES[name]), QUESTION, CLAIM)
    assert out["answer"].startswith(answer(NoLLM(), QUESTION, CLAIM)["answer"]) and "did not answer" in out["answer"] and "R Mehta" in out["answer"]
    assert out["mode"] == "extractive" and out["usage"].output_tokens == 40
    (ex,), usage = explain_lines(fake(BAD_REPLIES[name]), [LINE], CLAUSES)
    assert ex["text"] == LINE["reason"] and not ex["assisted"] and usage.output_tokens == 120             # three tries, each one billed


def test_failed_call_falls_back_in_chat():
    out = answer(fake(status=529), QUESTION, CLAIM)
    assert out["mode"] == "extractive" and "R Mehta" in out["answer"] and out["usage"].output_tokens == 0


def test_explanation_that_is_not_json_uses_the_engine_reason_and_counts_cost():
    (ex,), usage = explain_lines(fake(good("Sorry, no JSON")), [LINE], CLAUSES)
    assert ex["text"] == LINE["reason"] and not ex["assisted"] and usage.output_tokens == 40


def test_good_explanation_and_label_are_used():
    (ex,), _ = explain_lines(fake(good(json.dumps({"lines": [{"n": 0, **SAID}]}))), [LINE], CLAUSES)
    assert ex["assisted"] and ex["text"] == "Capped by the room limit." and ex["quotes"] == ["limited to INR 5,000 per day"]


@pytest.mark.parametrize("question,intent", [
    ("why  this is rejected", "decision"), ("Why was it denied?", "decision"), ("reason for rejection", "decision"), ("who approved this", "decision"), ("can we pay this", "decision"),
    ("is this claim covered", "decision"), ("why was this partially approved", "decision"), ("what if the room was 4000 per day", "what_if"), ("Why is this flagged?", "fraud_why"),
    ("bill gap?", "explain_line"), ("what is the difference between billed and paid", "explain_line"), ("why was room rent reduced", "explain_line"), ("what does clause 4.1 say", "policy"), ("is cataract covered", "policy"), ("summarise this claim", "claim_summary"),
    ("which medicines were prescribed", "prescriptions"), ("who is the treating doctor", "doc_qa"), ("hello there", "doc_qa")])
def test_the_question_is_understood_without_a_model_call(question, intent):
    assert classify_intent(question)[0] == intent


def full_claim(**said_by_model):
    return {**CLAIM, "record": "C1 was rejected by Officer agent: ₹0 of ₹20,000 is payable. Reason: within 30 days (clause 3.1)", "clauses": {"3.1": "Illness within 30 days is not payable."}}


@pytest.mark.parametrize("reply,mode", [
    ("Rejected, because the illness began within 30 days [record] [cl. 3.1]", "llm"), ("Rejected under [cl. 9.9]", "extractive"), ("Rejected, no source.", "extractive"),
    ("It paid 77,777 [record]", "extractive")])
def test_the_model_may_quote_the_record_and_the_policy_but_must_say_so(reply, mode):
    llm = fake(good(reply))
    out = answer(llm, QUESTION, full_claim())
    assert out["mode"] == mode and "[record] (what the system" in llm.sent[0]["messages"][0]["content"]
    if mode == "llm":
        assert out["clauses"] == ["3.1"] and out["record"] and "[claim record]" in out["answer"]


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


WAIT = {**CLAUSES, "1.1": "Hospitalisation means 24 hours.", "3.2": "Treatment of cataract is payable only after 24 months of cover."}
FACTS = {"diagnosis": "Cataract", "months of cover before admission": 6}


def reading(c, applies, why, quote=""):
    return {"id": c, "applies": applies, "why": why, "quote": quote}


def test_every_claim_gets_a_clause_review_even_with_nothing_deducted():
    llm = fake(good(json.dumps({"clauses": [reading("4.1", False, "The room is within the limit.", "limited to INR 5,000 per day"),
                                            reading("3.2", True, "Only 6 months of cover, 24 are needed.", "payable only after 24 months"),
                                            reading("1.1", True, "Not one of the clauses asked about.", "24 hours")]})))
    _, rv, usage = review_claim(llm, [{**LINE, "clauses": []}], WAIT, FACTS)
    assert len(llm.sent) == 1 and rv["status"] == "done" and usage.output_tokens == 40
    assert [(c["clause"], c["applies"], c["agrees"]) for c in rv["clauses"]] == [("3.2", True, False), ("4.1", False, True)]
    assert len(rv["notes"]) == 1 and "clause 3.2" in rv["notes"][0]
    sent = llm.sent[0]["messages"][0]["content"]
    assert "months of cover before admission: 6" in sent and "Clause 1.1" not in sent


@pytest.mark.parametrize("bad", [reading("4.1", True, "Room is capped.", "limited to INR 9,000 for everyone"), reading("4.1", True, "Room is capped."),
                                 reading("4.1", False, "The limit is 7,777.", "limited to INR 5,000 per day"), reading("4.1", "yes", "Room is capped.")])
def test_clause_reading_that_cannot_be_checked_is_not_shown(bad):
    _, rv, _ = review_claim(fake(good(json.dumps({"clauses": [bad]}))), [LINE], CLAUSES, {})
    assert rv["status"] == "unavailable" and rv["clauses"] == [] and rv["notes"] == []


def test_only_clauses_the_engine_decided_on_are_compared():
    llm = fake(good(json.dumps({"clauses": [reading("4.1", False, "Room is within the limit."), reading("3.2", None, "Start date is unknown.")]})))
    _, rv, _ = review_claim(llm, [LINE], WAIT, {}, compare={"3.2"})
    assert [c["agrees"] for c in rv["clauses"]] == [None, None] and rv["notes"] == []


def test_review_says_so_when_there_is_no_model_or_no_answer():
    assert review_claim(NoLLM(), [LINE], CLAUSES, {})[1]["status"] == "not_configured"
    assert review_claim(fake(), [LINE], {}, {})[1]["status"] == "no_policy"
    out, rv, _ = review_claim(fake(status=529), [LINE], CLAUSES, {})
    assert rv["status"] == "unavailable" and out[0]["text"] == LINE["reason"]


@pytest.mark.parametrize("pause,calls", [("30", 4), ("600", 1)])
def test_review_waits_for_a_rate_limit_to_clear_but_not_for_ever(monkeypatch, pause, calls):
    llm, slept = groq(status=429, headers={"retry-after": pause}), []
    monkeypatch.setattr("app.llm.time.sleep", lambda s: (slept.append(s), setattr(llm, "blocked_until", 0)))
    assert review_claim(llm, [LINE], CLAUSES, {})[1]["status"] == "unavailable"
    assert len(llm.sent) == calls and sum(slept) <= 100


def test_a_clause_the_model_left_out_is_asked_again_and_a_part_review_does_not_count():
    first, second = json.dumps({"clauses": [reading("4.1", False, "Within the limit.")]}), json.dumps({"clauses": [reading("3.2", None, "Start date unknown.")]})
    for replies, status, found in (([first, second], "done", ["3.2", "4.1"]), ([first, first], "unavailable", [])):
        llm, left = fake(), list(replies)
        llm.http = httpx.Client(transport=httpx.MockTransport(lambda req: (llm.sent.append(json.loads(req.content)), httpx.Response(200, json=good(left.pop(0))))[1]))
        _, rv, _ = review_claim(llm, [LINE], WAIT, {}, compare=set())
        assert (rv["status"], [c["clause"] for c in rv["clauses"]]) == (status, found) and len(llm.sent) == 2
        assert "only these clauses: 3.2" in llm.sent[1]["messages"][0]["content"]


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


@pytest.mark.parametrize("reply,pages,shown", [
    ("R\u202fMehta 【p.1】", [1], "R Mehta [p.1]"), ("R Mehta [page 1]", [1], "R Mehta [p.1]"), ("R Mehta 【p. 1†L2】", [1], "R Mehta [p.1]"), ("R Mehta [p.1; Record]", [1], "R Mehta [p.1][claim record]"),
    ("R Mehta [page 1 - discharge]", [1], "R Mehta [p.1]"), ("R Mehta (p. 1)", [1], "R Mehta [p.1]"),
    ("The doctor was R Mehta.", [1], "The doctor was R Mehta [p.1]")])
def test_the_ways_a_model_writes_a_citation_are_understood(reply, pages, shown):
    out = answer(groq(said(reply)), QUESTION, {**CLAIM, "record": "Decided: approve."})
    assert (out["mode"], out["citations"], out["answer"]) == ("llm", pages, shown)


def test_the_officer_is_told_when_the_model_was_not_used():
    assert "did not name its source" in answer(groq(said("It was a good doctor")), QUESTION, CLAIM)["answer"]
    assert "not in this claim" in answer(groq(said("S Kapoor paid 999999 [p.1]")), QUESTION, CLAIM)["answer"]
    assert "free limit" in answer(groq(status=429, headers={"retry-after": "30"}), QUESTION, CLAIM)["answer"]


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
    assert len(sent) < 13_000 and "[p.9] (summary)" in sent and "Not shown for length: pages" in sent
    claude = fake(good("x"))
    answer(claude, QUESTION, {"pages": pages, "fields": {}})
    assert "Not shown" not in claude.sent[0]["messages"][0]["content"]


@pytest.mark.parametrize("provider,key,kind", [("groq", "sk-ant-x", NoLLM), ("anthropic", "gsk_x", NoLLM), ("groq", "", NoLLM), ("openai", "k", NoLLM),
                                               ("groq", "gsk_x", OpenAICompatLLM), ("anthropic", "sk-ant-x", AnthropicLLM)])
def test_provider_choice_never_sends_a_key_to_the_wrong_company(provider, key, kind):
    assert type(make_llm(Settings(llm_provider=provider, llm_api_key=key, llm_model="m", llm_base_url=""))) is kind
