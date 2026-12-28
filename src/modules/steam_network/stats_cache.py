
from .cache_proto import ProtoCache
import logging

logger = logging.getLogger(__name__)


class StatsCache(ProtoCache):
    def __init__(self):
        super(StatsCache, self).__init__()
        self._games_to_import = set()
        self._failed_games = set()
        self._update_ready_state()

    def start_game_stats_import(self, game_ids):
        for game_id in game_ids:
            self._info_map.setdefault(game_id, dict())
        self._games_to_import = set(game_ids)
        self._failed_games.difference_update(game_ids)
        self._update_ready_state()

    @property
    def pending_games_count(self):
        return len(self._games_to_import)

    def abort_game_stats_import(self):
        if self._games_to_import:
            logger.warning(
                "Aborting game stats import with %d game(s) still pending",
                len(self._games_to_import),
            )
        self._failed_games.update(self._games_to_import)
        self._games_to_import = set()
        self._update_ready_state()

    def game_stats_import_failed(self, game_id):
        return game_id in self._failed_games

    def game_stats_import_timed_out(self, game_id):
        self._failed_games.add(game_id)
        self._games_to_import.discard(game_id)
        self._update_ready_state()

    @property
    def import_in_progress(self):
        self._update_ready_state()
        return not self._ready_event.is_set()

    def __iter__(self):
        yield from self._info_map.items()

    def update_stats(self, game_id, stats, achievements):
        if game_id not in self._info_map:
            self._info_map[game_id] = dict()
        self._info_map[game_id]['stats'] = stats
        self._info_map[game_id]['achievements'] = achievements

        self._games_to_import.discard(game_id)
        self._failed_games.discard(game_id)
        self._update_ready_state()

    def _update_ready_state(self):
        if len(self._games_to_import) == 0:
            if self._ready_event.is_set():
                return
            logger.info("Setting state to ready")
            self._ready_event.set()
        else:
            self._ready_event.clear()
