"""Assistant endpoints with a scripted FAKE model (no Gemini calls).

The fake returns pre-written replies; tests then check that the backend validated arguments, ran
real tools, guarded the output, logged usage and required confirmation for every change.
"""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from backend.db import SessionLocal
from backend.models import Feedback, LlmUsage, User
from backend.services.assistant import llm, tools
from backend.services.assistant.llm import FunctionCall, LLMReply

from .fixtures import TZ, make_forecast

from .test_api import setup_user


class FakeLLM:
    """Replies in order; a reply may be a callable(messages) -> LLMReply."""

    model = "fake-model"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.seen: list[dict] = []

    def generate(self, *, system, messages, tools=None, json_schema=None):
        self.seen.append({"system": system, "messages": [dict(m) for m in messages], "tools": tools, "json_schema": json_schema})
        reply = self.replies.pop(0)
        return reply(messages) if callable(reply) else reply


def text(t, tokens=10):
    return LLMReply(text=t, prompt_tokens=tokens, output_tokens=tokens, total_tokens=2 * tokens)


def calls(*pairs):
    return LLMReply(text="", function_calls=[FunctionCall(n, a, f"id{i}") for i, (n, a) in enumerate(pairs)], total_tokens=5)


def plan_for(api, h, goal=None):
    loc, g = setup_user(api, h, goal)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": g["id"]}, headers=h).json()
    api.post(f"/api/plans/{plan['id']}/accept", headers=h)
    return loc, g, plan


def test_core_features_work_without_gemini(api, user_headers):
    h = user_headers
    _, _, plan = plan_for(api, h)
    assert api.get("/api/assistant/status", headers=h).json()["available"] is False
    r = api.post("/api/assistant/chat", json={"messages": [{"role": "user", "text": "hi"}]}, headers=h)
    assert r.status_code == 503 and "GEMINI_API_KEY" in r.json()["detail"]
    ex = api.post("/api/assistant/explain", json={"plan_id": plan["id"]}, headers=h).json()
    assert ex["source"] == "deterministic" and ex["text"]
    sid = plan["sessions"][0]["id"]
    prop = api.post("/api/assistant/propose-change", json={"request": {"kind": "move_session", "session_id": sid, "criterion": "later"}}, headers=h)
    assert prop.status_code == 201 and prop.json()["requires_confirmation"]


def test_chat_runs_real_tools_and_reports_their_numbers(api, user_headers):
    h = user_headers
    plan_for(api, h)

    def final(messages):
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        forecast = next(m["response"] for m in tool_msgs if m["name"] == "get_weather_forecast")
        rain = forecast["hours"][0]["rain_chance_pct"]
        return text(f"Rain chance is {rain}% for the next hour.")

    fake = FakeLLM(calls(("get_weather_forecast", {}), ("get_radar_nowcast", {})), final)
    llm.set_provider(fake)
    r = api.post("/api/assistant/chat", json={"messages": [{"role": "user", "text": "Will it rain during my run?"}]}, headers=h).json()
    assert r["reply"] == "Rain chance is 10% for the next hour."  # 10% comes from the FIXTURE forecast via the tool
    assert [t["tool"] for t in r["tool_calls"]] == ["get_weather_forecast", "get_radar_nowcast"]
    radar = next(m for m in fake.seen[1]["messages"] if m.get("name") == "get_radar_nowcast")["response"]
    assert radar["available"] is False
    assert len(fake.seen[0]["tools"]) == 14
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.auth_subject == h["X-User-Id"]))
        rows = db.scalars(select(LlmUsage).where(LlmUsage.user_id == user.id)).all()
        assert len(rows) == 2 and all(r.status == "ok" for r in rows) and sum(r.total_tokens for r in rows) == 25


def test_invalid_tool_arguments_are_rejected_not_executed(api, user_headers):
    h = user_headers
    plan_for(api, h)
    fake = FakeLLM(calls(("rank_candidates", {"limit": 999}), ("no_such_tool", {})), text("Sorry."))
    llm.set_provider(fake)
    r = api.post("/api/assistant/chat", json={"messages": [{"role": "user", "text": "rank"}]}, headers=h).json()
    assert [t["ok"] for t in r["tool_calls"]] == [False, False]
    responses = [m["response"] for m in fake.seen[1]["messages"] if m["role"] == "tool"]
    assert responses[0]["error"] == "invalid arguments" and "unknown tool" in responses[1]["error"]


