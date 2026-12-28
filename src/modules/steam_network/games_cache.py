from dataclasses import dataclass, field
from dataclasses_json import DataClassJsonMixin, dataclass_json
from typing import List, Dict, Optional, Set, AsyncGenerator
import logging
import json
import copy
import asyncio

from .cache_proto import ProtoCache
from .protocol.protobuf_client import SteamLicense
from .w3_hack import WITCHER_3_DLCS_APP_IDS


logger = logging.getLogger(__name__)


@dataclass_json
@dataclass
class App:
    appid: str
    title: str
    type: str
    parent: Optional[str]


@dataclass_json
@dataclass
class License:
    package_id: str
    shared: bool
    app_ids: Set[str] = field(default_factory=set)


@dataclass_json
@dataclass
class LicensesCache(DataClassJsonMixin):
    licenses: List[License] = field(default_factory=list)
    apps: Dict[str, App] = field(default_factory=dict)


@dataclass
class ParsingStatus:
    package_ids: Set[str] = field(default_factory=set)
    app_ids: Set[str] = field(default_factory=set)


class GamesCache(ProtoCache):

    _VERSION = "1.0.0"

    def __init__(self):
        super(GamesCache, self).__init__()
        self._storing_map: LicensesCache = LicensesCache()
        self._license_by_package: Dict[str, License] = {}

        self._sent_apps = []

        self._apps_added: List[App] = []
        self.add_game_lever: bool = False

        self._parsing_status = ParsingStatus()

    @property
    def version(self):
        return self._VERSION

    def reset_storing_map(self):
        self._storing_map = LicensesCache()
        self._license_by_package = {}
        self._parsing_status = ParsingStatus()
        self._ready_event.clear()

    def start_packages_import(self, steam_licenses: List[SteamLicense]):
        self._parsing_status = ParsingStatus()
        cached_package_ids = self.get_package_ids()
        logger.debug(
            "Licenses to parse: %d, cached package ids: %d",
            len(steam_licenses),
            len(cached_package_ids),
        )
        for steam_license in steam_licenses:
            package_id = str(steam_license.license.package_id)
            license_ = self._license_by_package.get(package_id)
            if license_ is None:
                license_ = License(package_id=package_id, shared=steam_license.shared)
                self._storing_map.licenses.append(license_)
                self._license_by_package[package_id] = license_
            else:
                license_.shared = steam_license.shared
            self._parsing_status.package_ids.add(package_id)
        self._update_ready_state()

    def consume_added_games(self):
        apps = self._apps_added
        self._apps_added = []
        games = []
        for app in apps:
            self._sent_apps.append(app)
            if app.type == "game":
                games.append(app)
        return games

    def get_package_ids(self) -> Set[str]:
        if not self._storing_map:
            return set()
        return set([license.package_id for license in copy.copy(self._storing_map).licenses])

    def get_resolved_packages(self) -> Set[str]:
        if not self._storing_map:
            return set()
        packages = set()
        storing_map = copy.copy(self._storing_map)
        for license in storing_map.licenses:
            if license.app_ids:
                resolved = True
                for app in license.app_ids:
                    if app not in storing_map.apps:
                        resolved = False
                if resolved:
                    packages.add(license.package_id)
        return packages

    def update_license_ownership(self, steam_licenses: List[SteamLicense]):
        for steam_license in steam_licenses:
            package_id = str(steam_license.license.package_id)
            license_ = self._license_by_package.get(package_id)
            if license_ is not None:
                license_.shared = steam_license.shared

    def update_packages(self, package_id):
        self._parsing_status.package_ids.discard(str(package_id))
        self._update_ready_state()

    async def __consume_resolved_apps(self, shared_licenses: bool, apptype: str):
        storing_map = copy.copy(self._storing_map)
        for license in storing_map.licenses:
            await asyncio.sleep(0.0001)  # do not block event loop; waiting one frame (0) was not enough 78#issuecomment-687140437
            if license.shared != shared_licenses:
                continue
            for appid in license.app_ids:
                if appid not in self._storing_map.apps:
                    logger.warning("Tried to retrieve unresolved app: %s for license: %s!", appid, license.package_id)
                    continue
                app = self._storing_map.apps[appid]
                if app.type == apptype:
                    self._sent_apps.append(app)
                    yield app
                # Necessary for the Witcher 3 => Witcher 3 GOTY import hack
                elif apptype == 'game' and app.type == 'dlc' and appid in WITCHER_3_DLCS_APP_IDS:
                    yield app

    async def get_owned_games(self) -> AsyncGenerator[App, None]:
        async for app in self.__consume_resolved_apps(False, 'game'):
            yield app

    async def get_dlcs(self) -> AsyncGenerator[App, None]:
        async for app in self.__consume_resolved_apps(False, 'dlc'):
            yield app

    async def get_shared_games(self) -> AsyncGenerator[App, None]:
        async for app in self.__consume_resolved_apps(True, 'game'):
            yield app

    def update_license_apps(self, package_id, appid) -> bool:
        package_id = str(package_id)
        appid = str(appid)
        license_ = self._license_by_package.get(package_id)
        if license_ is None:
            logger.warning("Received app %s for unknown package %s", appid, package_id)
            return False

        license_.app_ids.add(appid)
        if appid in self._storing_map.apps or appid in self._parsing_status.app_ids:
            return False

        self._parsing_status.app_ids.add(appid)
        self._update_ready_state()
        return True

    def update_app_title(self, appid, title, type, parent):
        appid = str(appid)
        parent = str(parent) if parent is not None else None
        self._parsing_status.app_ids.discard(appid)
        new_app = App(appid=appid, title=title, type=type, parent=parent)
        self._storing_map.apps[appid] = new_app
        if self.add_game_lever and new_app not in self._sent_apps:
            self._apps_added.append(new_app)

        self._update_ready_state()

    def _update_ready_state(self):
        if not self._parsing_status.package_ids and not self._parsing_status.app_ids:
            if self._ready_event.is_set():
                return
            logger.info("Setting state to ready")
            self._ready_event.set()
        else:
            self._ready_event.clear()

    def dump(self):
        cache_json = {}
        cache_json['licenses'] = self._storing_map.to_json()
        cache_json['version'] = self.version
        return json.dumps(cache_json)

    def loads(self, persistent_cache):
        cache = json.loads(persistent_cache)

        if 'version' not in cache or cache['version'] != self.version:
            logging.error("New plugin version, refreshing cache")
            return

        self._storing_map = LicensesCache.from_json(cache['licenses'])
        self._license_by_package = {
            license_.package_id: license_
            for license_ in self._storing_map.licenses
        }
        for app in self._storing_map.apps.values():
            app.appid = str(app.appid)
            if app.parent is not None:
                app.parent = str(app.parent)
        logging.info(f"Loaded games from cache {self._storing_map}")
