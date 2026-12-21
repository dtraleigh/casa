"""Talking to leoandjen's video API (spec R3). A stub until step 6.

leoandjen's `GET api/options/` isn't built yet, so `options()` returns empty
lists with `connected` False. The details page then says so, and albums and
tags can only be typed as new names. That's safe: at Publish, leoandjen
matches each name against its existing albums and tags, ignoring case, and
uses the existing one where there is one. No leoandjen id is ever made up
here, so nothing typed now can end up linked to the wrong album.
"""


def options():
    """leoandjen's albums, tags and quick locations, for the details form.

        {"connected": bool, "error": str,
         "albums": [{"id": 3, "name": "Christmas"}, ...],
         "tags": [{"id": 7, "name": "Beach"}, ...],
         "locations": [{"label": "Home", "lat": "35.780327", "lon": "-78.628655"}, ...]}
    """
    return {"connected": False, "error": "", "albums": [], "tags": [], "locations": []}