def test_no_warmer_time_is_reported_not_invented(api, user_headers, fixture_weather):
    h = user_headers

    def flat(dt, v):  # same temperature all day, so no window is warmer than another
        v.update(temp_c=14.0, feelslike_c=13.0)

    fixture_weather.forecast = make_forecast(datetime.now(ZoneInfo(TZ)).date(), 3, override=flat)
    _, _, plan = plan_for(api, h, {"duration_minutes": 30, "sessions_per_week": 1})
    sid = plan["sessions"][0]["id"]
    r = api.post("/api/assistant/propose-change", json={"request": {"kind": "move_session", "session_id": sid, "criterion": "warmer"}}, headers=h)
    assert r.status_code == 409 and "No warmer time" in r.json()["detail"]


def test_move_to_warmer_time_is_proposed_then_confirmed(api, user_headers):
    h = user_headers
    loc, g = setup_user(api, h, {"duration_minutes": 30, "sessions_per_week": 1})
    api.put(f"/api/locations/{loc['id']}/preferences",
            json={"preferred": {"preferred_times": ["morning"], "time_weight": 5.0}}, headers=h)  # plan lands on a cool morning
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": g["id"]}, headers=h).json()
    api.post(f"/api/plans/{plan['id']}/accept", headers=h)
    session = plan["sessions"][0]
    weekday = datetime.fromisoformat(session["start"]).strftime("%A").lower()
    fake = FakeLLM(calls(("propose_schedule_change", {"kind": "move_session", "session_weekday": weekday, "criterion": "warmer"})),
                   text("I found a warmer time. Confirm it in the app to apply it."))
    llm.set_provider(fake)
    r = api.post("/api/assistant/chat", json={"messages": [{"role": "user", "text": f"Move my {weekday} run to a warmer time"}]}, headers=h).json()
    assert r["proposals"], r["tool_calls"]
    (prop,) = r["proposals"]
    assert prop["status"] == "pending"
    before, after = prop["payload"]["before"], prop["payload"]["after"]
    assert after["feels_like_c"] > before["feels_like_c"]
    # nothing changed yet
    assert api.get(f"/api/plans/{plan['id']}", headers=h).json()["sessions"][0]["candidate_id"] == session["candidate_id"]
    done = api.post(f"/api/assistant/proposals/{prop['id']}/confirm", headers=h).json()
    assert done["status"] == "applied"
    moved = api.get(f"/api/plans/{plan['id']}", headers=h).json()["sessions"][0]
    assert moved["candidate_id"] == after["candidate_id"] and moved["locked"]
    assert api.post(f"/api/assistant/proposals/{prop['id']}/confirm", headers=h).status_code == 409  # single use


def test_proposals_are_revalidated_at_confirmation(api, user_headers):
    h = user_headers
    loc, goal, plan = plan_for(api, h)
    sid = plan["sessions"][0]["id"]
    prop = api.post("/api/assistant/propose-change", json={"request": {"kind": "move_session", "session_id": sid, "criterion": "later"}}, headers=h).json()
    new = api.post(f"/api/plans/{plan['id']}/refresh", headers=h).json()
    api.post(f"/api/plans/{new['id']}/accept", headers=h)  # the old plan is now superseded
    r = api.post(f"/api/assistant/proposals/{prop['id']}/confirm", headers=h)
    assert r.status_code == 409 and "replaced" in r.json()["detail"]


def test_parse_preferences_drops_unquoted_values_and_only_proposes(api, user_headers):
    h = user_headers
    setup_user(api, h)
    message = "I want three 30-minute runs a week, and nothing if rain is above 30%."
    parsed = {
        "activity": "run", "activity_quote": "runs",
        "duration_minutes": 30, "duration_quote": "30-minute",
        "sessions_per_week": 3, "sessions_per_week_quote": "three 30-minute runs a week",
        "max_rain_chance": 30, "rain_quote": "rain is above 30%",
        "max_wind_kph": 15, "wind_quote": "wind under 15 kph",  # invented: not in the message
        "hard_constraints": ["nothing if rain is above 30%", "never before 6am"],
        "clarifications_needed": ["What time of day do you prefer?"],
    }
    fake = FakeLLM(text(json.dumps(parsed)))
    llm.set_provider(fake)
    r = api.post("/api/assistant/parse-preferences", json={"text": message}, headers=h).json()
    assert "max_wind_kph" not in r["parsed"] and {"field": "max_wind_kph", "reason": "not supported by the user's words"} in r["dropped"]
    assert r["parsed"]["hard_constraints"] == ["nothing if rain is above 30%"]
    assert r["clarifications_needed"] and r["defaults_applied"] == []
    assert {p["kind"] for p in r["proposals"]} == {"update_goal", "update_preferences"}
    assert fake.seen[0]["json_schema"]["properties"]["duration_minutes"]["type"] == "integer"
    loc = api.get("/api/locations", headers=h).json()[0]
    assert api.get(f"/api/locations/{loc['id']}/preferences", headers=h).json()["limits"]["max_rain_chance"] == 40  # unchanged
    pid = next(p["id"] for p in r["proposals"] if p["kind"] == "update_preferences")
    api.post(f"/api/assistant/proposals/{pid}/confirm", headers=h)
    assert api.get(f"/api/locations/{loc['id']}/preferences", headers=h).json()["limits"]["max_rain_chance"] == 30


