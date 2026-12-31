import asyncio
import json
import logging
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Give up on the games that are still waiting when nothing at all has arrived for this long.
STALL_TIMEOUT_SECONDS = 5 * 60

SECONDS_IN_A_DAY = 86400
MIN_CACHE_AGE_DAYS = 7

PlayState = Tuple[Optional[int], Optional[int]]  # last played, minutes played


class StatsCache:
    """Unlocked achievements per game, with a separate wait for each of them."""

    _VERSION = 1

    def __init__(self):
        self._achievements: Dict[str, List[Dict[str, Any]]] = {}
        self._confirmed: Dict[str, Tuple[PlayState, float]] = {}  # what the game looked like when Steam answered
        self._requested: Dict[str, PlayState] = {}
        self._waiting: Dict[str, asyncio.Event] = {}
        self._failed: set = set()
        self._last_progress = time.monotonic()
        self._modified = False

    # importing

    def needs_import(self, game_id: str, play_state: PlayState) -> bool:
        """Whether a game's achievements may have changed since Steam last sent them."""
        confirmed = self._confirmed.get(game_id)
        if confirmed is None:
            return True
        confirmed_state, confirmed_at = confirmed
        # Spread the periodic check over a week, so it doesn't hit the whole library in one sync.
        max_age = (MIN_CACHE_AGE_DAYS + int(game_id) % 7) * SECONDS_IN_A_DAY
        return confirmed_state != play_state or not 0 <= time.time() - confirmed_at < max_age

    def start_import(self, games: Dict[str, PlayState]) -> None:
        self._last_progress = time.monotonic()
        self._requested.update(games)
        for game_id in games:
            self._failed.discard(game_id)
            self._waiting.setdefault(game_id, asyncio.Event())

    @property
    def pending_game_ids(self) -> List[str]:
        return list(self._waiting)

    def update(self, game_id: str, achievements: List[Dict[str, Any]]) -> None:
        self._achievements[game_id] = achievements
        if game_id in self._requested:
            self._confirmed[game_id] = (self._requested.pop(game_id), time.time())
        self._failed.discard(game_id)
        self._modified = True
        self._finish(game_id)

    def fail(self, game_ids: Iterable[str]) -> None:
        """Release waiting games without an answer. Achievements confirmed earlier are kept."""
        for game_id in list(game_ids):
            self._requested.pop(game_id, None)
            self._failed.add(game_id)
            self._finish(game_id)

    def _finish(self, game_id: str) -> None:
        self._last_progress = time.monotonic()
        event = self._waiting.pop(game_id, None)
        if event is not None:
            event.set()

    # reading

    async def wait_for(self, game_id: str) -> bool:
        """Wait until a game is imported. False means that Steam gave no answer for it."""
        while True:
            event = self._waiting.get(game_id)
            if event is None:
                return game_id not in self._failed
            remaining = self._last_progress + STALL_TIMEOUT_SECONDS - time.monotonic()
            if remaining <= 0:
                logger.warning("Achievements import stalled with %d game(s) pending", len(self._waiting))
                self.fail(self._waiting)
                continue
            try:
                async with asyncio.timeout(remaining):
                    await event.wait()
            except TimeoutError:
                pass

    def get(self, game_id: str) -> Optional[List[Dict[str, Any]]]:
        return self._achievements.get(game_id)

    # saving

    @property
    def modified(self) -> bool:
        return self._modified

    def dump(self, owner: str) -> str:
        """The owner identifies the Steam account, so that another account never gets these achievements."""
        self._modified = False
        games = []
        for game_id, (state, confirmed_at) in self._confirmed.items():
            achievements = [[a["id"], a["unlock_time"], a["name"]] for a in self._achievements[game_id]]
            games.append([game_id, state[0], state[1], int(confirmed_at), achievements])
        return json.dumps({"version": self._VERSION, "owner": owner, "games": games}, separators=(",", ":"))

    def loads(self, data: Optional[str], owner: str) -> None:
        self._achievements, self._confirmed = {}, {}
        if data is None:
            return
        achievements, confirmed = {}, {}
        try:
            cache = json.loads(data)
            if cache["version"] != self._VERSION or cache["owner"] != owner:
                return
            for game_id, last_played, minutes, confirmed_at, rows in cache["games"]:
                achievements[game_id] = [{"id": i, "unlock_time": t, "name": n} for i, t, n in rows]
                confirmed[game_id] = ((last_played, minutes), float(confirmed_at))
        except (ValueError, KeyError, TypeError):
            logger.exception("Cannot read the saved achievements, they will be requested again")
            return
        self._achievements, self._confirmed = achievements, confirmed
        logger.info("Loaded achievements of %d games from cache", len(confirmed))
