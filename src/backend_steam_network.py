import asyncio
import hashlib
import logging
import ssl
import webbrowser
from typing import Callable, List, Any, Dict, Union, Optional
from urllib import parse

from asyncio import Task

from galaxy.api.jsonrpc import ApplicationError
from galaxy.api.errors import (
    AccessDenied,
    AuthenticationRequired,
    InvalidCredentials,
    UnknownBackendResponse,
    UnknownError,
    BackendTimeout,
)
from galaxy.api.types import (
    Dlc,
    Game,
    LicenseInfo,
    LicenseType,
    UserInfo,
    UserPresence,
    Subscription,
    SubscriptionDiscovery,
    SubscriptionGame,
    Achievement,
    GameLibrarySettings,
    GameTime,
    Authentication, NextStep,
)

from backend_interface import BackendInterface
from client import CANONICAL_APP_ID_ALIASES, normalize_app_id
from http_client import HttpClient
from settings import Settings, save_import_demos
from status import StatusReporter, found_text
from persistent_cache_state import PersistentCacheState
from steam_network import secure_credential_storage
from steam_network.authentication_cache import AuthenticationCache
from steam_network.friends_cache import FriendsCache
from steam_network.games_cache import GamesCache
from steam_network.local_machine_cache import LocalMachineCache
from steam_network.qr_login import QrLoginPage
from steam_network.presence import presence_from_user_info
from steam_network.protocol.steam_types import ProtoUserInfo  # Imported for user presence updates.
from steam_network.stats_cache import StatsCache
from steam_network.steam_http_client import SteamHttpClient
from steam_network.times_cache import TimesCache
from steam_network.user_info_cache import UserInfoCache
from steam_network.websocket_client import WebSocketClient
from steam_network.websocket_list import WebSocketList
from steam_network.title_overrides import get_display_title
from steam_network.w3_hack import (
    WITCHER_3_DLCS_APP_IDS,
    WITCHER_3_GOTY_APP_ID,
    WITCHER_3_GOTY_TITLE,
    does_witcher_3_dlcs_set_resolve_to_GOTY
)

from steam_network.utils import next_step_response_simple, next_step_response
from steam_network.enums import UserActionRequired, AuthCall, DisplayUriHelper, QrLoginUri, SignedInUri, TwoFactorMethod

logger = logging.getLogger(__name__)


GAME_CACHE_IS_READY_TIMEOUT = 90
GAME_TIMES_TIMEOUT = 60
SIGNED_IN_PAGE_TIMEOUT = 5 # how long the sign-in window waits to know the number of games
UNINTERESTING_TYPES = ("tool", "music", "video") # only counted in the log
AUTH_STEP_TIMEOUT = 60
QR_LOGIN_TIMEOUT = 10 * 60
QR_MIN_POLL_INTERVAL = 1
QR_PAGE_LINGER = 5 # lets the browser tab show that the login worked

GAME_DOES_NOT_SUPPORT_LAST_PLAYED_VALUE = 86400
STEAMCOMMUNITY_PROFILE_BASE_URL = "https://steamcommunity.com/profiles/"
AVATAR_URL_TEMPLATE = "https://steamcdn-a.akamaihd.net/steamcommunity/public/images/avatars/{}/{}_full.jpg"
NO_AVATAR_SET = "0000000000000000000000000000000000000000"
DEFAULT_AVATAR_HASH = "fef49e7fa7e1997310d705b2a6158ff8dc1cdfeb"