def test_parse_feedback_creates_a_proposed_observation(api, user_headers):
    h = user_headers
    _, _, plan = plan_for(api, h, {"duration_minutes": 30, "sessions_per_week": 1})
    session = plan["sessions"][0]
    day = datetime.fromisoformat(session["start"]).strftime("%A")
    message = f"I didn't like {day}'s run in the morning because it was too windy."
    llm.set_provider(FakeLLM(text(json.dumps({
        "category": "weather", "sentiment": "negative", "sentiment_quote": "didn't like",
        "time_of_day": "morning", "time_quote": "in the morning",
        "environmental_factor": "wind", "factor_quote": "too windy",
        "activity": "run", "activity_quote": "run",
        "session_reference": day, "reference_quote": day,
    }))))
    r = api.post("/api/assistant/parse-feedback", json={"text": message}, headers=h).json()
    assert r["status"] == "proposed" and r["session_id"] == session["id"]
    assert r["structured"]["environmental_factor"] == "wind" and r["structured"]["sentiment"] == "negative"
    decided = api.post(f"/api/assistant/observations/{r['observation_id']}/confirm", headers=h).json()
    assert decided["status"] == "confirmed"


def test_record_feedback_tool_needs_confirmation_before_it_counts(api, user_headers):
    h = user_headers
    _, _, plan = plan_for(api, h)
    sid = plan["sessions"][0]["id"]
    llm.set_provider(FakeLLM(calls(("record_user_feedback", {"session_id": sid, "rating": 4, "user_words": "loved it"})), text("Noted.")))
    api.post("/api/assistant/chat", json={"messages": [{"role": "user", "text": "loved it"}]}, headers=h)
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.auth_subject == h["X-User-Id"]))
        assert db.scalars(select(Feedback).where(Feedback.user_id == user.id)).all() == []


def test_explanation_guard_rejects_invented_numbers(api, user_headers):
    h = user_headers
    _, _, plan = plan_for(api, h)
    llm.set_provider(FakeLLM(text("Your runs avoid the 73% storm at 4 PM.")))
    r = api.post("/api/assistant/explain", json={"plan_id": plan["id"]}, headers=h).json()
    assert r["source"] == "deterministic" and "73" in r["guard"]
    s0 = plan["sessions"][0]
    rain = int(s0["weather"]["chance_of_rain"])
    llm.set_provider(FakeLLM(text(f"Your first run has only a {rain}% chance of rain.")))
    ok = api.post("/api/assistant/explain", json={"plan_id": plan["id"]}, headers=h).json()
    assert ok["source"] == "gemini"


def test_gemini_failures_surface_as_503_and_are_logged(api, user_headers):
    h = user_headers

    class Broken:
        model = "fake-model"

        def generate(self, **_):
            raise llm.AssistantUnavailable("Gemini returned 402: credits depleted")

    llm.set_provider(Broken())
    r = api.post("/api/assistant/chat", json={"messages": [{"role": "user", "text": "hi"}]}, headers=h)
    assert r.status_code == 503 and "402" in r.json()["detail"]
    usage = api.get("/api/assistant/usage", headers=h).json()["by_purpose"]
    assert usage == [{"purpose": "chat", "status": "error", "calls": 1, "total_tokens": 0, "avg_latency_ms": usage[0]["avg_latency_ms"]}]


def test_rate_limit(api, user_headers, monkeypatch):
    from backend.config import get_settings

    monkeypatch.setattr(get_settings(), "assistant_rate_limit_per_minute", 2)
    llm.set_provider(FakeLLM(text("a"), text("b"), text("c")))
    body = {"messages": [{"role": "user", "text": "hi"}]}
    codes = [api.post("/api/assistant/chat", json=body, headers=user_headers).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_request_validation(api, user_headers):
    llm.set_provider(FakeLLM())
    assert api.post("/api/assistant/chat", json={"messages": []}, headers=user_headers).status_code == 422
    assert api.post("/api/assistant/chat", json={"messages": [{"role": "model", "text": "x"}]}, headers=user_headers).status_code == 422
    assert api.post("/api/assistant/chat", json={"messages": [{"role": "user", "text": "x" * 5000}]}, headers=user_headers).status_code == 422
    assert api.post("/api/assistant/chat", json={"messages": [{"role": "user", "text": "x"}]}).status_code == 401


def test_tool_schemas_are_inline_and_non_nullable():
    for decl in tools.declarations():
        dumped = json.dumps(decl)
        assert "$ref" not in dumped and '"null"' not in dumped, decl["name"]


def test_gemini_provider_contents_preserve_raw_model_turns():
    """Converts our messages to SDK Content without calling the API (no network)."""
    from google.genai import types

    provider = llm.GeminiProvider("not-a-real-key", "gemini-3.8-flash", 5)
    raw = types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(name="get_exercise_goals", args={}), thought_signature=b"sig")])
    contents = provider._contents([
        {"role": "user", "text": "goals?"},
        {"role": "model", "text": "", "raw": raw},
        {"role": "tool", "name": "get_exercise_goals", "response": {"goals": []}},
        {"role": "tool", "name": "get_user_preferences", "response": {"x": 1}},
    ])
    assert contents[1] is raw  # thought signature preserved
    assert len(contents) == 3 and len(contents[2].parts) == 2 and contents[2].parts[0].function_response.name == "get_exercise_goals"


