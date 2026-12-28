"""
Overrides for game titles that GOG Galaxy needs to correctly match a Steam
library entry against its GOG catalog counterpart (and therefore to resolve
box art / cover images for cross-platform "same game" merging).

Background
----------
`get_owned_games()` in backend_steam_network.py builds each `Game.title`
from Steam's internal PICS "name" field (the app's common/back-office name).
That field is not guaranteed to match the current storefront display title,
and Galaxy's cross-platform title matching appears to require (close to)
an exact match to pull cover art from GOG's catalog for the unified entry.

Known cases so far:

- 1274570 "DEVOUR": Steam's PICS name is just "DEVOUR", but the storefront
  / marketing title (and the title used everywhere else, incl. on GOG) is
  "The Watchers: DEVOUR". Complete string mismatch -> no match -> blank
  cover.

- 238010 "Deus Ex: Human Revolution - Director's Cut": Steam's PICS name
  uses a straight apostrophe (U+0027, '), while GOG's canonical title uses
  a typographic apostrophe (U+2019, '). Visually identical, byte-different
  -> exact-match likely fails -> blank cover.

Add further entries here as they get reported/confirmed. This mirrors the
existing single-purpose hack in w3_hack.py (Witcher 3 GOTY), generalized so
we don't need a bespoke code path for every future case.

NOTE: Entries here only affect the *title* used when reporting an already
owned game. They intentionally do not change appid, license info, or
anything else.
"""

from typing import Dict

TITLE_OVERRIDES: Dict[str, str] = {
    "1274570": "The Watchers: DEVOUR",
    "238010": "Deus Ex: Human Revolution - Director\u2019s Cut",
}


def get_display_title(app_id: str, fallback_title: str) -> str:
    """Return the corrected/canonical title for a given Steam app id, if
    one is known, otherwise return the title as reported by Steam."""
    return TITLE_OVERRIDES.get(app_id, fallback_title)