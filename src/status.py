"""Tells the user what the plugin is doing.

Galaxy has no way for a plugin to show its own text in the main window, so the
messages go to a small text file and, unless switched off, to Windows notifications.
"""
import datetime
import logging
import pathlib
import time
from typing import Callable, Collection, Dict, List, Optional, Set

from settings import settings_path

logger = logging.getLogger(__name__)

KEEP_LINES = 500
RETRY_SECONDS = 20

# Steam's name for a type -> singular and plural, in the order they are listed. The rest are "others".
TYPE_NAMES = {
    "demo": ("demo", "demos"),
    "beta": ("playtest", "playtests"),
    "music": ("soundtrack", "soundtracks"),
    "video": ("video", "videos"),
    "tool": ("tool", "tools"),
}


def count(number: int, singular: str, plural: str) -> str:
    return f"{number} {singular if number == 1 else plural}"


def join(parts: List[str]) -> str:
    return " and ".join([", ".join(parts[:-1]), parts[-1]] if len(parts) > 1 else parts)


def ignored_text(skipped: Dict[str, int]) -> str:
    parts = [count(skipped[type_], *names) for type_, names in TYPE_NAMES.items() if skipped.get(type_)]
    others = sum(number for type_, number in skipped.items() if type_ not in TYPE_NAMES)
    if others:
        parts.append(count(others, "other", "others"))
    return f" Ignored {join(parts)}." if parts else ""


def import_text(games: int, skipped: Dict[str, int]) -> str:
    total = games + sum(skipped.values())
    return f"Imported {games} of {count(total, 'item', 'items')}.{ignored_text(skipped)}"


def found_text(games: int, skipped: Dict[str, int]) -> str:
    """For the sign-in window, which closes before the import starts."""
    ignored = ignored_text(skipped).replace(" Ignored ", " Ignoring ")
    return f"Found {count(games, 'game', 'games')} to import.{ignored}"


def duration_text(seconds: float) -> str:
    if seconds < 60:
        return count(max(round(seconds), 1), "second", "seconds")
    minutes = round(seconds / 60)
    if minutes < 60:
        return count(minutes, "minute", "minutes")
    hours, minutes = divmod(minutes, 60)
    return count(hours, "hour", "hours") + (f" and {count(minutes, 'minute', 'minutes')}" if minutes else "")


def status_path() -> Optional[pathlib.Path]:
    path = settings_path()
    return path.with_name("status.txt") if path is not None else None


class StatusReporter:
    def __init__(self, notify: Optional[Callable[[str, bool], None]] = None):
        """notify shows a pop-up with a text. Its second argument tells whether it is a warning."""
        self._notify = notify
        self._day: Optional[datetime.date] = None
        self._can_write = True
        self._games: Optional[Set[str]] = None  # as last reported in this session
        self._announce_import: Optional[str] = None  # how the next import's message starts
        self._outage_since: Optional[float] = None
        self._was_connected = False
        self._sign_in_needed = False

    # what happened

    def started(self, version: str):
        path = status_path()
        try:
            if path is not None and path.exists():
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                if len(lines) > KEEP_LINES:
                    path.write_text("".join(lines[-KEEP_LINES:]), encoding="utf-8")
        except OSError as error:
            logger.warning("Cannot shorten the status file: %s", type(error).__name__)
        self._log(f"Steam plugin {version} started")

    def login_unlocked(self, protection: str):
        self._log(f"Saved login unlocked with {protection}")

    def login_unreadable(self):
        self._needs_sign_in("Your saved Steam login can't be read.")

    def login_refused(self):
        self._needs_sign_in("Steam no longer accepts your saved login.")

    def _needs_sign_in(self, reason: str):
        if not self._sign_in_needed:
            self._sign_in_needed = True
            self._outage_since = None
            self._announce(f"{reason} Reconnect Steam in Galaxy's settings.", warning=True)

    def signed_in(self, with_saved_login: bool):
        """The pop-up waits for the library, so that there is one instead of two."""
        text = "Signed in to Steam with your saved login." if with_saved_login else "Signed in to Steam."
        self._log(text)
        self._sign_in_needed = False
        self._was_connected = True
        self._games = None
        self._announce_import = text

    def summary_shown(self):
        """The sign-in window already told how many games there are."""
        self._announce_import = None

    def library_imported(self, games: Collection[str], skipped: Dict[str, int]):
        text = import_text(len(games), skipped)
        if self._games is None:
            self._log(text)
            if self._announce_import is not None:
                self._pop_up(f"{self._announce_import} {text}")
                self._announce_import = None
            self._games = set(games)
        else:
            self._library_changed(set(games))

    def games_added(self, games: Collection[str]):
        if self._games is not None:
            self._library_changed(self._games.union(games))

    def _library_changed(self, games: Set[str]):
        added, removed = len(games - self._games), len(self._games - games)
        self._games = games
        changes = [f"{count(number, 'game', 'games')} {what}"
                   for number, what in ((added, "added"), (removed, "removed")) if number]
        if changes:
            self._announce(f"Steam library updated: {', '.join(changes)}, {len(games)} in total.")

    def achievements_imported(self, games: int, unanswered: int):
        if unanswered:
            self._log(f"Achievements up to date for {count(games - unanswered, 'game', 'games')}. "
                      f"Steam didn't answer for {unanswered}, which will be tried again at the next sync.")
        else:
            self._log(f"Achievements up to date for {count(games, 'game', 'games')}")

    def connection_lost(self, steady: bool):
        """Reported when reconnecting didn't work at once. steady means that the waits don't get longer."""
        if self._outage_since is not None:
            return
        self._outage_since = time.monotonic()
        lost = "Steam connection lost." if self._was_connected else "Can't reach Steam."
        retry = f"Retrying about every {RETRY_SECONDS} seconds." if steady else "Retrying, with longer waits each time."
        self._announce(f"{lost} {retry}", warning=True)

    def connection_restored(self):
        if self._outage_since is None:
            return
        duration = duration_text(time.monotonic() - self._outage_since)
        self._outage_since = None
        text = "Steam connection restored" if self._was_connected else "Connected to Steam"
        self._was_connected = True
        self._announce(f"{text} after {duration}.")

    # where it goes

    def _announce(self, text: str, warning: bool = False):
        self._log(text)
        self._pop_up(text, warning)

    def _pop_up(self, text: str, warning: bool = False):
        if self._notify is not None:
            self._notify(text, warning)

    def _log(self, text: str):
        path = status_path()
        if path is None or not self._can_write:
            return
        now = datetime.datetime.now()
        lines = f"{now:%H:%M:%S} {text}\n"
        if now.date() != self._day:
            lines = f"\n{now:%Y-%m-%d}\n{lines}"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as file:
                file.write(lines)
            self._day = now.date()
        except OSError as error:
            self._can_write = False
            logger.warning("Cannot write the status file: %s", type(error).__name__)