def test_tools_never_expose_calendar_details(api, user_headers):
    h = user_headers
    setup_user(api, h)
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.auth_subject == h["X-User-Id"]))
        out = tools.run(tools.ToolContext(db, user, []), "get_calendar_availability", {"days": 3})
    assert set(out) == {"weekly_availability", "commitments", "google_calendar", "calendar_busy"}
    assert all(set(b) == {"from", "to"} for b in out["calendar_busy"])


def test_parse_goals_multi_activity_quote_verified_and_confirmed(api, user_headers):
    h = user_headers
    setup_user(api, h)  # existing goal: run
    message = "I want to play tennis twice a week, tennis matters most, and run 4 times. Maybe kayaking too."
    parsed = {"goals": [
        {"activity": "tennis", "activity_quote": "play tennis", "sessions_per_week": 2, "sessions_per_week_quote": "twice a week",
         "priority": "high", "priority_quote": "tennis matters most"},
        {"activity": "run", "activity_quote": "run 4 times", "sessions_per_week": 4, "sessions_per_week_quote": "run 4 times",
         "duration_minutes": 50, "duration_quote": "50 minute runs"},  # invented duration
        {"activity": "kayaking", "activity_quote": "kayaking"},
        {"activity": "golf", "activity_quote": "golf on sundays"},  # not in the message at all
    ], "clarifications_needed": ["How long should kayaking sessions be?"]}
    llm.set_provider(FakeLLM(text(json.dumps(parsed))))
    r = api.post("/api/assistant/parse-goals", json={"text": message}, headers=h).json()
    acts = {g["activity"]: g for g in r["goals"]}
    assert set(acts) == {"tennis", "run", "kayaking"}  # golf dropped (unquoted)
    assert acts["tennis"] == {"activity": "tennis", "sessions_per_week": 2, "priority": 3}
    assert "duration_minutes" not in acts["run"]
    kinds = sorted(p["kind"] for p in r["proposals"])
    assert kinds == ["create_goal", "create_goal", "update_goal"]
    assert len(api.get("/api/goals", headers=h).json()) == 1  # nothing applied yet
    for p in r["proposals"]:
        assert api.post(f"/api/assistant/proposals/{p['id']}/confirm", headers=h).json()["status"] == "applied"
    goals = {g["activity"]: g for g in api.get("/api/goals", headers=h).json()}
    assert goals["tennis"]["priority"] == 3 and goals["tennis"]["sessions_per_week"] == 2
    assert goals["run"]["sessions_per_week"] == 4 and goals["kayaking"]["activity_label"] == "Kayaking"


def test_assistant_tools_never_see_calendar_titles(api, user_headers):
    """Imported event titles stay out of every tool result the model can read."""
    from backend.services.assistant import tools

    h = user_headers
    setup_user(api, h)
    api.post("/api/availability/exceptions", json={"date": "2030-01-02", "start_local": "09:00", "end_local": "10:00",
                                                   "kind": "blocked", "note": "Therapy appointment"}, headers=h)
    from backend.db import SessionLocal
    from backend.models import AvailabilityException, User
    from sqlalchemy import select

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.auth_subject == h["X-User-Id"]))
        db.add(AvailabilityException(user_id=user.id, date=__import__("datetime").date(2030, 1, 3), start_local="09:00",
                                     end_local="10:00", kind="blocked", source="google", title="Secret interview",
                                     start_epoch=1893650400, end_epoch=1893654000))
        db.commit()
        ctx = tools.ToolContext(db, user, [])
        blob = json.dumps([tools.run(ctx, name, {}) for name in ("get_calendar_availability", "get_user_preferences", "get_exercise_goals")],
                          default=str)
    assert "Secret interview" not in blob and "Therapy appointment" not in blob
