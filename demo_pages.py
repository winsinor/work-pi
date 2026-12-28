"""Sample pages for the layout editor's preview, one per page variant."""
from __future__ import annotations

_DEMO_BG = [[18, 44, 92], [44, 92, 158]]

DEMO_PAGES: dict = {
    "forecast": {
        "_name": "forecast",
        "title": "Forecast",
        "bg": _DEMO_BG,
        "lines": [
            {"text": "72°F",                  "size": 3, "color": "white"},
            {"text": "Partly Cloudy",          "size": 1, "color": "white",    "left_align": True},
            {"text": "Hi 78°  Lo 61°",         "size": 1, "color": "cyan",     "left_align": True},
            {"text": "20% chance of rain",     "size": 1, "color": "white",    "left_align": True},
            {"text": "Hum: 65%",               "size": 0, "color": "cyan",     "left_align": True},
            {"text": "8mph W",                 "size": 0, "color": "white",    "left_align": True},
            {"text": "becoming sunny later",   "size": 0, "color": "darkgrey", "left_align": True},
        ],
        "hourly_grid": [
            {"label": "1pm", "temp": "70°", "rain": "15%", "rain_color": "white"},
            {"label": "3pm", "temp": "72°", "rain": "10%", "rain_color": "white"},
            {"label": "5pm", "temp": "71°", "rain": "5%",  "rain_color": "darkgrey"},
            {"label": "7pm", "temp": "68°", "rain": "0%",  "rain_color": "darkgrey"},
            {"label": "9pm", "temp": "65°", "rain": "0%",  "rain_color": "darkgrey"},
        ],
        "weather_icon": "partly_cloudy",
        "aqi_overlay": {"value": 42, "color": "green"},
    },
    "forecast_stale": {
        "_name": "forecast",
        "title": "Forecast",
        "bg": _DEMO_BG,
        "lines": [
            {"text": "72°F",                  "size": 3, "color": "white"},
            {"text": "Partly Cloudy",          "size": 1, "color": "white",    "left_align": True},
            {"text": "Hi 78°  Lo 61°",         "size": 1, "color": "cyan",     "left_align": True},
            {"text": "20% chance of rain",     "size": 1, "color": "white",    "left_align": True},
            {"text": "Hum: 65%",               "size": 0, "color": "cyan",     "left_align": True},
            {"text": "8mph W",                 "size": 0, "color": "white",    "left_align": True},
            {"text": "becoming sunny later",   "size": 0, "color": "darkgrey", "left_align": True},
        ],
        "hourly_grid": [
            {"label": "1pm", "temp": "70°", "rain": "15%", "rain_color": "white"},
            {"label": "3pm", "temp": "72°", "rain": "10%", "rain_color": "white"},
            {"label": "5pm", "temp": "71°", "rain": "5%",  "rain_color": "darkgrey"},
            {"label": "7pm", "temp": "68°", "rain": "0%",  "rain_color": "darkgrey"},
            {"label": "9pm", "temp": "65°", "rain": "0%",  "rain_color": "darkgrey"},
        ],
        "weather_icon": "partly_cloudy",
        "aqi_overlay": {"value": 42, "color": "green"},
        "stale": True,
    },
    "calendar": {
        "_name": "calendar",
        "title": "Calendar",
        # Urgency vignette (~15 min out — warm; see pages._ramp / _WARM_VIG).
        "bg_vignette": [[160, 62, 29], [0, 0, 0]],
        "lines": [
            {"text": "Design Review",          "color": "white", "wrap": True},
            {"text": "in 15 min",              "size": 3, "color": "red"},
            {"text": "2:00 - 3:00 PM",         "size": 1, "color": "grey"},
            {"text": "Conference Room A",       "size": 0, "color": "grey"},
            {"text": "Then: 1:1 with Manager", "color": "grey"},
        ],
    },
    "calendar_empty": {
        "_name": "calendar_empty",
        "title": "Calendar",
        "bg": _DEMO_BG,   # empty state falls back to the shared sky gradient
        "lines": [
            {"text": "No upcoming",             "size": 1, "color": "darkgrey"},
            {"text": "events today",            "size": 1, "color": "darkgrey"},
            {"text": "Next: Electrical Meeting","color": "white"},
            {"text": "Mon. 9:00 - 10:00 AM",   "size": 1, "color": "grey"},
            {"text": "Then: Team Standup",      "color": "grey"},
            {"text": "Tue. 8:30 - 8:45 AM",    "size": 1, "color": "grey"},
        ],
    },
    "commute": {
        "_name": "commute",
        "title": "Commute Home",
        # Traffic vignette (~+8 min on the worst route — warm; see pages._ramp).
        "bg_vignette": [[159, 66, 28], [0, 0, 0]],
        "lines": [
            {"text": "Work → Home",              "size": 1, "color": "white"},
            {"text": "24 min",                   "size": 2, "color": "green"},
            {"text": "Via I-95",                 "size": 0, "color": "darkgrey"},
            {"text": "Work → Waypoint → Home",   "size": 1, "color": "white"},
            {"text": "31 min",                   "size": 2, "color": "yellow"},
            {"text": "+8 min (traffic)",          "size": 0, "color": "yellow"},
        ],
    },
    "wfh": {
        "_name": "wfh",
        "title": "Working From Home",
        "lines": [{"text": "Working From Home", "size": 3, "color": "white"}],
    },
    "ooo": {
        "_name": "ooo",
        "title": "Out of Office",
        "lines": [
            {"text": "Out of Office",        "size": 3, "color": "white"},
            {"text": "Returning Mon Jan 20", "size": 1, "color": "cyan"},
        ],
    },
    "travel": {
        "_name": "travel",
        "title": "Traveling for Work",
        "lines": [
            {"text": "Traveling for Work", "size": 3, "color": "white"},
            {"text": "(Brighton, MI)",    "size": 2, "color": "cyan"},
            {"text": "Returning Mon Jan 20", "size": 1, "color": "cyan"},
        ],
    },
    "holiday": {
        "_name": "holiday",
        "title": "Holiday",
        "lines": [{"text": "Martin Luther King Day", "size": 3, "color": "white"}],
    },
    "spotify": {
        "_name":       "spotify",
        "title":       "Now Playing",
        "track":       "A Really Long Song Title That Will Scroll Across The Screen",
        "artist":      "Artist Name",
        "album":       "Album Name",
        "source":      "spotify",
        "art":         None,
        "progress_ms": 75000,
        "duration_ms": 210000,
    },
}
