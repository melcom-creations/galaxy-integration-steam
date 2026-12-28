import os
import sys

# Add the bundled Modules/modules directory to sys.path before any other imports
current_dir = os.path.dirname(__file__)
for folder in ['Modules', 'modules']:
    modules_path = os.path.join(current_dir, folder)
    if os.path.isdir(modules_path) and modules_path not in sys.path:
        sys.path.insert(0, modules_path)

import asyncio
import logging
import platform
import subprocess
import ssl
import webbrowser
import time
from typing import List, Optional, NewType, Dict, AsyncGenerator, Any, Type

import traceback
import certifi

from galaxy.api.plugin import Plugin, create_and_run_plugin
from galaxy.api.types import (
    LocalGame,
    LocalGameState,
    UserPresence,
    UserInfo,
    Game,
    GameLibrarySettings,
    GameTime,
    Achievement,
    SubscriptionGame,
    Subscription,
)
from galaxy.api.errors import (
    AccessDenied,
    InvalidCredentials,
    NetworkError,
    UnknownError,
)
from galaxy.api.consts import Platform

from backend_interface import BackendInterface
from backend_steam_network import SteamNetworkBackend
from http_client import HttpClient
from settings import load_settings
from status import StatusReporter
from windows_notification import WindowsNotifier
from client import (
    local_games_list,
    get_state_changes,
    get_client_executable,
    get_local_sizes,
)
from persistent_cache_state import PersistentCacheState
from registry_monitor import get_steam_registry_monitor
from uri_scheme_handler import is_uri_handler_installed
from version import __version__

logger = logging.getLogger(__name__)

Timestamp = NewType("Timestamp", float)

COOLDOWN_TIME = 5

# The Plugin Updater can insert code for the Steam Achievement Notifier. That code calls this function.
def is_windows():
    return platform.system().lower() == "windows"

