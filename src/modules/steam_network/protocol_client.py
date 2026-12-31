import asyncio
import logging
from typing import Any, Callable, List, Optional, Tuple, Dict

from galaxy.api.errors import BackendTimeout, UnknownBackendResponse

from .steam_public_key import SteamPublicKey
from .steam_auth_polling_data import SteamPollingData


from asyncio import Future
from .local_machine_cache import LocalMachineCache
from .protocol.protobuf_client import ProtobufClient, SteamLicense
from .protocol.consts import EResult, EFriendRelationship, EPersonaState
from .friends_cache import FriendsCache
from .games_cache import GamesCache
from .stats_cache import StatsCache
from .user_info_cache import UserInfoCache
from .times_cache import TimesCache
from .authentication_cache import AuthenticationCache

from .enums import TwoFactorMethod, UserActionRequired, GUARD_TYPES
from .utils import get_os, translate_error
from .machine_id import machine_id

from .protocol.messages.steammessages_auth_pb2 import (
    CAuthentication_BeginAuthSessionViaQR_Response,  # pyright: ignore[reportAttributeAccessIssue]
    CAuthentication_BeginAuthSessionViaCredentials_Response,  # pyright: ignore[reportAttributeAccessIssue]
    CAuthentication_PollAuthSessionStatus_Response,  # pyright: ignore[reportAttributeAccessIssue]
    EAuthSessionGuardType,  # pyright: ignore[reportAttributeAccessIssue]
)

from .protocol.messages.steammessages_player_pb2 import (
    CPlayer_GetGameAchievements_Response,  # pyright: ignore[reportAttributeAccessIssue]
    CPlayer_GetUserAchievements_Response,  # pyright: ignore[reportAttributeAccessIssue]
)


logger = logging.getLogger(__name__)
PICS_PACKAGE_BATCH_SIZE = 1000
COLLECTIONS_TIMEOUT = 60