class SteamNetworkBackend(BackendInterface):
    def __init__(self, http_client: HttpClient, ssl_context: ssl.SSLContext,
                 persistent_storage_state: PersistentCacheState, persistent_cache: Dict[str, Any], update_user_presence: Callable[[str, UserPresence], None],
                 store_credentials: Callable[[Dict[str, Any]], None], add_game: Callable[[Game], None],
                 lost_authentication: Callable[[], None], settings: Settings = Settings(),
                 status: Optional[StatusReporter] = None):

        self._settings : Settings = settings
        self._status : StatusReporter = status if status is not None else StatusReporter()
        self._achievement_counts : Optional[tuple[int, int]] = None # games, and those without an answer

        self._add_game : Callable[[Game], None] = add_game
        self._persistent_cache : Dict[str, Any] = persistent_cache
        self._persistent_storage_state : PersistentCacheState = persistent_storage_state

        self._store_credentials : Callable[[Dict[str, Any]], None] = store_credentials
        self._authentication_cache : AuthenticationCache = AuthenticationCache()
        self._user_info_cache : UserInfoCache = UserInfoCache()

        self._games_cache : GamesCache = GamesCache(settings.import_demos)
        self._translations_cache: Dict[int, Optional[Any]] = dict()
        self._stats_cache :StatsCache = StatsCache()
        self._times_cache : TimesCache = TimesCache()
        self._friends_cache : FriendsCache = FriendsCache()

        async def user_presence_update_handler(user_id: str, proto_user_info: ProtoUserInfo):
            update_user_presence(
                user_id,
                await presence_from_user_info(proto_user_info, self._translations_cache),
            )

        self._friends_cache.updated_handler = user_presence_update_handler

        def login_refused():
            self._status.login_refused()
            lost_authentication()

        local_machine_cache : LocalMachineCache = LocalMachineCache(self._persistent_cache, self._persistent_storage_state)

        steam_http_client = SteamHttpClient(http_client)
        self._websocket_client = WebSocketClient(
            WebSocketList(steam_http_client),
            ssl_context,
            self._friends_cache,
            self._games_cache,
            self._translations_cache,
            self._stats_cache,
            self._times_cache,
            self._authentication_cache,
            self._user_info_cache,
            local_machine_cache,
            login_refused,
            self._status.connection_lost,
            self._status.connection_restored,
        )
        self._steam_run_task : Optional[Task[None]] = None
        self._qr_login_task : Optional[Task[None]] = None
        self._qr_login_page : Optional[QrLoginPage] = None

        self._update_owned_games_task : Task[None] = asyncio.create_task(asyncio.sleep(0))
        self._owned_games_parsed : bool = False
        self._achievements_owner : Optional[str] = None

        if "games" in self._persistent_cache:
            self._games_cache.loads(self._persistent_cache["games"])
        # Versions up to 2.1.12 kept the key of the encrypted login here, right next to the login.
        if self._persistent_cache.pop("credential_encryption_key_v3", None) is not None:
            self._persistent_storage_state.modified = True

    def _save_games_cache(self):
        dump = self._games_cache.dump()
        if self._persistent_cache.get("games") != dump:
            self._persistent_cache["games"] = dump
            self._persistent_storage_state.modified = True

    async def shutdown(self):
        await self._stop_qr_login()
        await self._websocket_client.close()
        await self._websocket_client.wait_closed()

        await self._cancel_task(self._update_owned_games_task)
        if self._steam_run_task is not None:
            await self._cancel_task(self._steam_run_task)

    async def _cancel_task(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    # periodic tasks

    async def _update_owned_games(self):
        new_games = self._games_cache.consume_added_games()
        if not new_games:
            return

        self._save_games_cache()
        self._status.games_added({normalize_app_id(game.appid) for game in new_games})

        for i, game in enumerate(new_games):
            self._add_game(
                Game(
                    normalize_app_id(game.appid),
                    get_display_title(normalize_app_id(game.appid), game.title),
                    [],
                    license_info=LicenseInfo(LicenseType.SinglePurchase),
                )
            )
            if i % 50 == 49:
                await asyncio.sleep(5)  # give Galaxy a breath in case of adding thousands games

    def tick(self):
        if self._update_owned_games_task.done() and self._owned_games_parsed:
            self._update_owned_games_task = asyncio.create_task(self._update_owned_games())

        if self._user_info_cache.changed:
            credentials = self._user_info_cache.to_dict()
            if credentials:
                self._store_credentials(credentials)

    # authentication

    async def _request_auth(self, mode: str, **params) -> UserActionRequired:
        try:
            result = await self._websocket_client.request_auth(mode, AUTH_STEP_TIMEOUT, **params)
        except TimeoutError:
            raise BackendTimeout()
        return result

    def _get_mobile_confirm_kwargs(self, allowed_methods: List[tuple[TwoFactorMethod, str]]):
        fallbackData = {}
        if len(allowed_methods) > 1:
            fallback_meth, fallback_message = allowed_methods[1]

            if (fallback_meth == TwoFactorMethod.PhoneCode):
                fallbackData["fallbackMethod"] = DisplayUriHelper.TWO_FACTOR_MOBILE.to_view_string()
                fallbackData["fallbackMsg"] = fallback_message
            elif (fallback_meth == TwoFactorMethod.EmailCode):
                fallbackData["fallbackMethod"] = DisplayUriHelper.TWO_FACTOR_MAIL.to_view_string()
                fallbackData["fallbackMsg"] = fallback_message

        return fallbackData

    def _login_page(self, errored: bool = False, **kwargs: str) -> NextStep:
        import_demos = "yes" if self._games_cache.import_demos else "no"
        return next_step_response_simple(DisplayUriHelper.LOGIN, errored, import_demos=import_demos, **kwargs)

    async def pass_login_credentials(self, step, credentials: Dict[str, str], cookies):
        end_uri = credentials["end_uri"]
        if end_uri.endswith("/" + SignedInUri.END):
            return self._authentication_from_cache()
        result = await self._handle_login_step(end_uri, credentials)
        if not isinstance(result, Authentication):
            return result

        # Sum up the sign-in. Galaxy only learns about it when the window moves on, which it does by itself.
        self._status.signed_in(with_saved_login=False)
        await self._games_cache.wait_ready(SIGNED_IN_PAGE_TIMEOUT)
        library = "Your library is still loading."
        if self._games_cache.ready:
            try:
                games = self._collect_owned_games()
                library = found_text(len(games), self._count_skipped_apps(games))
                self._status.summary_shown()
            except (KeyError, ValueError):
                logger.exception("Cannot count the games") # not worth failing the sign-in
        saved = ""
        if secure_credential_storage.is_supported():
            saved = f"Your login is saved on this computer, protected by {secure_credential_storage.PROTECTION}."
        return next_step_response(SignedInUri.start(library, saved), SignedInUri.REGEX)

    async def _handle_login_step(self, end_uri: str, credentials: Dict[str, str]) -> Union[NextStep, Authentication]:
        params = parse.parse_qs(parse.urlsplit(end_uri).query)

        # The tickbox on the first sign-in page. The pages after it don't send one.
        import_demos = {"yes": True, "no": False}.get(params.get("import_demos", [""])[0], self._games_cache.import_demos)
        if import_demos != self._games_cache.import_demos:
            self._games_cache.import_demos = import_demos # applies now, even if it can't be saved
            self._settings = self._settings._replace(import_demos=import_demos)
            save_import_demos(self._settings)

        if self._steam_run_task is None or self._steam_run_task.done():
            await self._start_session() # an earlier attempt ended it

        if parse.urlsplit(end_uri).path.endswith("/" + QrLoginUri.START):
            # Show a QR code in the user's web browser, while Galaxy's window waits for the approval.
            await self._stop_qr_login()
            page = QrLoginPage()
            try:
                await page.start()
            except OSError:
                logger.exception("Cannot show the QR code")
                return self._login_page()
            self._qr_login_page = page
            self._qr_login_task = asyncio.create_task(self._run_qr_login(page))
            return next_step_response(page.window_url, QrLoginUri.REGEX)
        elif end_uri.endswith("/" + QrLoginUri.PASSWORD):
            await self._stop_qr_login()
            return self._login_page()
        elif end_uri.endswith("/" + QrLoginUri.APPROVED):
            if not self._user_info_cache.is_initialized():
                await self._stop_qr_login()
                return self._login_page()
            authentication = await self._finish_auth_process()
            if self._qr_login_page is not None:
                asyncio.get_running_loop().call_later(QR_PAGE_LINGER, self._qr_login_page.close)
            return authentication
        elif (DisplayUriHelper.LOGIN.EndUri() in end_uri):
            if ("password" not in params or "username" not in params):
                return self._login_page(True)
            # Steam silently ignores everything but ASCII in passwords, and all after 64 characters. So do the same.
            password = params["password"][0].encode("ascii", "ignore").decode()[:64]
            result = await self._request_auth(AuthCall.RSA_AND_LOGIN, username=params["username"][0], password=password)
            if (result == UserActionRequired.NoActionConfirmLogin):
                # This response still requires confirmation, so continue with the confirmation flow.
                return await self._handle_steam_guard_none()
            elif (result != UserActionRequired.TwoFactorRequired):
                return self._login_page(True)
            allowed_methods = self._authentication_cache.two_factor_allowed_methods
            if not allowed_methods:
                raise UnknownBackendResponse()
            method, msg = allowed_methods[0]
            if (method == TwoFactorMethod.Nothing):
                return await self._handle_steam_guard_none()
            elif (method == TwoFactorMethod.PhoneCode):
                return next_step_response_simple(DisplayUriHelper.TWO_FACTOR_MOBILE)
            elif (method == TwoFactorMethod.EmailCode):
                return next_step_response_simple(DisplayUriHelper.TWO_FACTOR_MAIL)
            elif (method == TwoFactorMethod.PhoneConfirm):
                fallback_data = self._get_mobile_confirm_kwargs(allowed_methods)
                return next_step_response_simple(DisplayUriHelper.TWO_FACTOR_CONFIRM, False, message=msg, **fallback_data)
            else:
                raise UnknownBackendResponse()
        elif (DisplayUriHelper.TWO_FACTOR_MAIL.EndUri() in end_uri):
            return await self._handle_steam_guard(credentials, TwoFactorMethod.EmailCode, DisplayUriHelper.TWO_FACTOR_MAIL)
        elif (DisplayUriHelper.TWO_FACTOR_MOBILE.EndUri() in end_uri):
            return await self._handle_steam_guard(credentials, TwoFactorMethod.PhoneCode, DisplayUriHelper.TWO_FACTOR_MOBILE)
        elif (DisplayUriHelper.TWO_FACTOR_CONFIRM.EndUri() in end_uri):
            allowed_methods = self._authentication_cache.two_factor_allowed_methods
            fallback_data = self._get_mobile_confirm_kwargs(allowed_methods)

            return await self._handle_steam_guard_check(DisplayUriHelper.TWO_FACTOR_CONFIRM, True, **fallback_data)  # Return to the confirmation step.
        else:
            logger.warning("Unexpected state in pass_login_credentials")
            raise UnknownBackendResponse()

    async def _handle_steam_guard(self, credentials: Dict[str, str], method: TwoFactorMethod, fallback: DisplayUriHelper) -> Union[NextStep, Authentication]:
        parsed_url: parse.SplitResult = parse.urlsplit(credentials["end_uri"])
        params = parse.parse_qs(parsed_url.query)
        if ("code" not in params):
            return next_step_response_simple(fallback, True)
        code = params["code"][0].strip()
        result = await self._request_auth(AuthCall.UPDATE_TWO_FACTOR, **{'two-factor-code': code, 'two-factor-method': method})
        if (result == UserActionRequired.NoActionConfirmLogin):
            return await self._handle_steam_guard_check(fallback, False)
        elif (result == UserActionRequired.TwoFactorExpired):
            return self._login_page(True, expired="true")
        elif (result == UserActionRequired.InvalidAuthData):
            return next_step_response_simple(fallback, True)
        else:
            raise UnknownBackendResponse()

    async def _handle_steam_guard_none(self) -> Authentication:
        result = await self._handle_2FA_PollOnce()
        if (result == UserActionRequired.NoActionRequired):
            return self._authentication_from_cache()
        elif result == UserActionRequired.NoActionConfirmToken:
            return await self._finish_auth_process()
        else:
            raise UnknownBackendResponse()

    async def _handle_steam_guard_check(self, fallback: DisplayUriHelper, is_confirm: bool, **kwargs:str) -> Union[NextStep, Authentication]:
        result = await self._handle_2FA_PollOnce(is_confirm)
        logger.info(f"steam guard check next action: {result.name}")
        if (result == UserActionRequired.NoActionRequired): # This branch should not occur here because the token still needs confirmation.
            return self._authentication_from_cache()
        elif (result == UserActionRequired.NoActionConfirmToken):
            return await self._finish_auth_process()
        elif(result == UserActionRequired.NoActionConfirmLogin or result == UserActionRequired.TwoFactorRequired):
            if (is_confirm):
                logger.info("Mobile Confirm did not complete. This is likely due to user error, but if not, this is something worth checking.")
            else:
                logger.info("Mobile code 2FA failed, likely expired. Could also be wrong code, as steam seems to give the same response.")
            return next_step_response_simple(fallback, True, **kwargs)
        elif (result == UserActionRequired.TwoFactorExpired):
            return self._login_page(True, expired="true", **kwargs)
        else:
            raise UnknownBackendResponse()

    # Confirmation flows call this directly after the user approves the login in Steam.
    # Edge cases still need to reopen the step if confirmation expires or fails.
    async def _handle_2FA_PollOnce(self, is_confirm : bool = False) -> UserActionRequired:
        """ Poll the steam authentication to see if we are logged in yet, and return whatever action is required.

        If the poll succeeds, but we aren't logged in yet (waiting on a code or mobile confirm), it returns UserActionRequired.NoActionConfirmLogin
        If the poll succeeds and we are logged in, it returns UserActionRequired.NoActionConfirmToken
        If the poll fails with the Result "Expired", returns UserActionRequired.TwoFactorExpired
        If the poll otherwise fails, it return UserActionRequired.InvalidAuthData
        """
        return await self._request_auth(AuthCall.POLL_TWO_FACTOR, **{'is-confirm': is_confirm})

    async def _finish_auth_process(self) -> Authentication:
        """ Essentially, call the classic Client.Login and get all the messages back we normally would.


        """
        if (self._user_info_cache.is_initialized()):
            result = await self._request_auth(AuthCall.TOKEN)
            if (result != UserActionRequired.NoActionRequired):
                logger.warning("Unexpected Action Required after normal login. Nothing to fall back to")
                raise UnknownBackendResponse()
            else:
                return self._authentication_from_cache()
        else:
            logger.warning("User Info Cache not initialized after normal login. Unexpected")
            raise UnknownBackendResponse()

    async def _start_session(self):
        if self._steam_run_task is not None:
            # Galaxy asks again after a lost or failed login. The previous session must not get in the way.
            await self._cancel_task(self._steam_run_task)
            await self._websocket_client.disconnect()
        self._steam_run_task = asyncio.create_task(self._websocket_client.run())

    async def _run_qr_login(self, page: QrLoginPage):
        try:
            try:
                opened = await asyncio.get_running_loop().run_in_executor(None, webbrowser.open, page.browser_url)
            except Exception:
                logger.exception("Cannot open the web browser")
                opened = False
            if not opened:
                page.browser_did_not_open()

            async with asyncio.timeout(QR_LOGIN_TIMEOUT):
                while not await self._wait_for_qr_approval(page):
                    pass # the code expired or was refused, so show a new one
            page.show_approved()
        except TimeoutError:
            page.show_failure("Nobody scanned the code in time.")
        except ApplicationError as error:
            logger.warning("QR login failed: %r", error)
            page.show_failure("Steam didn't answer.")
        except Exception:
            logger.exception("QR login failed")
            page.show_failure("Something went wrong.")

    async def _wait_for_qr_approval(self, page: QrLoginPage) -> bool:
        await self._request_auth(AuthCall.QR_BEGIN)
        while True:
            login = self._websocket_client.qr_login
            page.show_code(login.challenge_url, login.scanned)
            await asyncio.sleep(max(login.interval, QR_MIN_POLL_INTERVAL))
            result = await self._request_auth(AuthCall.QR_POLL)
            if result == UserActionRequired.NoActionConfirmToken:
                return True
            if result == UserActionRequired.TwoFactorExpired:
                return False

    async def _stop_qr_login(self):
        if self._qr_login_task is not None:
            await self._cancel_task(self._qr_login_task)
            self._qr_login_task = None
        if self._qr_login_page is not None:
            self._qr_login_page.close()
            self._qr_login_page = None

    async def authenticate(self, stored_credentials=None):
        await self._stop_qr_login()
        await self._start_session()
        if stored_credentials is None:
            return self._login_page()

        self._user_info_cache.from_dict(stored_credentials)
        if not self._user_info_cache.is_initialized():
            self._status.login_unreadable()
            logger.warning("User Info Cache not initialized properly. Falling back to normal login.")
            return self._login_page()

        self._status.login_unlocked(secure_credential_storage.PROTECTION)
        try:
            result = await self._request_auth(AuthCall.TOKEN)
        except (AccessDenied, InvalidCredentials):
            self._status.login_refused()
            raise
        if result != UserActionRequired.NoActionRequired:
            self._status.login_refused()
            logger.info("Unexpected Action Required after token login. " + str(result) + ". Can be caused when credentials expire or are deactivated. Falling back to normal login")
            self._user_info_cache.Clear()
            return self._login_page()
        self._status.signed_in(with_saved_login=True)
        return self._authentication_from_cache()

    def _authentication_from_cache(self) -> Authentication:
        steam_id = self._user_info_cache.steam_id
        persona_name = self._user_info_cache.persona_name
        if steam_id is None or not persona_name:
            raise AuthenticationRequired()
        return Authentication(str(steam_id), persona_name)

    # Feature implementations.

    async def get_owned_games(self) -> List[Game]:
        if self._user_info_cache.steam_id is None:
            raise AuthenticationRequired()

        await self._games_cache.wait_ready(GAME_CACHE_IS_READY_TIMEOUT)
        if not self._games_cache.ready:
            logger.warning("Steam did not send all details in time, importing the games known so far")
        self._games_cache.add_game_lever = True

        try:
            owned_games = self._collect_owned_games()
        except (KeyError, ValueError):
            logger.exception("Cannot parse backend response")
            raise UnknownBackendResponse()
        finally:
            self._owned_games_parsed = True

        self._save_games_cache()
        self._status.library_imported({game.game_id for game in owned_games}, self._count_skipped_apps(owned_games))

        # Account for the difference between Steam's own list and what Galaxy shows.
        skipped = self._get_skipped_apps(owned_games)
        logger.info(
            "Imported %d games and skipped %s", len(owned_games),
            ", ".join(f"{len(app_ids)} {type_}" for type_, app_ids in skipped.items()) or "nothing")
        for type_, app_ids in skipped.items():
            if type_ not in UNINTERESTING_TYPES:
                logger.info("Skipped %s: %s", type_, ", ".join(app_ids))

        return owned_games

    def _collect_owned_games(self) -> List[Game]:
        owned_games = []
        seen_app_ids = set()
        owned_witcher_3_dlcs = set()
        dlcs_by_parent: Dict[str, Dict[str, Dlc]] = {}

        for app in self._games_cache.get_dlcs():
            if app.parent is None:
                continue
            parent_id = normalize_app_id(app.parent)
            dlc_id = normalize_app_id(app.appid)
            dlcs_by_parent.setdefault(parent_id, {})[dlc_id] = Dlc(
                dlc_id,
                app.title,
                LicenseInfo(LicenseType.SinglePurchase, None),
            )

        for app in self._games_cache.get_owned_games():
            normalized_app_id = normalize_app_id(app.appid)
            if normalized_app_id in seen_app_ids:
                continue
            seen_app_ids.add(normalized_app_id)
            owned_games.append(
                Game(
                    normalized_app_id,
                    get_display_title(normalized_app_id, app.title),
                    list(dlcs_by_parent.get(normalized_app_id, {}).values()),
                    LicenseInfo(LicenseType.SinglePurchase, None),
                )
            )
            if normalized_app_id in WITCHER_3_DLCS_APP_IDS:
                owned_witcher_3_dlcs.add(normalized_app_id)

        if does_witcher_3_dlcs_set_resolve_to_GOTY(owned_witcher_3_dlcs):
            owned_games.append(
                Game(
                    WITCHER_3_GOTY_APP_ID,
                    WITCHER_3_GOTY_TITLE,
                    [],
                    LicenseInfo(LicenseType.SinglePurchase, None),
                )
            )

        return owned_games

    def _get_skipped_apps(self, owned_games: List[Game]) -> Dict[str, List[str]]:
        imported = {game.game_id for game in owned_games}
        imported.update(dlc.dlc_id for game in owned_games for dlc in game.dlcs)
        imported.update(alias for alias, app_id in CANONICAL_APP_ID_ALIASES.items() if app_id in imported)
        return self._games_cache.get_skipped_apps(imported)

    def _count_skipped_apps(self, owned_games: List[Game]) -> Dict[str, int]:
        return {type_: len(app_ids) for type_, app_ids in self._get_skipped_apps(owned_games).items()}

    async def get_subscriptions(self) -> List[Subscription]:
        if not self._owned_games_parsed:
            await self._games_cache.wait_ready(90)
        return [
            Subscription(
                "Steam Family Sharing",
                bool(self._games_cache.get_shared_games()),
                None,
                SubscriptionDiscovery.AUTOMATIC,
            )
        ]

    async def get_subscription_games(self, subscription_name: str, context: Any):
        games = []
        seen_app_ids = set()
        for game in self._games_cache.get_shared_games():
            normalized_app_id = normalize_app_id(game.appid)
            if normalized_app_id in seen_app_ids:
                continue
            seen_app_ids.add(normalized_app_id)
            games.append(SubscriptionGame(game_id=normalized_app_id, game_title=get_display_title(normalized_app_id, game.title)))
        yield games

    async def _wait_for_game_times(self):
        """Fetch the play times, or join an import that is already running."""
        if not self._times_cache.import_in_progress:
            await self._websocket_client.refresh_game_times()
        await self._times_cache.wait_ready(GAME_TIMES_TIMEOUT)
        if self._times_cache.import_in_progress:
            self._times_cache.abort_game_times_import()
            raise BackendTimeout()

    async def prepare_achievements_context(self, game_ids: List[str]) -> Any:
        """Request the achievements that may have changed. The answers are awaited per game."""
        self._achievement_counts = None
        if self._user_info_cache.steam_id is None:
            raise AuthenticationRequired()

        owner = hashlib.sha256(str(self._user_info_cache.steam_id).encode()).hexdigest()
        if self._achievements_owner != owner:
            self._achievements_owner = owner
            self._stats_cache.loads(self._persistent_cache.get("achievements"), owner)

        # The play times tell which games were played since their achievements were last fetched.
        try:
            await self._wait_for_game_times()
            play_times_known = True
        except BackendTimeout:
            logger.warning("No play times from Steam, requesting the achievements of all games")
            play_times_known = False

        # DLCs are not queried: Steam keeps their achievements in the main game.
        games = {}
        for app_id in map(normalize_app_id, game_ids):
            times = self._times_cache.get(app_id) or {}
            play_state = (times.get("last_played"), times.get("time_played"))
            if not play_times_known or self._stats_cache.needs_import(app_id, play_state):
                games[app_id] = play_state

        logger.info("Achievements: %d of %d game(s) may have changed", len(games), len(game_ids))
        await self._websocket_client.refresh_game_stats(games)
        self._achievement_counts = (len(game_ids), 0)

    async def get_unlocked_achievements(self, game_id: str, context: Any) -> List[Achievement]:
        app_id = normalize_app_id(game_id)
        answered = await self._stats_cache.wait_for(app_id)
        if not answered and self._achievement_counts is not None:
            games, unanswered = self._achievement_counts
            self._achievement_counts = (games, unanswered + 1)
        stored = self._stats_cache.get(app_id)
        if stored is None:
            if not answered:
                raise BackendTimeout()
            return []

        achievements = []
        seen = set()
        for achievement in stored:
            key = achievement["id"] or achievement["name"].casefold()
            if key in seen:
                continue
            seen.add(key)
            achievements.append(
                Achievement(
                    achievement["unlock_time"],
                    achievement_id=achievement["id"],
                    achievement_name=achievement["name"],
                )
            )
        return achievements

    def achievements_import_complete(self):
        if self._achievement_counts is not None:
            self._status.achievements_imported(*self._achievement_counts)
            self._achievement_counts = None
        if self._stats_cache.modified and self._achievements_owner is not None:
            self._persistent_cache["achievements"] = self._stats_cache.dump(self._achievements_owner)
            self._persistent_storage_state.modified = True

    async def prepare_game_times_context(self, game_ids: List[str]) -> Any:
        if self._user_info_cache.steam_id is None:
            raise AuthenticationRequired()
        await self._wait_for_game_times()

    async def get_game_time(self, game_id: str, context: Any) -> GameTime:
        game_time = self._times_cache.get(game_id) or {}
        time_played = game_time.get("time_played")
        last_played = game_time.get("last_played")
        if last_played == GAME_DOES_NOT_SUPPORT_LAST_PLAYED_VALUE:
            last_played = None
        return GameTime(game_id, time_played, last_played)

    async def prepare_game_library_settings_context(self, game_ids: List[str]) -> Any:
        if self._user_info_cache.steam_id is None:
            raise AuthenticationRequired()

        collections = await self._websocket_client.retrieve_collections()
        settings: Dict[int, GameLibrarySettings] = {}
        for name, app_ids in collections.items():
            for app_id in app_ids:
                setting = settings.setdefault(int(app_id), GameLibrarySettings(str(app_id), [], False))
                if name.lower() == "hidden":
                    setting.hidden = True
                else:
                    setting.tags.append(name)
        return settings if collections else None

    async def get_game_library_settings(self, game_id: str, context: Any) -> GameLibrarySettings:
        if context is None:
            return GameLibrarySettings(game_id, None, None)
        setting = context.get(int(game_id))
        if setting is None:
            return GameLibrarySettings(game_id, [], False)
        return GameLibrarySettings(game_id, setting.tags, setting.hidden)

    async def get_friends(self):
        if self._user_info_cache.steam_id is None:
            raise AuthenticationRequired()

        friends_ids = await self._websocket_client.get_friends()
        friends_infos = await self._websocket_client.get_friends_info(friends_ids)
        friends_nicknames = await self._websocket_client.get_friends_nicknames()

        friends = []
        for friend_id, user_info in friends_infos.items():
            name = user_info.name
            if friend_id in friends_nicknames:
                name += f" ({friends_nicknames[friend_id]})"
            avatar_hash = user_info.avatar_hash.hex()
            if avatar_hash == NO_AVATAR_SET:
                avatar_hash = DEFAULT_AVATAR_HASH
            avatar_url = AVATAR_URL_TEMPLATE.format(avatar_hash[0:2], avatar_hash)
            friends.append(UserInfo(friend_id, name, avatar_url, STEAMCOMMUNITY_PROFILE_BASE_URL + friend_id))
        return friends

    async def prepare_user_presence_context(self, user_ids: List[str]) -> Any:
        return await self._websocket_client.get_friends_info(user_ids)

    async def get_user_presence(self, user_id: str, context: Any) -> UserPresence:
        user_info = context.get(user_id)
        if user_info is None:
            raise UnknownError(
                f"User {user_id} not in friend list (plugin only supports fetching presence for friends)"
            )
        return await presence_from_user_info(user_info, self._translations_cache)