class SteamPlugin(Plugin):
    def __init__(self, reader, writer, token):
        super().__init__(Platform.Steam, __version__, reader, writer, token)

        # Local feature state.
        self._regmon = get_steam_registry_monitor()
        self._local_games_cache: Optional[List[LocalGame]] = None
        self._last_launch: Timestamp = Timestamp(0)
        self._update_local_games_task = asyncio.create_task(asyncio.sleep(0))

        # HTTP client.
        self._ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self._ssl_context.load_verify_locations(certifi.where())
        self._http_client = HttpClient(self._ssl_context)

        # Cache management.
        self._persistent_storage_state = PersistentCacheState()
        self._pushing_cache_task = asyncio.create_task(asyncio.sleep(0))

        self._notifier = WindowsNotifier()

        # Backend client.
        self.__backend: Optional[BackendInterface] = None
        self.__backend_mode : Type[BackendInterface] = SteamNetworkBackend

    @property
    def features(self):
        non_backend_features = set(super().features) - set(BackendInterface.POSSIBLE_FEATURES)
        return list(non_backend_features | self.__backend_mode.features())

    @property
    def _backend(self) -> BackendInterface:
        if self.__backend is None:
            raise UnknownError("Backend not set")
        return self.__backend

    def handshake_complete(self):
        settings = load_settings()
        status = StatusReporter(self._notifier.show if settings.notifications else None)
        status.started(__version__)
        self.__backend = SteamNetworkBackend(
            self._http_client, self._ssl_context, self._persistent_storage_state, self.persistent_cache,
            self.update_user_presence, self.store_credentials, self.add_game, self.lost_authentication,
            settings, status)
        logger.info("Handshake complete")

    async def pass_login_credentials(self, step, credentials, cookies):
        return await self._backend.pass_login_credentials(step, credentials, cookies)

    async def authenticate(self, stored_credentials=None):
        try:
            auth = await self._backend.authenticate(stored_credentials)
        except NetworkError:
            raise
        except (InvalidCredentials, AccessDenied, Exception) as e:
            logger.error(traceback.format_exc())
            logger.warning(f"Authentication for initial backend failed with {e!r}")
            raise e

        return auth

    async def shutdown(self):
        self._regmon.close()
        if self.__backend is not None:
            await self.__backend.shutdown()

        tasks = (self._update_local_games_task, self._pushing_cache_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.get_running_loop().run_in_executor(None, self._notifier.close)
        if self._persistent_storage_state.modified:
            self.push_cache()

    async def get_owned_games(self) -> List[Game]:
        return await self._backend.get_owned_games()

    async def get_subscriptions(self) -> List[Subscription]:
        return await self._backend.get_subscriptions()

    async def prepare_subscription_games_context(self, subscription_names: List[str]) -> Any:
        return await self._backend.prepare_subscription_games_context(subscription_names)

    async def get_subscription_games(
        self, subscription_name: str, context: Any
    ) -> AsyncGenerator[List[SubscriptionGame], None]:
        # Galaxy's CollectionImporter awaits this call, then iterates its result.
        return self._backend.get_subscription_games(subscription_name, context)

    async def prepare_achievements_context(self, game_ids: List[str]) -> Any:
        if not game_ids:
            return None
        # Import elements await Steam replies after the start RPC has returned.
        return self._external_task_manager.create_task(
            self._backend.prepare_achievements_context(game_ids),
            "Steam achievements context", handle_exceptions=False,
        )

    async def get_unlocked_achievements(self, game_id: str, context: Any) -> List[Achievement]:
        if isinstance(context, asyncio.Future):
            context = await asyncio.shield(context)
        return await self._backend.get_unlocked_achievements(game_id, context)

    async def prepare_game_times_context(self, game_ids: List[str]) -> Any:
        if not game_ids:
            return None
        return self._external_task_manager.create_task(
            self._backend.prepare_game_times_context(game_ids),
            "Steam game times context", handle_exceptions=False,
        )

    async def get_game_time(self, game_id: str, context: Any) -> GameTime:
        if isinstance(context, asyncio.Future):
            context = await asyncio.shield(context)
        return await self._backend.get_game_time(game_id, context)

    async def prepare_game_library_settings_context(self, game_ids: List[str]) -> Any:
        return await self._backend.prepare_game_library_settings_context(game_ids)

    async def get_game_library_settings(self, game_id: str, context: Any) -> GameLibrarySettings:
        return await self._backend.get_game_library_settings(game_id, context)

    async def get_friends(self) -> List[UserInfo]:
        return await self._backend.get_friends()

    async def prepare_user_presence_context(self, user_id_list: List[str]) -> Any:
        return await self._backend.prepare_user_presence_context(user_id_list)

    async def get_user_presence(self, user_id: str, context: Any) -> UserPresence:
        return await self._backend.get_user_presence(user_id, context)

    def achievements_import_complete(self):
        self._backend.achievements_import_complete()

    def game_times_import_complete(self):
        self._backend.game_times_import_complete()

    def game_library_settings_import_complete(self):
        self._backend.game_library_settings_import_complete()

    def user_presence_import_complete(self):
        self._backend.user_presence_import_complete()

    def subscription_games_import_complete(self):
        self._backend.subscription_games_import_complete()

    async def _update_local_games(self):
        loop = asyncio.get_running_loop()
        new_list = await loop.run_in_executor(None, local_games_list)
        notify_list = get_state_changes(self._local_games_cache, new_list)
        self._local_games_cache = new_list
        for game in notify_list:
            if LocalGameState.Running in game.local_game_state:
                self._last_launch = Timestamp(time.time())
            self.update_local_game_status(game)
        await asyncio.sleep(COOLDOWN_TIME)

    async def _push_cache(self):
        self.push_cache()
        self._persistent_storage_state.modified = False
        await asyncio.sleep(COOLDOWN_TIME)

    def tick(self):
        self._backend.tick()

        if (
            self._local_games_cache is not None
            and self._update_local_games_task.done()
            and self._regmon.is_updated()
        ):
            self._update_local_games_task = asyncio.create_task(self._update_local_games())

        if self._pushing_cache_task.done() and self._persistent_storage_state.modified:
            self._pushing_cache_task = asyncio.create_task(self._push_cache())

    async def get_local_games(self) -> List[LocalGame]:
        loop = asyncio.get_running_loop()
        self._local_games_cache = await loop.run_in_executor(None, local_games_list)
        return self._local_games_cache or []

    @staticmethod
    def _steam_command(command, game_id):
        if game_id == "499450":
            game_id = "292030"
        if is_uri_handler_installed("steam"):
            webbrowser.open(f"steam://{command}/{game_id}")
        else:
            webbrowser.open("https://store.steampowered.com/about/")

    async def launch_game(self, game_id):
        SteamPlugin._steam_command("launch", game_id)

    async def install_game(self, game_id):
        SteamPlugin._steam_command("install", game_id)

    async def uninstall_game(self, game_id):
        SteamPlugin._steam_command("uninstall", game_id)

    async def prepare_local_size_context(self, game_ids: List[str]) -> Dict[str, Optional[int]]:
        return await asyncio.get_running_loop().run_in_executor(None, get_local_sizes)

    async def get_local_size(self, game_id: str, context: Dict[str, Optional[int]]) -> Optional[int]:
        return context.get(game_id, 0)

    async def shutdown_platform_client(self) -> None:
        launch_debounce_time = 30
        if time.time() < self._last_launch + launch_debounce_time:
            logging.info("Ignoring shutdown request due to recent launch")
            return
        if is_windows():
            exe = get_client_executable()
            if exe is None or not os.path.exists(exe) or not exe.endswith(".exe"):
                return

            if not _is_safe_executable_path(exe):
                logger.warning("Unsafe executable path detected, skipping Steam shutdown")
                return

            process = await asyncio.create_subprocess_exec(
                exe, "-shutdown", "-silent",
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        else:
            process = await asyncio.create_subprocess_exec(
                "osascript", "-e", "quit app \"Steam\"",
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        await process.communicate()


def _is_safe_executable_path(exe_path: str) -> bool:
    try:
        normalized_path = os.path.normpath(exe_path)
        if not os.path.isabs(normalized_path):
            return False
        if ".." in normalized_path or "~" in normalized_path:
            return False
        suspicious_chars = ['&', '|', ';', '`', '$', '(', ')', '<', '>', '"', "'"]
        if any(char in normalized_path for char in suspicious_chars):
            return False
        if not os.path.isfile(normalized_path):
            return False
        return True
    except Exception as e:
        logger.warning(f"Error validating executable path: {e}")
        return False

def main():
    create_and_run_plugin(SteamPlugin, sys.argv)

if __name__ == "__main__":
    main()