class ProtocolClient:
    _STATUS_FLAG = 1106

    def __init__(self,
        socket,
        friends_cache: FriendsCache,
        games_cache: GamesCache,
        translations_cache: Dict[int, Optional[Any]],
        stats_cache: StatsCache,
        times_cache: TimesCache,
        authentication_cache: AuthenticationCache,
        user_info_cache: UserInfoCache,
        local_machine_cache: LocalMachineCache,
        used_server_cell_id : int,
    ):
        #all of this is being refactored away (eventually), so i'm not bothering type hinting this shit. 
        self._friends_cache : FriendsCache = friends_cache
        self._games_cache : GamesCache = games_cache
        self._translations_cache: Dict[int, Optional[Any]] = translations_cache
        self._stats_cache : StatsCache = stats_cache
        self._authentication_cache : AuthenticationCache = authentication_cache
        self._user_info_cache : UserInfoCache = user_info_cache
        self._times_cache : TimesCache = times_cache

        self._protobuf_client = ProtobufClient(socket)
        #new auth
        self._protobuf_client.rsa_handler = self._rsa_handler
        self._protobuf_client.login_handler = self._login_handler
        self._protobuf_client.qr_login_handler = self._qr_login_handler
        self._protobuf_client.two_factor_update_handler = self._two_factor_update_handler
        self._protobuf_client.poll_status_handler = self._poll_handler
        #old auth
        self._protobuf_client.log_on_token_handler = self._login_token_handler
        self._protobuf_client.log_off_handler = self._log_off_handler
        #retrieve data
        self._protobuf_client.relationship_handler = self._relationship_handler
        self._protobuf_client.user_info_handler = self._friends_cache.update
        self._protobuf_client.user_nicknames_handler = self._user_nicknames_handler
        self._protobuf_client.app_info_handler = self._games_cache.set_app
        self._protobuf_client.app_unavailable_handler = self._games_cache.skip_app
        self._protobuf_client.package_info_handler = self._games_cache.set_package_apps
        self._protobuf_client.package_unavailable_handler = self._games_cache.skip_package
        self._protobuf_client.license_import_handler = self._license_import_handler
        self._protobuf_client.translations_handler = self._translations_handler
        self._protobuf_client.user_achievements_handler = self._user_achievements_handler
        self._protobuf_client.game_achievements_handler = self._game_achievements_handler
        self._protobuf_client.achievement_timeout_handler = self._achievement_timeout_handler
        self._protobuf_client.times_handler = self._times_cache.update_time
        self._protobuf_client.times_import_finished_handler = self._times_cache.times_import_finished

        self._auth_lost_handler = None
        self._rsa_future: Optional[Future] = None
        self._login_future: Optional[Future] = None
        self._qr_login_future: Optional[Future] = None
        self._two_factor_future: Optional[Future] = None
        self._poll_future: Optional[Future] = None
        self._token_login_future: Optional[Future] = None
        self._user_achievements: Dict[str, CPlayer_GetUserAchievements_Response] = {}
        self._game_achievement_schemas: Dict[str, CPlayer_GetGameAchievements_Response] = {}

        self._used_server_cell_id : int = used_server_cell_id
        self._local_machine_cache : LocalMachineCache = local_machine_cache
        if not self._local_machine_cache.machine_id:
            self._local_machine_cache.machine_id = machine_id()
        self._machine_id : bytes = self._local_machine_cache.machine_id

    async def close(self, send_log_off):
        await self._protobuf_client.close(send_log_off)

    async def wait_closed(self):
        await self._protobuf_client.wait_closed()

    async def run(self):
        await self._protobuf_client.run()

    async def finish_handshake(self):
        await self._protobuf_client.say_hello()

    async def get_rsa_public_key(self, username: str, auth_lost_handler) -> Tuple[bool, Optional[SteamPublicKey]]:
        loop = asyncio.get_running_loop()
        self._rsa_future = loop.create_future()
        await self._protobuf_client.get_rsa_public_key(username)

        key:Optional[SteamPublicKey]
        result: EResult
        (result, key) = await self._rsa_future
        self._rsa_future = None
        logger.info ("GOT RSA KEY IN PROTOCOL_CLIENT")
        #If you provide a bad username, it still returns "OK" and gives you rsa key data. i have no idea why. it just does. so we have no way to determine bad login. 
        if result == EResult.OK and key is not None:
            self._auth_lost_handler = auth_lost_handler
            return (True, key)
        #the only way we get here afaik is if steam is down or busy or something network related. 
        else: 
        #    self._auth_lost_handler = auth_lost_handler
            logger.warning(f"Received unknown error, code: {result}")
            #at this point, hopefully key would be null, so the bool part of the tuple would be redundant. but i can't seem to reach this state so idk. 
            return (False, key)

    async def _rsa_handler(self, result: EResult, mod: int, exp: int, timestamp: int) -> None:
        logger.info("In Protocol_Client RSA Handler")
        spk = None
        if (result == EResult.OK):
            spk = SteamPublicKey(mod, exp, timestamp)
        else:
            pass #probably should get the EResult for bad username separetely from the else, but for now this will work. 
        if self._rsa_future is not None:
            self._rsa_future.set_result((result, spk))
        else:
            logger.warning("NO RSA FUTURE SET")

    async def authenticate_password(self, account_name :str, enciphered_password : bytes, timestamp: int, auth_lost_handler:Callable) ->  Optional[SteamPollingData]:
        loop = asyncio.get_running_loop()
        self._login_future = loop.create_future()
        os_value = get_os()

        await self._protobuf_client.log_on_password(account_name, enciphered_password, timestamp, os_value)
        (result, data) = await self._login_future
        self._login_future = None
        if result == EResult.OK:
            self._auth_lost_handler = auth_lost_handler
        elif result in (EResult.InvalidPassword,
                        EResult.InvalidParam,
                        EResult.InvalidSteamID,
                        EResult.AccountNotFound,
                        EResult.InvalidLoginAuthCode,
                        ):
            self._auth_lost_handler = auth_lost_handler
            #TODO: Determine if we need to do anything here
        else: #ServiceUnavailable, RateLimitExceeded
            logger.warning(f"Received unknown error, code: {result}")
            raise translate_error(result)

        return data

    async def _login_handler(self, result: EResult, message : CAuthentication_BeginAuthSessionViaCredentials_Response):
        data : Optional[SteamPollingData] = None
        if (result == EResult.OK):
            if self._user_info_cache.steam_id != message.steamid:
                self._user_info_cache.steam_id = message.steamid;

            methods = {guard_type: method for method, guard_type in GUARD_TYPES.items()}
            allowables_with_message : dict[TwoFactorMethod, str] = {
                methods.get(confirmation.confirmation_type, TwoFactorMethod.Unknown): confirmation.associated_message
                for confirmation in message.allowed_confirmations
            }

            data = SteamPollingData(message.client_id, message.steamid, message.request_id, allowables_with_message)

        if self._login_future is not None:
            self._login_future.set_result((result, data))
        else:
            logger.warning("NO LOGIN FUTURE SET")

    async def begin_qr_login(self) -> CAuthentication_BeginAuthSessionViaQR_Response:
        self._qr_login_future = asyncio.get_running_loop().create_future()
        await self._protobuf_client.log_on_qr(get_os())
        (result, message) = await self._qr_login_future
        self._qr_login_future = None
        if result != EResult.OK or not message.challenge_url:
            raise translate_error(result) if result != EResult.OK else UnknownBackendResponse()
        return message

    async def _qr_login_handler(self, result: EResult, message: CAuthentication_BeginAuthSessionViaQR_Response):
        if self._qr_login_future is not None:
            self._qr_login_future.set_result((result, message))
        else:
            logger.warning("NO QR LOGIN FUTURE SET")

    async def poll_qr_login(self, client_id: int, request_id: bytes, auth_lost_handler: Callable) -> Optional[CAuthentication_PollAuthSessionStatus_Response]:
        """Return the state of a QR login, or None when its code can no longer be used."""
        self._poll_future = asyncio.get_running_loop().create_future()
        await self._protobuf_client.poll_auth_status(client_id, request_id)
        (result, message) = await self._poll_future
        self._poll_future = None
        if result != EResult.OK:
            logger.info("The QR code has expired or was refused, result: %s", result)
            return None
        self._auth_lost_handler = auth_lost_handler
        return message

    async def update_two_factor(self, client_id: int, steam_id:int, code: str, method: TwoFactorMethod, auth_lost_handler:Callable) -> UserActionRequired:
        loop = asyncio.get_running_loop()
        self._two_factor_future = loop.create_future()
        guard_type = GUARD_TYPES.get(method, EAuthSessionGuardType.k_EAuthSessionGuardType_Unknown)
        await self._protobuf_client.update_steamguard_data(client_id, steam_id, code, guard_type)
        result = await self._two_factor_future
        self._two_factor_future = None
        logger.info ("GOT TWO FACTOR UPDATE RESULT IN PROTOCOL CLIENT")
        # Observed results can be OK, InvalidLoginAuthCode, TwoFactorCodeMismatch, Expired, DuplicateRequest.
        ret_code = UserActionRequired.InvalidAuthData
        if (result == EResult.OK or result == EResult.DuplicateRequest):
            ret_code = UserActionRequired.NoActionConfirmLogin
            self._auth_lost_handler = auth_lost_handler
        elif (result == EResult.Expired):
            ret_code = UserActionRequired.TwoFactorExpired
            self._auth_lost_handler = auth_lost_handler
        elif (result == EResult.InvalidLoginAuthCode or result == EResult.TwoFactorCodeMismatch):
            ret_code = UserActionRequired.InvalidAuthData
            self._auth_lost_handler = auth_lost_handler
        else:
            raise translate_error(result)
        return ret_code

    async def _two_factor_update_handler(self, result: EResult, agreement_session_url:str):
        if self._two_factor_future is not None:
            self._two_factor_future.set_result(result)
        else:
            logger.warning("NO TWO FACTOR FUTURE SET")

    async def check_auth_status(self, client_id:int, request_id:bytes, two_factor_is_confirm: bool, auth_lost_handler:Callable) -> Tuple[UserActionRequired, Optional[int]]:
        loop = asyncio.get_running_loop()
        self._poll_future = loop.create_future()

        await self._protobuf_client.poll_auth_status(client_id, request_id)
        result:EResult
        data:CAuthentication_PollAuthSessionStatus_Response
        (result, data) = await self._poll_future
        self._poll_future = None #we may have to redo the poll so reset this value to null. 
        # eresult can be OK, Expired, FileNotFound, Fail
        if result == EResult.OK:
            #ok just means the poll was successful. it doesn't tell us if we logged in. The only way i know of to check that is the refresh token having data. 
            if (data.refresh_token):
                self._auth_lost_handler = auth_lost_handler
                #uint64 new_client_id = 1 [(description) = "if challenge is old, this is the new client id"];
                #string new_challenge_url = 2 [(description) = "if challenge is old, this is the new challenge ID to re-render for mobile confirmation"];
                #string refresh_token = 3 [(description) = "if login has been confirmed, this is the requestor's new refresh token"];
                #string access_token = 4 [(description) = "if login has been confirmed, this is a new token subordinate to refresh_token"];
                #bool had_remote_interaction = 5 [(description) = "whether or not the auth session appears to have had remote interaction from a potential confirmer"];
                #string account_name = 6 [(description) = "account name of authenticating account, for use by UI layer"];
                #string new_guard_data = 7 [(description) = "if login has been confirmed, may contain remembered machine ID for future login"];
                #string agreement_session_url = 8 [(description) = "agreement the user needs to agree to"];

                self._user_info_cache.refresh_token = data.refresh_token
                self._user_info_cache.persona_name = data.account_name
                self._user_info_cache.access_token = data.access_token
                #self._user_info_cache.guard_data = data.new_guard_data #seems to not be required.
                
                return (UserActionRequired.NoActionConfirmToken, data.new_client_id)
            else:
                return (UserActionRequired.NoActionConfirmLogin, data.new_client_id)
        elif result == EResult.Expired:
            self._auth_lost_handler = auth_lost_handler
            return (UserActionRequired.TwoFactorExpired, data.new_client_id)
        elif result == EResult.FileNotFound: #confirmed occurs with mobile confirm if you don't confirm it. May occur elsewhere, but that is unknown/unexpected.
            self._auth_lost_handler = auth_lost_handler
            if (two_factor_is_confirm):
                return (UserActionRequired.NoActionConfirmLogin, data.new_client_id)
            else:
                logger.warning("Received a file not found but were not using mobile confirm. This is unexpected, but seems to occur when you time out a 2FA code.")
                return (UserActionRequired.TwoFactorExpired, data.new_client_id)
        #TODO: This will likely error if the code is bad. Figure out what to do here. 
        else:
            raise translate_error(result)

    async def _poll_handler(self, result: EResult, message : CAuthentication_PollAuthSessionStatus_Response):
        if self._poll_future is not None:
            self._poll_future.set_result((result, message))
        else:
            logger.warning("NO FUTURE SET")

    async def finalize_login(self, username:str, steam_id:int, refresh_token:str, auth_lost_handler : Callable) -> UserActionRequired:
        loop = asyncio.get_running_loop()
        self._token_login_future = loop.create_future()

        os_value = get_os()

        await self._protobuf_client.send_log_on_token_message(username, steam_id, refresh_token, self._used_server_cell_id, self._machine_id, os_value)
        (result, steam_id) = await self._token_login_future
        self._token_login_future = None

        if (steam_id is not None and self._user_info_cache.steam_id != steam_id):
            self._user_info_cache.steam_id = steam_id

        if result == EResult.OK:
            self._auth_lost_handler = auth_lost_handler
        elif result == EResult.AccessDenied:
            return UserActionRequired.InvalidAuthData
        elif result == EResult.Expired:
            return UserActionRequired.InvalidAuthData
        else:
            logger.warning(f"authenticate_token failed with code: {result}")
            raise translate_error(result)

        return UserActionRequired.NoActionRequired

    async def _login_token_handler(self, result: EResult, steam_id : Optional[int], account_id: Optional[int]):
        if self._token_login_future is not None:
            self._token_login_future.set_result((result, steam_id))
        else:
            # sometimes Steam sends LogOnResponse message even if plugin didn't send LogOnRequest
            # known example is LogOnResponse with result=EResult.TryAnotherCM
            raise translate_error(result)

    async def import_game_stats(self, game_ids):
        already_requested = self._protobuf_client.requested_achievements()
        for game_id in game_ids:
            if game_id in already_requested:
                continue
            self._user_achievements.pop(game_id, None)
            self._game_achievement_schemas.pop(game_id, None)
            self._protobuf_client.queue_job({"job_name": "import_game_stats", "game_id": game_id})

    async def import_game_times(self):
        self._protobuf_client.queue_job({"job_name": "import_game_times"}, urgent=True)

    async def retrieve_collections(self):
        event = self._protobuf_client.collections['event']
        event.clear()
        self._protobuf_client.collections['collections'] = dict()
        self._protobuf_client.queue_job({"job_name": "import_collections"}, urgent=True)
        try:
            async with asyncio.timeout(COLLECTIONS_TIMEOUT):
                await event.wait()
        except TimeoutError:
            raise BackendTimeout()
        return self._protobuf_client.collections['collections'].copy()

    async def _log_off_handler(self, result):
        logger.warning("Logged off, result: %d", result)
        if self._auth_lost_handler is not None:
            await self._auth_lost_handler(translate_error(result))

    async def _relationship_handler(self, incremental, friends):
        logger.info("Received %d relationships (incremental: %s)", len(friends), incremental)
        initial_friends = []
        new_friends = []
        for user_id, relationship in friends.items():
            if relationship == EFriendRelationship.Friend:
                if incremental:
                    self._friends_cache.add(user_id)
                    new_friends.append(user_id)
                else:
                    initial_friends.append(user_id)
            elif relationship == EFriendRelationship.None_:
                assert incremental
                self._friends_cache.remove(user_id)

        if not incremental:
            self._friends_cache.reset(initial_friends)
            # set online state to get friends statuses
            await self._protobuf_client.set_persona_state(EPersonaState.Invisible)
            await self._protobuf_client.get_friends_statuses()
            await self._protobuf_client.get_user_infos(initial_friends, self._STATUS_FLAG)

        if new_friends:
            await self._protobuf_client.get_friends_statuses()
            await self._protobuf_client.get_user_infos(new_friends, self._STATUS_FLAG)

    async def _user_nicknames_handler(self, nicknames):
        logger.info("Received %d nicknames", len(nicknames))
        self._friends_cache.update_nicknames(nicknames)

    async def _license_import_handler(self, steam_licenses: List[SteamLicense]):
        licenses_to_import = self._games_cache.start_packages_import(steam_licenses)
        logger.info("Handling %d licenses, requesting details of %d", len(steam_licenses), len(licenses_to_import))

        for offset in range(0, len(licenses_to_import), PICS_PACKAGE_BATCH_SIZE):
            await self._protobuf_client.get_packages_info(licenses_to_import[offset:offset + PICS_PACKAGE_BATCH_SIZE])

    async def _translations_handler(self, appid, translations=None):
        if appid and translations:
            self._translations_cache[appid] = translations[0]
        elif appid not in self._translations_cache:
            self._translations_cache[appid] = None
            await self._protobuf_client.get_presence_localization(appid)

    def _user_achievements_handler(
        self,
        game_id: str,
        response: CPlayer_GetUserAchievements_Response,
    ):
        logger.debug("Received user achievements for %s", game_id)
        self._user_achievements[game_id] = response
        self._merge_achievement_responses(game_id)

    def _game_achievements_handler(
        self,
        game_id: str,
        response: CPlayer_GetGameAchievements_Response,
    ):
        logger.debug("Received achievement schema for %s", game_id)
        self._game_achievement_schemas[game_id] = response
        self._merge_achievement_responses(game_id)

    def _merge_achievement_responses(self, game_id: str):
        user_response = self._user_achievements.get(game_id)
        game_response = self._game_achievement_schemas.get(game_id)
        if user_response is None or game_response is None:
            return

        self._user_achievements.pop(game_id, None)
        self._game_achievement_schemas.pop(game_id, None)

        achievement_schemas = {
            achievement.internal_key: achievement
            for achievement in game_response.achievements
        }
        unlocked_achievements = []
        missing_schema_count = 0
        name_only_count = 0
        for achievement in user_response.achievements:
            if not achievement.unlocked or achievement.unlock_time <= 0:
                continue
            schema = achievement_schemas.get(achievement.internal_key)
            if schema is None:
                missing_schema_count += 1
                logger.warning(
                    "No achievement schema for key %s in game %s",
                    achievement.internal_key,
                    game_id,
                )
                continue
            # internal_key only joins the two Steam responses. Galaxy expects
            # the public API name (internal_name), e.g. Starfield "52", not 1043.
            achievement_id = schema.internal_name or None
            name = schema.localized_name.strip() or schema.internal_name
            if not achievement_id and not name:
                missing_schema_count += 1
                logger.warning(
                    "No usable achievement identifier or name for key %s in game %s",
                    achievement.internal_key,
                    game_id,
                )
                continue
            if achievement_id is None:
                name_only_count += 1
            unlocked_achievements.append({
                "id": achievement_id,
                "unlock_time": achievement.unlock_time,
                "name": name.strip() or name,
            })

        logger.debug(
            "Achievement mapping for %s: schema=%d, user_entries=%d, "
            "exported=%d, name_only=%d, missing_schema=%d",
            game_id,
            len(game_response.achievements),
            len(user_response.achievements),
            len(unlocked_achievements),
            name_only_count,
            missing_schema_count,
        )
        self._stats_cache.update(game_id, unlocked_achievements)

    def _achievement_timeout_handler(self, game_id: str):
        self._user_achievements.pop(game_id, None)
        self._game_achievement_schemas.pop(game_id, None)
        self._stats_cache.fail([game_id])
