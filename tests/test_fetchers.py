"""Weather, air quality and commute, against replies shaped like the real services'."""
from datetime import datetime

import pytest

import data
import pages
import work_display

ROUTE = {"summary": {"travelTimeInSeconds": 1510, "trafficDelayInSeconds": 0, "lengthInMeters": 16093},
         "guidance": {"instructions": [{"roadNumbers": ["Main St"]}, {"roadNumbers": ["NJ-4", "I-95"]},
                                       {"roadNumbers": ["I-95"]}, {"roadNumbers": ["US-1"]}]}}


class Reply:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body

    def raise_for_status(self):
        pass


@pytest.fixture
def web(monkeypatch):
    """Answers requests by the first matching piece of the URL, and records them."""
    class Web:
        replies = {}
        calls = []

    def get(url, params=None, **kwargs):
        Web.calls.append((url, params or {}))
        body = next(body for part, body in Web.replies.items() if part in url)
        if isinstance(body, Exception):
            raise body
        return Reply(body)
    Web.replies, Web.calls = {}, []
    monkeypatch.setattr(data.requests, "get", get)
    return Web


@pytest.fixture
def store(cfg, monkeypatch):
    monkeypatch.setattr(pages, "in_commute_window", lambda c: True)
    return data.DataStore(cfg)


def found(lat, lon):
    return {"results": [{"position": {"lat": lat, "lon": lon}}]}


def with_delay(seconds):
    return {"routes": [{**ROUTE, "summary": {**ROUTE["summary"], "trafficDelayInSeconds": seconds}}]}


def test_clear_commute(web, store):
    web.replies = {"geocode": found(40.0, -74.0), "calculateRoute": with_delay(0)}
    result = data.fetch_commute(store)
    assert len(result["routes"]) == 1
    route = result["routes"][0]
    assert (route["duration_text"], route["via_text"]) == ("25 min", "via Main St & I-95")
    store.commute.set(result)
    page = pages.build_commute_page(store)
    assert [line["text"] for line in page["lines"]] == ["Work → Home", "25 min", "via Main St & I-95"]
    data.fetch_commute(store)
    assert sum("geocode" in url for url, _ in web.calls) == 2   # addresses are looked up once


def test_delayed_commute_with_waypoint_names_the_cause(web, store):
    store.cfg["addresses"]["waypoint"] = "School"
    web.replies = {
        "geocode": found(40.0, -74.0), "calculateRoute": with_delay(660),
        "incidentDetails": {"incidents": [{"properties": {"iconCategory": c}} for c in (6, 9)]}}
    store.commute.set(data.fetch_commute(store))
    page = pages.build_commute_page(store)
    assert len(page["lines"]) == 6
    assert page["lines"][2] == {"text": "+11 min (road work)", "size": 0, "color": "red"}


def test_failing_incident_lookup_does_not_lose_the_commute(web, store):
    web.replies = {"geocode": found(40.0, -74.0), "calculateRoute": with_delay(300),
                   "incidentDetails": OSError("down")}
    assert "cause" not in data.fetch_commute(store)["routes"][0]


def test_log_never_contains_the_home_address(web, store, capsys):
    store.cfg["addresses"]["home"] = "12 Private Lane"
    web.replies = {"geocode": {"results": []}}
    with pytest.raises(ValueError) as info:
        data.fetch_commute(store)
    print(work_display._describe(info.value))
    web.replies = {"geocode": found(41.234567, -73.7654321), "calculateRoute": with_delay(0)}
    data.fetch_commute(store)
    log = capsys.readouterr().out
    assert "home address not found" in log
    assert "Private" not in log and "41.23" not in log and "73.76" not in log


def test_weather_request_uses_the_configured_place(web, store):
    web.replies = {"open-meteo.com/v1/forecast": {"current": {}}}
    assert data.fetch_weather(store) == {"current": {}}
    params = web.calls[0][1]
    assert (params["latitude"], params["timezone"]) == (40.0, "America/New_York")


def test_air_quality_for_this_hour(web, store, monkeypatch):
    monkeypatch.setattr(data, "local_now", lambda cfg: datetime(2026, 12, 29, 9, 41))
    hours = [f"2026-12-29T{h:02}:00" for h in range(24)]
    web.replies = {"air-quality": {"hourly": {"time": hours, "us_aqi": list(range(0, 240, 10))}}}
    assert data.fetch_aqi(store)["aqi"] == 90
    web.replies["air-quality"]["hourly"]["us_aqi"][9] = None
    assert data.fetch_aqi(store) == {"aqi": None}
    web.replies["air-quality"]["hourly"] = {}
    assert data.fetch_aqi(store) == {"aqi": None}


def test_unset_location_and_commute_explain_themselves(cfg, monkeypatch):
    monkeypatch.setattr(pages, "in_commute_window", lambda c: True)
    cfg["location"].update(lat=0, lon=0)
    cfg["api_keys"]["tomtom"] = ""
    cfg["addresses"]["work"] = " "
    store = data.DataStore(cfg)
    assert pages.build_weather_page(store)["lines"][0]["text"] == "Location not set"
    assert pages.build_commute_page(store)["lines"][1]["text"] == "TomTom key, addresses missing"
    monkeypatch.setattr(pages, "in_commute_window", lambda c: False)
    assert pages.build_commute_page(store) is None
