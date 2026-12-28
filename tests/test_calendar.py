"""Outlook calendar handling: parsing, event choice and work state."""
from datetime import date, datetime, timedelta

import pytest

import data
import pages

NOW = datetime(2026, 12, 29, 9, 0)   # a Tuesday


def vevent(summary, start, end, *extra, tz=None):
    def prop(name, v):
        if len(v) == 8:
            return f"{name};VALUE=DATE:{v}"
        return f"{name};TZID={tz}:{v}" if tz else f"{name}:{v}"
    return "\r\n".join(["BEGIN:VEVENT", f"UID:{summary}-{start}", "DTSTAMP:20260101T000000Z",
                        f"SUMMARY:{summary}", prop("DTSTART", start), prop("DTEND", end),
                        *extra, "END:VEVENT"])


@pytest.fixture
def load(cfg, monkeypatch):
    """load(events..., now=, tz=) → DataStore with that calendar fetched."""
    def _load(*events, now=NOW, tz="America/New_York"):
        cfg["location"]["timezone"] = tz
        ics = "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Microsoft//Outlook//EN",
                           *events, "END:VCALENDAR", ""])

        class Response:
            content = ics.encode()

            def raise_for_status(self):
                pass

        monkeypatch.setattr(data.requests, "get", lambda *a, **k: Response())
        monkeypatch.setattr(data, "local_now", lambda c: now)
        monkeypatch.setattr(pages, "local_now", lambda c: now)
        store = data.DataStore(cfg)
        store.calendar.set(data.fetch_calendar(store))
        return store
    return _load


def shown(store):
    page = pages.build_calendar_page(store)
    return page["_name"], [line["text"] for line in page["lines"]]


def titles(store):
    return [e["title"] for e in data.get_ics_events(store)]


# ── Time zones ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("tz,start", [
    ("Pacific Standard Time", "20261229T070000"),
    ("Central Standard Time", "20261229T090000"),
    ("Eastern Standard Time", "20261229T100000"),
    ("GMT Standard Time", "20261229T150000"),
    ("America/Los_Angeles", "20261229T070000"),
])
def test_meeting_from_any_timezone_is_shown_in_local_time(load, tz, start):
    end = start[:9] + f"{int(start[9:11]) + 1:02d}0000"
    name, lines = shown(load(vevent("Sync", start, end, tz=tz)))
    assert name == "calendar"
    assert lines[:3] == ["Sync", "in 1h", "10:00 - 11:00 AM"]


@pytest.mark.parametrize("minute", range(0, 24 * 60, 45))
def test_western_meetings_never_vanish(load, minute):
    """A Pacific meeting stays listed from any local time before it ends."""
    now = datetime(2026, 12, 29) + timedelta(minutes=minute)
    store = load(vevent("PST", "20261229T100000", "20261229T110000", tz="Pacific Standard Time"), now=now)
    assert titles(store) == ["PST"]
    assert (shown(store)[0] == "calendar") == (now < datetime(2026, 12, 29, 14, 0))   # 11:00 PST


def test_utc_and_floating_times(load):
    store = load(vevent("U", "20261229T150000Z", "20261229T160000Z"),
                 vevent("F", "20261229T120000", "20261229T123000"))
    assert [e["start_iso"] for e in data.get_ics_events(store)] == [
        "2026-12-29T10:00:00", "2026-12-29T12:00:00"]


# ── All-day events ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("start,end,tz", [
    ("20261229", "20261230", None),
    ("20261229T000000", "20261230T000000", "Eastern Standard Time"),
    ("20261229T000000", "20261230T000000", "Pacific Standard Time"),
    ("20261229T000000Z", "20261230T000000Z", None),
])
def test_all_day_forms_cover_exactly_one_day(load, start, end, tz):
    ev = vevent("PTO", start, end, tz=tz)
    assert data.get_work_state(load(ev))[0] == "OOO"
    for other in (NOW - timedelta(days=1), NOW + timedelta(days=1)):
        assert data.get_work_state(load(ev, now=other))[0] == "NORMAL"


def test_all_day_event_does_not_hide_meeting(load):
    _, lines = shown(load(vevent("Release week", "20261228", "20270101"),
                          vevent("Review", "20261229T100000", "20261229T110000")))
    assert lines[0] == "Review"


def test_all_day_event_shown_when_nothing_else(load):
    _, lines = shown(load(vevent("Release week", "20261228", "20270101")))
    assert lines[0] == "Release week"
    assert lines[2] == "Through Thu Dec 31"


# ── Choosing the event ────────────────────────────────────────────────────────

def test_long_block_in_progress_does_not_hide_next_meeting(load):
    _, lines = shown(load(vevent("Focus", "20261229T080000", "20261229T170000"),
                          vevent("1:1", "20261229T093000", "20261229T100000")))
    assert lines[:2] == ["1:1", "in 30 min"]


def test_long_meeting_that_has_not_started_is_still_next(load):
    _, lines = shown(load(vevent("Workshop", "20261229T093000", "20261229T163000"),
                          vevent("Late", "20261229T170000", "20261229T173000")))
    assert lines[0] == "Workshop"
    assert lines[4] == "Then: Late"


