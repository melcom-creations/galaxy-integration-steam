from dataclasses import dataclass, field
from typing import Collection, Dict, FrozenSet, Iterable, List, Optional, Set
import json
import logging
import time

from .cache_proto import ProtoCache
from .protocol.protobuf_client import SteamLicense
from .w3_hack import WITCHER_3_DLCS_APP_IDS


logger = logging.getLogger(__name__)

DEMO_TYPES = frozenset(("demo", "beta"))  # Steam's internal name for a playtest is "beta"

# Titles, types and package contents can change on Steam without notice.
FULL_REFRESH_INTERVAL_SECONDS = 30 * 24 * 60 * 60


@dataclass
class App:
    appid: str
    title: str
    type: str
    parent: Optional[str]


@dataclass
class License:
    package_id: str
    shared: bool
    change_number: int = 0
    parsed: bool = False
    app_ids: Set[str] = field(default_factory=set)


class GamesCache(ProtoCache):

    _VERSION = "2.0.0"
    _LEGACY_VERSION = "1.0.0"

    def __init__(self, import_demos: bool = False):
        super().__init__()
        self.import_demos = import_demos
        self._licenses: Dict[str, License] = {}
        self._apps: Dict[str, App] = {}
        self._refreshed_at: float = 0.0

        self._pending_packages: Set[str] = set()
        self._pending_apps: Set[str] = set()
        self._stale_apps: Set[str] = set()

        self._sent_apps: Dict[str, App] = {}
        self._apps_added: List[App] = []
        self.add_game_lever: bool = False

    @property
    def version(self):
        return self._VERSION

    @property
    def _game_types(self) -> FrozenSet[str]:
        return DEMO_TYPES | {"game"} if self.import_demos else frozenset(("game",))

    # importing

    def start_packages_import(self, steam_licenses: List[SteamLicense]) -> List[SteamLicense]:
        """Take over the user's current licenses and return the ones whose details must be requested.

        Known packages are kept, so one purchase costs one request instead of a full reload.
        """
        current = {str(item.license.package_id): item for item in steam_licenses}

        for package_id in self._licenses.keys() - current.keys():
            del self._licenses[package_id]

        refresh_all = time.time() - self._refreshed_at > FULL_REFRESH_INTERVAL_SECONDS
        self._stale_apps = set(self._apps) if refresh_all else set()
        if refresh_all:
            self._refreshed_at = time.time()

        to_request = []
        for package_id, item in current.items():
            change_number = int(item.license.change_number)
            license_ = self._licenses.get(package_id)
            if license_ is None:
                license_ = self._licenses[package_id] = License(package_id, item.shared, change_number)
            license_.shared = item.shared
            if license_.change_number != change_number:
                license_.change_number = change_number
                license_.parsed = False
            if refresh_all or not license_.parsed or not license_.app_ids <= self._apps.keys():
                to_request.append(item)

        self._pending_packages = {str(item.license.package_id) for item in to_request}
        self._pending_apps = set()
        self._update_ready_state()
        return to_request

    def set_package_apps(self, package_id: str, app_ids: Iterable[str]) -> List[str]:
        """Store what a package contains and return the apps whose details must be requested."""
        package_id = str(package_id)
        license_ = self._licenses.get(package_id)
        to_request = []
        if license_ is None:
            logger.warning("Received details of unknown package %s", package_id)
        else:
            license_.app_ids = {str(appid) for appid in app_ids}
            license_.parsed = True
            for appid in license_.app_ids:
                if appid in self._pending_apps:
                    continue
                if appid not in self._apps or appid in self._stale_apps:
                    self._stale_apps.discard(appid)
                    self._pending_apps.add(appid)
                    to_request.append(appid)
        self._pending_packages.discard(package_id)
        self._update_ready_state()
        return to_request

    def set_app(self, appid: str, title: str, type_: str, parent: Optional[str]):
        appid = str(appid)
        app = App(appid, title, type_, str(parent) if parent is not None else None)
        self._apps[appid] = app
        if self.add_game_lever and self._sent_apps.get(appid) != app:
            self._apps_added.append(app)
        self._pending_apps.discard(appid)
        self._update_ready_state()

    def skip_package(self, package_id: str):
        """Stop waiting for a package Steam won't describe. It is tried again at the next login."""
        self._pending_packages.discard(str(package_id))
        self._update_ready_state()

    def skip_app(self, appid: str):
        """Stop waiting for an app Steam won't describe. It is tried again at the next login."""
        self._pending_apps.discard(str(appid))
        self._update_ready_state()

    def _update_ready_state(self):
        if self._pending_packages or self._pending_apps:
            self._ready_event.clear()
        elif not self._ready_event.is_set():
            logger.info("Games cache is ready: %d packages, %d apps", len(self._licenses), len(self._apps))
            self._ready_event.set()

    # reading

    def _get_apps(self, shared: bool, types: Collection[str]) -> List[App]:
        result = []
        for license_ in self._licenses.values():
            if license_.shared != shared:
                continue
            for appid in license_.app_ids:
                app = self._apps.get(appid)
                if app is None:
                    continue
                if app.type in types:
                    self._sent_apps[appid] = app
                    result.append(app)
                # Necessary for the Witcher 3 => Witcher 3 GOTY import hack
                elif "game" in types and app.type == "dlc" and appid in WITCHER_3_DLCS_APP_IDS:
                    result.append(app)
        return result

    def get_owned_games(self) -> List[App]:
        return self._get_apps(False, self._game_types)

    def get_dlcs(self) -> List[App]:
        return self._get_apps(False, ("dlc",))

    def get_skipped_apps(self, imported_app_ids: Collection[str]) -> Dict[str, List[str]]:
        """The user's own apps that are not in the given ones, by type."""
        skipped: Dict[str, Set[str]] = {}
        for license_ in self._licenses.values():
            if license_.shared:
                continue
            for appid in license_.app_ids.difference(imported_app_ids):
                app = self._apps.get(appid)
                skipped.setdefault(app.type if app is not None else "no details", set()).add(appid)
        return {type_: sorted(app_ids, key=int) for type_, app_ids in sorted(skipped.items())}

    def get_shared_games(self) -> List[App]:
        return self._get_apps(True, ("game",))

    def consume_added_games(self) -> List[App]:
        """Games that appeared since the last import, without those only borrowed through Family Sharing."""
        apps, self._apps_added = self._apps_added, []
        if not apps:
            return []
        owned, shared = set(), set()
        for license_ in self._licenses.values():
            (shared if license_.shared else owned).update(license_.app_ids)
        games = []
        for app in apps:
            self._sent_apps[app.appid] = app
            if app.type in self._game_types and (app.appid in owned or app.appid not in shared):
                games.append(app)
        return games

    # saving

    def dump(self) -> str:
        return json.dumps({
            "version": self.version,
            "refreshed_at": int(self._refreshed_at),
            "licenses": [
                [l.package_id, int(l.shared), l.change_number, int(l.parsed), sorted(l.app_ids, key=int)]
                for l in self._licenses.values()
            ],
            "apps": [[a.appid, a.title, a.type, a.parent] for a in self._apps.values()],
        }, separators=(",", ":"))

    def loads(self, persistent_cache: str):
        try:
            cache = json.loads(persistent_cache)
            version = cache.get("version")
            if version == self._VERSION:
                self._licenses = {
                    package_id: License(package_id, bool(shared), change_number, bool(parsed), set(app_ids))
                    for package_id, shared, change_number, parsed, app_ids in cache["licenses"]
                }
                self._apps = {row[0]: App(*row) for row in cache["apps"]}
                self._refreshed_at = float(cache["refreshed_at"])
            elif version == self._LEGACY_VERSION:
                # The cache of plugin 2.1.12 and earlier. It has no change numbers, so all is requested once more.
                cache = json.loads(cache["licenses"])
                self._licenses = {
                    str(l["package_id"]): License(str(l["package_id"]), bool(l["shared"]), app_ids=set(map(str, l["app_ids"])))
                    for l in cache["licenses"]
                }
                self._apps = {
                    str(a["appid"]): App(
                        str(a["appid"]), a["title"], a["type"], str(a["parent"]) if a["parent"] is not None else None)
                    for a in cache["apps"].values()
                }
            else:
                logger.info("Unknown games cache version %s, starting with an empty cache", version)
                return
        except (ValueError, KeyError, TypeError, AttributeError):
            logger.exception("Cannot read the saved games cache, starting with an empty one")
            self._licenses, self._apps, self._refreshed_at = {}, {}, 0.0
            return
        logger.info("Loaded %d packages and %d apps from cache", len(self._licenses), len(self._apps))
