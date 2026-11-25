from types import SimpleNamespace

from backend.services import ics


def make_plan(explanation="Dry, 14°C; light wind, low rain", provisional=False):
    candidate = SimpleNamespace(start_epoch=1_780_000_000, end_epoch=1_780_001_800, display={"provisional": provisional})
    session = SimpleNamespace(id=7, candidate=candidate, explanation=explanation)
    return SimpleNamespace(id=3, sessions=[session], goal=SimpleNamespace(activity="run"), location=SimpleNamespace(name="Seattle, WA"))


def test_ics_structure_crlf_and_escaping():
    text = ics.plan_to_ics(make_plan())
    assert text.startswith("BEGIN:VCALENDAR\r\n") and text.endswith("END:VCALENDAR\r\n")
    assert "\n" not in text.replace("\r\n", "")
    assert "LOCATION:Seattle\\, WA" in text
    assert "DESCRIPTION:Dry\\, 14°C\\; light wind\\, low rain" in text
    assert "UID:session-7-plan-3@fieldday.local" in text
    assert "DTSTART:20260528T202640Z" in text and "STATUS:CONFIRMED" in text


def test_ics_marks_tentative_sessions_and_folds_long_lines():
    text = ics.plan_to_ics(make_plan(explanation="x" * 200, provisional=True))
    assert "STATUS:TENTATIVE" in text
    for line in text.split("\r\n"):
        assert len(line.encode("utf-8")) <= 75