def test_meeting_in_progress_shows_now_and_what_follows(load):
    _, lines = shown(load(vevent("Standup", "20261229T084500", "20261229T091500"),
                          vevent("Next", "20261229T100000", "20261229T110000")))
    assert lines[:2] == ["Standup", "Now"]
    assert lines[4] == "Then: Next"


def test_countdown_matches_the_clock(load):
    ev = vevent("M", "20261229T100000", "20261229T110000")
    assert shown(load(ev, now=datetime(2026, 12, 29, 9, 55, 10)))[1][1] == "in 5 min"
    assert shown(load(ev, now=datetime(2026, 12, 29, 9, 59, 59)))[1][1] == "in 1 min"
    assert shown(load(ev, now=datetime(2026, 12, 29, 10, 0, 0)))[1][1] == "Now"


def test_cancelled_meetings_are_hidden(load):
    store = load(vevent("Canceled: Review", "20261229T100000", "20261229T110000", "STATUS:CONFIRMED"),
                 vevent("Dropped", "20261229T110000", "20261229T120000", "STATUS:CANCELLED"),
                 vevent("Kept", "20261229T120000", "20261229T130000"))
    assert titles(store) == ["Kept"]


def test_recurrence_moved_and_deleted_occurrences(load):
    store = load(
        vevent("Daily", "20261228T100000", "20261228T103000", "RRULE:FREQ=DAILY;COUNT=4",
               "EXDATE;TZID=Eastern Standard Time:20261230T100000", tz="Eastern Standard Time"),
        vevent("Daily", "20261231T140000", "20261231T143000",
               "RECURRENCE-ID;TZID=Eastern Standard Time:20261231T100000",
               tz="Eastern Standard Time").replace("Daily-20261231T140000", "Daily-20261228T100000"))
    assert [e["start_iso"] for e in data.get_ics_events(store)] == [
        "2026-12-29T10:00:00", "2026-12-31T14:00:00"]


# ── Bad input ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [
    "BEGIN:VEVENT\r\nUID:x\r\nSUMMARY:No start\r\nEND:VEVENT",
    "BEGIN:VEVENT\r\nUID:x\r\nSUMMARY:Bad\r\nDTSTART:garbage\r\nEND:VEVENT",
    "BEGIN:VEVENT\r\nUID:x\r\nSUMMARY:Bad end\r\nDTSTART:20261229T100000\r\nDTEND:nope\r\nEND:VEVENT",
])
def test_one_broken_event_does_not_hide_the_rest(load, bad):
    assert "Good" in titles(load(bad, vevent("Good", "20261229T100000", "20261229T110000")))


def test_multiline_location_becomes_one_line(load):
    store = load(vevent("M", "20261229T100000", "20261229T110000",
                        "LOCATION:12 Main St\\nSuite 4\\, Floor 2\\nDetroit"))
    assert shown(store)[1][3] == "12 Main St, Suite 4, Floor 2, Detroit"


def test_webcal_link_is_fetched_over_https(cfg, monkeypatch):
    seen = []

    class Response:
        content = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nEND:VCALENDAR\r\n"

        def raise_for_status(self):
            pass

    monkeypatch.setattr(data.requests, "get", lambda url, **k: seen.append(url) or Response())
    cfg["calendar"]["ics_url"] = "webcal://outlook.example/c.ics"
    data.fetch_calendar(data.DataStore(cfg))
    assert seen == ["https://outlook.example/c.ics"]   # and only one download


def test_sign_in_page_instead_of_calendar_is_reported(cfg, monkeypatch):
    class Response:
        content = b"<html>Sign in</html>"

        def raise_for_status(self):
            pass

    monkeypatch.setattr(data.requests, "get", lambda *a, **k: Response())
    with pytest.raises(data.CalendarError, match="not an .ics"):
        data.fetch_calendar(data.DataStore(cfg))


def test_failure_is_never_shown_as_an_empty_day(cfg):
    store = data.DataStore(cfg)
    assert "Loading" in shown(store)[1][0]
    store.calendar.error = "Check network connection"
    assert shown(store)[1] == ["Calendar unavailable", "Check network connection"]


# ── Work state ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("title,state", [
    ("PTO", "OOO"), ("Out of Office", "OOO"), ("Laptop refresh day", "NORMAL"),
    ("Traveling to Detroit", "TRAVEL"), ("WFH", "WFH"), ("Canceled: PTO", "NORMAL"),
])
def test_keywords_match_whole_word_starts(load, title, state):
    assert data.get_work_state(load(vevent(title, "20261229", "20261230")))[0] == state


def test_return_date_skips_weekend_holiday_and_back_to_back_trips(load):
    def back(*evs):
        return data.get_work_state(load(*evs))[1]
    assert back(vevent("PTO", "20261229", "20270101")) == date(2027, 1, 1)
    assert back(vevent("PTO", "20261229", "20270101"),
                vevent("Company Holiday", "20270101", "20270102")) == date(2027, 1, 4)
    assert back(vevent("Travel A", "20261229", "20261231"),
                vevent("Travel B", "20261231", "20270106")) == date(2027, 1, 6)


def test_work_state_rolls_over_without_a_new_download(load, monkeypatch):
    store = load(vevent("PTO", "20261230", "20261231"))
    assert data.get_work_state(store)[0] == "NORMAL"
    monkeypatch.setattr(data, "local_now", lambda c: NOW + timedelta(days=1))
    assert data.get_work_state(store)[0] == "OOO"
