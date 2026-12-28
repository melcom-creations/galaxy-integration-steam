import asyncio
import gzip
import json
import logging
import socket as sock
import struct
import ipaddress
from itertools import count
from typing import Awaitable, Callable, Dict, Optional, Any, List, NamedTuple, Iterator

import base64

import vdf

from websockets.legacy.client import WebSocketClientProtocol

from .consts import EMsg, EResult, EAccountType, EFriendRelationship, EPersonaState
from .messages.steammessages_base_pb2 import (
    CMsgMulti,
    CMsgProtoBufHeader,
)
from .messages.steammessages_clientserver_login_pb2 import (
    CMsgClientAccountInfo,
    CMsgClientHeartBeat,
    CMsgClientHello,
    CMsgClientLoggedOff,
    CMsgClientLogOff,
    CMsgClientLogon,
    CMsgClientLogonResponse,
)
from .messages.steammessages_auth_pb2 import (
    CAuthentication_BeginAuthSessionViaCredentials_Request,
    CAuthentication_BeginAuthSessionViaCredentials_Response,
    CAuthentication_GetPasswordRSAPublicKey_Request,
    CAuthentication_GetPasswordRSAPublicKey_Response,
    CAuthentication_PollAuthSessionStatus_Request,
    CAuthentication_PollAuthSessionStatus_Response,
    CAuthentication_UpdateAuthSessionWithSteamGuardCode_Request,
    CAuthentication_UpdateAuthSessionWithSteamGuardCode_Response,
    EAuthSessionGuardType,
    EAuthTokenPlatformType,
)
from .messages.steammessages_player_pb2 import (
    CPlayer_GetGameAchievements_Request,
    CPlayer_GetGameAchievements_Response,
    CPlayer_GetLastPlayedTimes_Request,
    CPlayer_GetLastPlayedTimes_Response,
    CPlayer_GetUserAchievements_Request,
    CPlayer_GetUserAchievements_Response,
)
from .messages.steammessages_clientserver_friends_pb2 import (
    CMsgClientChangeStatus,
    CMsgClientFriendsList,
    CMsgClientPersonaState,
    CMsgClientPlayerNicknameList,
    CMsgClientRequestFriendData,
)
from .messages.steammessages_clientserver_pb2 import (
    CMsgClientLicenseList,
)
from .messages.steammessages_chat_pb2 import (
    CChat_RequestFriendPersonaStates_Request,
)
from .messages.steammessages_clientserver_appinfo_pb2 import (
    CMsgClientPICSProductInfoRequest,
    CMsgClientPICSProductInfoResponse,
)
from .messages.service_cloudconfigstore_pb2 import (
    CCloudConfigStore_Download_Request,
    CCloudConfigStore_Download_Response,
    CCloudConfigStore_NamespaceVersion,
)
from .messages.steammessages_webui_friends_pb2 import (
    CCommunity_GetAppRichPresenceLocalization_Request,
    CCommunity_GetAppRichPresenceLocalization_Response,
)

from .steam_types import SteamId, ProtoUserInfo

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
LOG_SENSITIVE_DATA = False
MAX_INFLIGHT_JOBS = 8
ACHIEVEMENT_RESPONSE_TIMEOUT = 30
MAX_ACHIEVEMENT_ATTEMPTS = 3
ACHIEVEMENT_RETRY_DELAY = 2

GET_APP_RICH_PRESENCE = "Community.GetAppRichPresenceLocalization#1"
GET_LAST_PLAYED_TIMES = 'Player.ClientGetLastPlayedTimes#1'
CLOUD_CONFIG_DOWNLOAD = 'CloudConfigStore.Download#1'
REQUEST_FRIEND_PERSONA_STATES = "Chat.RequestFriendPersonaStates#1"
GET_RSA_KEY = "Authentication.GetPasswordRSAPublicKey#1"
LOGIN_CREDENTIALS = "Authentication.BeginAuthSessionViaCredentials#1"
UPDATE_TWO_FACTOR = "Authentication.UpdateAuthSessionWithSteamGuardCode#1"
CHECK_AUTHENTICATION_STATUS = "Authentication.PollAuthSessionStatus#1"
GET_GAME_ACHIEVEMENTS = "Player.GetGameAchievements#1"
GET_USER_ACHIEVEMENTS = "Player.GetUserAchievements#1"


class SteamLicense(NamedTuple):
    license: CMsgClientLicenseList.License  # type: ignore[name-defined]
    shared: bool


class ProtobufClient:
    _PROTO_MASK = 0x80000000
    _ACCOUNT_ID_MASK = 0x0110000100000000
    _IP_OBFUSCATION_MASK = 0x606573A4
    _MSG_PROTOCOL_VERSION = 65580
    _MSG_CLIENT_PACKAGE_VERSION = 1561159470

    def __init__(self, set_socket : WebSocketClientProtocol):
        self._socket :                      WebSocketClientProtocol = set_socket
        #new auth flow
        self.rsa_handler:                   Optional[Callable[[EResult, int, int, int], Awaitable[None]]] = None
        self.login_handler:                 Optional[Callable[[EResult,CAuthentication_BeginAuthSessionViaCredentials_Response], Awaitable[None]]] = None
        self.two_factor_update_handler:     Optional[Callable[[EResult, str], Awaitable[None]]] = None
        self.poll_status_handler:           Optional[Callable[[EResult, CAuthentication_PollAuthSessionStatus_Response], Awaitable[None]]] = None
        #old auth flow. Used to confirm login and repeat logins using the refresh token.
        self.log_on_token_handler:          Optional[Callable[[EResult, Optional[int], Optional[int]], Awaitable[None]]] = None
        self._heartbeat_task:               Optional[asyncio.Task] = None #keeps our connection alive, essentially, by pinging the steam server.
        self.log_off_handler:               Optional[Callable[[EResult], Awaitable[None]]] = None
        #retrive information
        self.relationship_handler:          Optional[Callable[[bool, Dict[int, EFriendRelationship]], Awaitable[None]]] = None
        self.user_info_handler:             Optional[Callable[[int, ProtoUserInfo], Awaitable[None]]] = None
        self.user_nicknames_handler:        Optional[Callable[[dict], Awaitable[None]]] = None
        self.license_import_handler:        Optional[Callable[[List[SteamLicense]], Awaitable[None]]] = None
        self.app_info_handler:              Optional[Callable] = None
        self.package_info_handler:          Optional[Callable[[str], None]] = None
        self.translations_handler:          Optional[Callable[[int, Any], Awaitable[None]]] = None
        self.game_achievements_handler:     Optional[Callable[[str, Any], Any]] = None
        self.user_achievements_handler:     Optional[Callable[[str, Any], Any]] = None
        self.confirmed_steam_id:            Optional[int] = None #this should only be set when the steam id is confirmed. this occurs when we actually complete the login. before then, it will cause errors.
        self.times_handler:                 Optional[Callable[[int, int, int], Awaitable[None]]] = None
        self.times_import_finished_handler: Optional[Callable[[bool], Awaitable[None]]] = None
        self.achievement_timeout_handler:   Optional[Callable[[str], Any]] = None
        self._session_id:                   Optional[int] = None
        self._job_id_iterator:              Iterator[int] = count(1) #this is actually clever. A lazy iterator that increments every time you call next.
        self._job_context_map:              Dict[int, str] = {}
        self._achievement_job_ids:          Dict[str, set] = {}
        self._achievement_request_types:    Dict[int, str] = {}
        self._achievement_attempts:         Dict[str, int] = {}
        self._achievement_generation = 0
        self._achievement_timeout_tasks:    Dict[str, asyncio.Task] = {}
        self.job_list : List[Dict[str, Any]] = []

        self.collections = {'event': asyncio.Event(),
                            'collections': dict()}
        self._run_task:                     Optional[asyncio.Task] = None
        self._closing = False
        self._closing_tasks: List[asyncio.Task] = []

    async def close(self, send_log_off):
        if self._closing:
            return
        self._closing = True
        self._closing_tasks = [task for task in (
            self._run_task, self._heartbeat_task,
            *self._achievement_timeout_tasks.values(),
        ) if task is not None and task is not asyncio.current_task()]
        for task in self._closing_tasks:
            task.cancel()
        self._achievement_timeout_tasks.clear()
        self._achievement_job_ids.clear()
        self._achievement_request_types.clear()
        self._achievement_attempts.clear()
        self._job_context_map.clear()
        self._achievement_generation += 1
        self.job_list.clear()
        if send_log_off:
            await self.send_log_off_message()

    async def wait_closed(self):
        if self._closing_tasks:
            await asyncio.gather(*self._closing_tasks, return_exceptions=True)
            self._closing_tasks.clear()

    async def cancel_game_stats_import(self):
        self._achievement_generation += 1
        self.job_list[:] = [job for job in self.job_list if job['job_name'] != "import_game_stats"]
        tasks = list(self._achievement_timeout_tasks.values())
        self._achievement_timeout_tasks.clear()
        self._achievement_job_ids.clear()
        self._achievement_request_types.clear()
        self._achievement_attempts.clear()
        self._job_context_map.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run(self):
        if self._closing:
            return
        if self._run_task is not None:
            raise RuntimeError("Steam protocol receive loop is already running")
        self._run_task = asyncio.current_task()
        try:
            await self._run_loop()
        finally:
            self._run_task = None

    async def _dispatch_queued_jobs(self):
        for job in self.job_list[:MAX_INFLIGHT_JOBS].copy():
            if self._closing:
                return
            if job not in self.job_list:
                continue
            # Unrelated packets do not complete pending achievement request pairs.
            if job['job_name'] == "import_game_stats" and len(self._achievement_job_ids) >= MAX_INFLIGHT_JOBS:
                break
            logger.info(f"New job on list {job}")
            if job['job_name'] == "import_game_stats":
                await self._import_game_stats(
                    job['game_id'], job.get('request_types'), job.get('attempt', 1),
                    job.get('generation', self._achievement_generation),
                )
            elif job['job_name'] == "import_collections":
                await self._import_collections()
            elif job['job_name'] == "import_game_times":
                await self._import_game_time()
            else:
                logger.warning(f'Unknown job {job}')
            if job in self.job_list:
                self.job_list.remove(job)

    async def _run_loop(self):
        while not self._closing:
            await self._dispatch_queued_jobs()
            try:
                # Receive in the owning task: cancellation cannot leave a child
                # recv() behind to compete with the next connection attempt.
                async with asyncio.timeout(10):
                    packet = await self._socket.recv()
                await self._process_packet(packet)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError: #occurs when we cancel the recv. only should occur if the socket is closing anyway.
                break

    async def _send_service_method_with_name(self, message, target_job_name: str):
        emsg = EMsg.ServiceMethodCallFromClientNonAuthed if self.confirmed_steam_id is None else EMsg.ServiceMethodCallFromClient;
        job_id = next(self._job_id_iterator)
        await self._send(emsg, message, source_job_id=job_id, target_job_name= target_job_name)

    #new workflow:  say hello -> get rsa public key -> log on with password -> handle steam guard -> confirm login
    #unlike how websocket client does this (currently), these functions are written separately for clarity and sanity.

    async def say_hello(self):
        """Say Hello to the server. Necessary before sending non-authed calls.

            If we don't do this, they will just shut down the websocket connection gracefully with "OK", which is most definitely not "OK"
        """
        message = CMsgClientHello()
        message.protocol_version = self._MSG_PROTOCOL_VERSION
        await self._send(EMsg.ClientHello,message)

    #send the get rsa key request
    async def get_rsa_public_key(self, account_name: str):
        """ Send a request to steam's servers for them to generate a public key for the account name provided. 
        
        Each request generates a unique key for each login attempt, so this cannot be cached. It's also not vulnerable to replay attacks. 
        """
        message = CAuthentication_GetPasswordRSAPublicKey_Request()
        message.account_name = account_name
        await self._send_service_method_with_name(message, GET_RSA_KEY) #parsed from SteamKit's gobbledygook

    #process the received the rsa key response. Because we will need all the information about this process, we send the entire message up the chain.
    async def _process_rsa(self, result, body):
        """ Receive the response to the RSA request sent in get_rsa_public_key
        
        parses the message and retrieves the data from it, then sends this along to the handler so it can further process it.
        """
        message = CAuthentication_GetPasswordRSAPublicKey_Response()
        message.ParseFromString(body)
        logger.info("Received RSA KEY")
        if (self.rsa_handler is not None):
            await self.rsa_handler(result, int(message.publickey_mod, 16), int(message.publickey_exp, 16), message.timestamp)
        else:
            logger.warning("NO RSA HANDLER SET!")

    async def log_on_password(self, account_name, enciphered_password: bytes, timestamp: int, os_value):
        """Send a request to begin authentication using a user name and enciphered password. 


        """
        friendly_name: str = sock.gethostname() + " (GOG Galaxy)"

        message = CAuthentication_BeginAuthSessionViaCredentials_Request()

        message.account_name = account_name
        message.encrypted_password = base64.b64encode(enciphered_password) #i think it needs to be in this format, we can try doing it without after if it doesn't work.
        message.website_id = "Client"
        message.device_friendly_name = friendly_name
        message.encryption_timestamp = timestamp
        message.platform_type = EAuthTokenPlatformType.k_EAuthTokenPlatformType_SteamClient #no idea if this line will work.
        #message.persistence = ESessionPersistence.k_ESessionPersistence_Persistent # this is the default value and i have no idea how reflected enums work in python.

        #device details is readonly. So we can't do this the easy way by creating a new instance and populating it directly. 
        #so let's do it the hard way.
        message.device_details.device_friendly_name = friendly_name
        message.device_details.os_type = os_value if os_value >= 0 else 0
        message.device_details.platform_type= EAuthTokenPlatformType.k_EAuthTokenPlatformType_SteamClient
        
        logger.info("Sending log on message using credentials in new authorization workflow")

        await self._send_service_method_with_name(message, LOGIN_CREDENTIALS)

    async def _process_login(self, result, body):
        message = CAuthentication_BeginAuthSessionViaCredentials_Response()
        message.ParseFromString(body)
        logger.info("Processing Login Response!")
        """
        client_id : int #the id assigned to us.
        steamid : int #the id of the user that signed in
        request_id : bytes #unique request id. needed for the polling function.
        interval : float #interval to poll on.
        allowed_confirmations : List[CAuthentication_AllowedConfirmation] #possible ways to authenticate for 2FA if needed.
        #    Note: Possible values:
        #       k_EAuthSessionGuardType_Unknown, k_EAuthSessionGuardType_None, k_EAuthSessionGuardType_EmailCode = 2, k_EAuthSessionGuardType_DeviceCode = 3,
        #       k_EAuthSessionGuardType_DeviceConfirmation = 4, k_EAuthSessionGuardType_EmailConfirmation = 5, k_EAuthSessionGuardType_MachineToken = 6,
        #   For the sake of copypasta, we're only supporting EmailCode, DeviceCode, and None. Unknown is expected, somewhat, but it's an error.
        weak_token : string #ignored
        agreement_session_url: string #ignored?
        extended_error_message : string #used for errors.
        """
        ##TODO: IF WE GET ERRORS UNSET THIS.
        #if (self.steam_id is None and message.steamid is not None):
        #    self.steam_id = message.steamidd
        if (self.login_handler is not None):
            await self.login_handler(result, message)
        else:
            logger.warning("NO LOGIN HANDLER SET!")

    async def update_steamguard_data(self, client_id: int, steam_id:int, code:str, code_type:EAuthSessionGuardType):
        message = CAuthentication_UpdateAuthSessionWithSteamGuardCode_Request()

        message.client_id = client_id
        message.steamid= steam_id
        message.code = code
        message.code_type = code_type

        await self._send_service_method_with_name(message, UPDATE_TWO_FACTOR)

    async def _process_steamguard_update(self, result, body):
        message = CAuthentication_UpdateAuthSessionWithSteamGuardCode_Response()
        message.ParseFromString(body)
        logger.info("Processing Two Factor Response!")
        #this gives us a confirm url, but as of this writing we can ignore it. so, just the result is necessary.

        if (self.two_factor_update_handler is not None):
            await self.two_factor_update_handler(result, message.agreement_session_url)
        else:
            logger.warning("NO TWO-FACTOR HANDLER SET!")

    async def poll_auth_status(self, client_id:int, request_id:bytes):
        message = CAuthentication_PollAuthSessionStatus_Request()
        message.client_id = client_id
        message.request_id = request_id

        await self._send_service_method_with_name(message, CHECK_AUTHENTICATION_STATUS)

    async def _process_auth_poll_status(self, result, body):
        message = CAuthentication_PollAuthSessionStatus_Response()
        message.ParseFromString(body)

        if (self.poll_status_handler is not None):
            await self.poll_status_handler(result, message)
        else:
            logger.warning("NO POLL STATUS HANDLER SET!")

    #old auth flow. Still necessary for remaining logged in and confirming after doing the new auth flow. 
    async def _get_obfuscated_private_ip(self) -> int:
        logger.info('Websocket state is: %s' % self._socket.state.name)
        await self._socket.ensure_open()
        host, port = self._socket.local_address
        ip = int(ipaddress.IPv4Address(host))
        obfuscated_ip = ip ^ self._IP_OBFUSCATION_MASK
        logger.debug(f"Local obfuscated IP: {obfuscated_ip}")
        return obfuscated_ip

    async def send_log_on_token_message(self, account_name: str, steam_id:int, access_token: str, cell_id: int, machine_id: bytes, os_value: int):
        
        resetSteamIDAfterThisCall : bool = False
        if (self.confirmed_steam_id is None):
            resetSteamIDAfterThisCall = True
            self.confirmed_steam_id = steam_id

        message = CMsgClientLogon()
        message.client_supplied_steam_id = steam_id
        message.protocol_version = self._MSG_PROTOCOL_VERSION
        message.client_package_version = self._MSG_CLIENT_PACKAGE_VERSION
        message.cell_id = cell_id
        message.client_language = "english"
        message.client_os_type = os_value if os_value >= 0 else 0
        message.obfuscated_private_ip.v4 = await self._get_obfuscated_private_ip()
        message.qos_level = 3
        message.machine_id = machine_id
        message.account_name = account_name
        message.should_remember_password = True #even though we don't use a password, this must be true or the refresh token is automatically revoked when we log out. 
        message.eresult_sentryfile = EResult.FileNotFound
        message.machine_name = sock.gethostname()
        message.access_token = access_token
        logger.info("Sending log on message using access token")
        awaitMe = self._send(EMsg.ClientLogon, message)
        if (resetSteamIDAfterThisCall):
            self.confirmed_steam_id = None
        await awaitMe


    async def _heartbeat(self, interval):
        message = CMsgClientHeartBeat()
        while True:
            await asyncio.sleep(interval)
            await self._send(EMsg.ClientHeartBeat, message)

    async def _process_client_log_on_response(self, body):
        logger.debug("Processing message ClientLogOnResponse")
        message = CMsgClientLogonResponse()
        message.ParseFromString(body)
        result = message.eresult
        interval = message.heartbeat_seconds
        if result == EResult.OK:
            self.confirmed_steam_id = message.client_supplied_steamid
            self._heartbeat_task = asyncio.create_task(self._heartbeat(interval))
        else:
            logger.info(f"Failed to log on, reason : {message}")
            logger.info(f"Extended info : {message.eresult_extended}")

        if self.log_on_token_handler is not None:
            account_id = message.client_supplied_steamid - self._ACCOUNT_ID_MASK if message.client_supplied_steamid else None
            await self.log_on_token_handler(result, message.client_supplied_steamid, account_id)
        else:
            logger.warning("NO LOGIN TOKEN HANDLER SET!")

    async def send_log_off_message(self):
        message = CMsgClientLogOff()
        logger.info("Sending log off message")
        try:
            await self._send(EMsg.ClientLogOff, message)
        except Exception as e:
            logger.error(f"Unable to send logoff message {repr(e)}")

    #retrieve info

    async def _import_game_stats(self, game_id, request_types=None, attempt=1, generation=None):
        if self.confirmed_steam_id is None:
            raise RuntimeError("Cannot import achievements before Steam login completes")
        if generation is None:
            generation = self._achievement_generation
        if self._closing or generation != self._achievement_generation:
            return
        normalized_game_id = str(game_id)
        if request_types is None:
            request_types = (GET_USER_ACHIEVEMENTS, GET_GAME_ACHIEVEMENTS)
        logger.info("Importing achievements for %s via Steam Player service (attempt %d/%d)",
                    game_id, attempt, MAX_ACHIEVEMENT_ATTEMPTS)
        job_ids = set()
        for request_type in request_types:
            if request_type == GET_USER_ACHIEVEMENTS:
                request = CPlayer_GetUserAchievements_Request()
                request.steamid = self.confirmed_steam_id
            else:
                request = CPlayer_GetGameAchievements_Request()
                request.language = "english"
            request.appid = int(game_id)
            job_id = next(self._job_id_iterator)
            job_ids.add(job_id)
            self._job_context_map[job_id] = normalized_game_id
            self._achievement_request_types[job_id] = request_type
            await self._send(EMsg.ServiceMethodCallFromClient, request, job_id, None, request_type)
            if self._closing or generation != self._achievement_generation:
                for stale_job_id in job_ids:
                    self._job_context_map.pop(stale_job_id, None)
                    self._achievement_request_types.pop(stale_job_id, None)
                return
        self._achievement_attempts[normalized_game_id] = attempt
        self._achievement_job_ids[normalized_game_id] = job_ids
        self._achievement_timeout_tasks[normalized_game_id] = asyncio.create_task(
            self._expire_achievement_request(normalized_game_id)
        )

    async def _expire_achievement_request(self, game_id: str):
        try:
            await asyncio.sleep(ACHIEVEMENT_RESPONSE_TIMEOUT)
            pending_job_ids = self._achievement_job_ids.pop(game_id, set())
            request_types = sorted({self._achievement_request_types.pop(job_id)
                                    for job_id in pending_job_ids})
            for job_id in pending_job_ids:
                self._job_context_map.pop(job_id, None)
            if not pending_job_ids:
                return
            attempt = self._achievement_attempts[game_id]
            if attempt < MAX_ACHIEVEMENT_ATTEMPTS:
                delay = ACHIEVEMENT_RETRY_DELAY * (2 ** (attempt - 1))
                logger.warning(
                    "Achievement responses timed out for %s after %ds (%d response(s) missing); "
                    "retrying attempt %d/%d after %ds",
                    game_id, ACHIEVEMENT_RESPONSE_TIMEOUT, len(pending_job_ids),
                    attempt + 1, MAX_ACHIEVEMENT_ATTEMPTS, delay,
                )
                # Keep completed halves and retry missing responses through the bounded queue.
                await asyncio.sleep(delay)
                if not self._closing:
                    self.job_list.append({
                        "job_name": "import_game_stats", "game_id": game_id,
                        "request_types": request_types, "attempt": attempt + 1,
                        "generation": self._achievement_generation,
                    })
                return
            self._achievement_attempts.pop(game_id, None)
            logger.warning(
                "Achievement responses timed out for %s after %ds (%d response(s) missing); "
                "all %d attempts exhausted",
                game_id, ACHIEVEMENT_RESPONSE_TIMEOUT, len(pending_job_ids), MAX_ACHIEVEMENT_ATTEMPTS,
            )
            if self.achievement_timeout_handler is not None:
                result = self.achievement_timeout_handler(game_id)
                if asyncio.iscoroutine(result):
                    await result
        except asyncio.CancelledError:
            return
        finally:
            if self._achievement_timeout_tasks.get(game_id) is asyncio.current_task():
                self._achievement_timeout_tasks.pop(game_id, None)

    async def _import_game_time(self):
        logger.info("Importing game times")
        job_id = next(self._job_id_iterator)
        message = CPlayer_GetLastPlayedTimes_Request()
        message.min_last_played = 0
        await self._send(EMsg.ServiceMethodCallFromClient, message, job_id, None, GET_LAST_PLAYED_TIMES)

    async def set_persona_state(self, state):
        message = CMsgClientChangeStatus()
        message.persona_state = state
        await self._send(EMsg.ClientChangeStatus, message)

    async def get_friends_statuses(self):
        job_id = next(self._job_id_iterator)
        message = CChat_RequestFriendPersonaStates_Request()
        await self._send(EMsg.ServiceMethodCallFromClient, message, job_id, None, REQUEST_FRIEND_PERSONA_STATES)

    async def get_user_infos(self, users, flags):
        message = CMsgClientRequestFriendData()
        message.friends.extend(users)
        message.persona_state_requested = flags
        await self._send(EMsg.ClientRequestFriendData, message)

    async def _import_collections(self):
        job_id = next(self._job_id_iterator)
        message = CCloudConfigStore_Download_Request()
        message_inside = CCloudConfigStore_NamespaceVersion()
        message_inside.enamespace = 1
        message.versions.append(message_inside)
        await self._send(EMsg.ServiceMethodCallFromClient, message, job_id, None, CLOUD_CONFIG_DOWNLOAD)

    async def get_packages_info(self, steam_licenses: List[SteamLicense]):
        logger.info("Sending call %s with %d package_ids", repr(EMsg.ClientPICSProductInfoRequest), len(steam_licenses))
        message = CMsgClientPICSProductInfoRequest()

        for steam_license in steam_licenses:
            info = message.packages.add()
            info.packageid = steam_license.license.package_id
            info.access_token = steam_license.license.access_token

        await self._send(EMsg.ClientPICSProductInfoRequest, message)

    async def get_apps_info(self, app_ids):
        logger.info("Sending call %s with %d app_ids", repr(EMsg.ClientPICSProductInfoRequest), len(app_ids))
        message = CMsgClientPICSProductInfoRequest()

        for app_id in app_ids:
            info = message.apps.add()
            info.appid = int(app_id)

        await self._send(EMsg.ClientPICSProductInfoRequest, message)

    async def get_presence_localization(self, appid, language='english'):
        logger.info(f"Sending call for rich presence localization with {appid}, {language}")
        message = CCommunity_GetAppRichPresenceLocalization_Request()

        message.appid = appid
        message.language = language

        job_id = next(self._job_id_iterator)
        await self._send(EMsg.ServiceMethodCallFromClient, message, job_id, None,
                         target_job_name= GET_APP_RICH_PRESENCE)


    async def _send(
        self,
        emsg,
        message,
        source_job_id=None,
        target_job_id=None,
        target_job_name=None
    ):
        proto_header = CMsgProtoBufHeader()
        if self.confirmed_steam_id is not None:
            proto_header.steamid = self.confirmed_steam_id
        else:
            proto_header.steamid = 0 + self._ACCOUNT_ID_MASK
        if self._session_id is not None:
            proto_header.client_sessionid = self._session_id
        if source_job_id is not None:
            proto_header.jobid_source = source_job_id
        if target_job_id is not None:
            proto_header.jobid_target = target_job_id
        if target_job_name is not None:
            proto_header.target_job_name = target_job_name

        header = proto_header.SerializeToString()

        body = message.SerializeToString()
        data = struct.pack("<2I", emsg | self._PROTO_MASK, len(header))
        data = data + header + body

        if LOG_SENSITIVE_DATA:
            logger.info("[Out] %s (%dB), params:\n", repr(emsg), len(data), repr(message))
        else:
            logger.info("[Out] %s (%dB)", repr(emsg), len(data))
        await self._socket.send(data)

    async def _process_packet(self, packet):
        package_size = len(packet)
        logger.debug("Processing packet of %d bytes", package_size)
        if package_size < 8:
            logger.warning("Package too small, ignoring...")
        raw_emsg = struct.unpack("<I", packet[:4])[0]
        emsg: int = raw_emsg & ~self._PROTO_MASK
        if raw_emsg & self._PROTO_MASK != 0:
            header_len = struct.unpack("<I", packet[4:8])[0]
            header = CMsgProtoBufHeader()
            header.ParseFromString(packet[8:8 + header_len])
            if header.client_sessionid != 0:
                if self._session_id is None:
                    logger.info("New session id: %d", header.client_sessionid)
                    self._session_id = header.client_sessionid
                if self._session_id != header.client_sessionid:
                    logger.warning('Received session_id %s while client one is %s', header.client_sessionId, self._session_id)
            await self._process_message(emsg, header, packet[8 + header_len:])
        else:
            logger.warning("Packet for %d -> EMsg.%s with extended header - ignoring", emsg, EMsg(emsg).name)

    async def _process_message(self, emsg: int, header, body):
        logger.info("[In] %d -> EMsg.%s", emsg, EMsg(emsg).name)
        if emsg == EMsg.Multi:
            await self._process_multi(body)
        elif emsg == EMsg.ClientLogOnResponse:
            await self._process_client_log_on_response(body)
        elif emsg == EMsg.ClientLoggedOff:
            await self._process_client_logged_off(body)
        elif emsg == EMsg.ClientFriendsList:
            await self._process_client_friend_list(body)
        elif emsg == EMsg.ClientPersonaState:
            await self._process_client_persona_state(body)
        elif emsg == EMsg.ClientLicenseList:
            await self._process_license_list(body)
        elif emsg == EMsg.ClientPICSProductInfoResponse:
            await self._process_product_info_response(body)
        elif emsg == EMsg.ClientAccountInfo:
            await self._process_account_info(body)
        elif emsg == EMsg.ClientPlayerNicknameList:
            await self._process_user_nicknames(body)
        elif emsg == EMsg.ServiceMethod:
            await self._process_service_method_response(header.target_job_name, header.jobid_target, header.eresult, body)
        elif emsg == EMsg.ServiceMethodResponse:
            await self._process_service_method_response(header.target_job_name, header.jobid_target, header.eresult, body)
        else:
            logger.warning("Ignored message %d", emsg)

    async def _process_multi(self, body):
        logger.debug("Processing message Multi")
        message = CMsgMulti()
        message.ParseFromString(body)
        if message.size_unzipped > 0:
            loop = asyncio.get_running_loop()
            data = await loop.run_in_executor(None, gzip.decompress, message.message_body)
        else:
            data = message.message_body

        data_size = len(data)
        offset = 0
        size_bytes = 4
        while offset + size_bytes <= data_size:
            size = struct.unpack("<I", data[offset:offset + size_bytes])[0]
            await self._process_packet(data[offset + size_bytes:offset + size_bytes + size])
            offset += size_bytes + size
        logger.debug("Finished processing message Multi")

    async def _process_account_info(self, body):
        logger.debug("Processing message ClientAccountInfo")
        #message = CMsgClientAccountInfo()
        #message.ParseFromString(body)
        logger.info("Client Account Info Message currently unused. It it redundant")

    async def _process_client_logged_off(self, body):
        logger.debug("Processing message ClientLoggedOff")
        message = CMsgClientLoggedOff()
        message.ParseFromString(body)
        result = message.eresult

        assert self._heartbeat_task is not None
        self._heartbeat_task.cancel()

        if self.log_off_handler is not None:
            await self.log_off_handler(result)

    async def _process_user_nicknames(self, body):
        logger.debug("Processing message ClientPlayerNicknameList")
        message = CMsgClientPlayerNicknameList()
        message.ParseFromString(body)
        nicknames = {}
        for player_nickname in message.nicknames:
            nicknames[str(player_nickname.steamid)] = player_nickname.nickname

        await self.user_nicknames_handler(nicknames)

    async def _process_client_friend_list(self, body):
        logger.debug("Processing message ClientFriendsList")
        if self.relationship_handler is None:
            return

        message = CMsgClientFriendsList()
        message.ParseFromString(body)
        friends = {}
        for relationship in message.friends:
            steam_id = relationship.ulfriendid
            details = SteamId.parse(steam_id)
            if details.type_ == EAccountType.Individual:
                friends[steam_id] = EFriendRelationship(relationship.efriendrelationship)

        await self.relationship_handler(message.bincremental, friends)

    async def _process_client_persona_state(self, body):
        logger.debug("Processing message ClientPersonaState")
        if self.user_info_handler is None:
            return

        message = CMsgClientPersonaState()
        message.ParseFromString(body)

        for user in message.friends:
            user_id = user.friendid
            if user_id == self.confirmed_steam_id and int(user.game_played_app_id) != 0:
                await self.get_apps_info([int(user.game_played_app_id)])
            user_info = ProtoUserInfo()
            if user.HasField("player_name"):
                user_info.name = user.player_name
            if user.HasField("avatar_hash"):
                user_info.avatar_hash = user.avatar_hash
            if user.HasField("persona_state"):
                user_info.state = EPersonaState(user.persona_state)
            if user.HasField("gameid"):
                user_info.game_id = user.gameid
                rich_presence: Dict[str, str] = {}
                for element in user.rich_presence:
                    if type(element.value) == bytes:
                        logger.warning(f"Unsupported presence type: {type(element.value)} {element.value}")
                        rich_presence = {}
                        break
                    rich_presence[element.key] = element.value
                    if element.key == 'status' and element.value:
                        if "#" in element.value:
                            await self.translations_handler(user.gameid)
                    if element.key == 'steam_display' and element.value:
                        if "#" in element.value:
                            await self.translations_handler(user.gameid)
                user_info.rich_presence = rich_presence
            if user.HasField("game_name"):
                user_info.game_name = user.game_name

            await self.user_info_handler(user_id, user_info)

    async def _process_license_list(self, body):
        logger.debug("Processing message ClientLicenseList")
        if self.license_import_handler is None:
            return
        if self.confirmed_steam_id is None:
            logger.warning("Ignoring license list received before Steam login completed")
            return

        message = CMsgClientLicenseList()
        message.ParseFromString(body)

        account_id = self.confirmed_steam_id - self._ACCOUNT_ID_MASK
        licenses_by_package: Dict[str, SteamLicense] = {}

        for license in message.licenses:
            # license.type 1024 = free games
            # license.flags 520 = unidentified trash entries (games which are not owned nor are free)
            if int(license.flags) == 520:
                continue

            if license.package_id == 0:
                # Packageid 0 contains trash entries for every user
                logger.debug("Skipping packageid 0 ")
                continue

            package_id = str(license.package_id)
            shared = int(license.owner_id) != int(account_id)
            existing = licenses_by_package.get(package_id)
            if existing is None or (existing.shared and not shared):
                licenses_by_package[package_id] = SteamLicense(
                    license=license,
                    shared=shared,
                )

        await self.license_import_handler(list(licenses_by_package.values()))

    async def _process_product_info_response(self, body):
        logger.debug("Processing message ClientPICSProductInfoResponse")
        message = CMsgClientPICSProductInfoResponse()
        message.ParseFromString(body)

        def parse_product_info(packages, apps):
            parsed_packages = []
            parsed_apps = []

            for info in packages:
                package_id = str(info.packageid)
                package_content = vdf.binary_loads(info.buffer[4:])
                package = package_content.get(package_id)
                if package is None:
                    parsed_packages.append((package_id, []))
                    continue

                app_ids = [
                    str(app)
                    for app in package.get('appids', {}).values()
                ]
                parsed_packages.append((package_id, app_ids))

            for info in apps:
                app_content = vdf.loads(info.buffer[:-1].decode('utf-8', 'replace'))
                appid = str(app_content['appinfo']['appid'])
                try:
                    type_ = app_content['appinfo']['common']['type'].lower()
                    title = app_content['appinfo']['common']['name']
                    parent = None
                    if type_ == 'dlc':
                        parent = (
                            app_content['appinfo'].get('extended', {}).get('dlcforappid')
                            or app_content['appinfo']['common'].get('parent')
                        )
                        logger.debug(f"Retrieved dlc {title} for {parent}")
                    if type_ == 'game':
                        logger.debug(f"Retrieved game {title}")
                    parsed_apps.append((appid, title, type_, parent))
                except KeyError:
                    logger.warning(f"Unrecognized app structure {app_content}")
                    parsed_apps.append((appid, 'unknown', 'unknown', None))

            return parsed_packages, parsed_apps

        loop = asyncio.get_running_loop()
        parsed_packages, parsed_apps = await loop.run_in_executor(
            None,
            parse_product_info,
            message.packages,
            message.apps,
        )

        apps_to_request = set()
        for package_id, app_ids in parsed_packages:
            for appid in app_ids:
                if self.app_info_handler(package_id=package_id, appid=appid):
                    apps_to_request.add(appid)
            self.package_info_handler(package_id)

        for appid, title, type_, parent in parsed_apps:
            self.app_info_handler(
                appid=appid,
                title=title,
                type=type_,
                parent=parent,
            )

        if apps_to_request:
            sorted_app_ids = sorted(apps_to_request, key=int)
            logger.debug("Apps to parse: %s", str(sorted_app_ids))
            await self.get_apps_info(sorted_app_ids)

    async def _process_rich_presence_translations(self, body):
        message = CCommunity_GetAppRichPresenceLocalization_Response()
        message.ParseFromString(body)

        # keeping info log for further rich presence improvements
        logger.info(f"Received information about rich presence translations for {message.appid}")
        await self.translations_handler(message.appid, message.token_lists)

    async def _process_user_achievements_response(self, target_job_id, body):
        game_id = self._job_context_map.pop(target_job_id, None)
        if game_id is None:
            logger.warning("Received user achievements for an unknown job")
            return

        message = CPlayer_GetUserAchievements_Response()
        message.ParseFromString(body)
        if self.user_achievements_handler is not None:
            result = self.user_achievements_handler(game_id, message)
            if asyncio.iscoroutine(result):
                await result
        self._complete_achievement_job(game_id, target_job_id)

    async def _process_game_achievements_response(self, target_job_id, body):
        game_id = self._job_context_map.pop(target_job_id, None)
        if game_id is None:
            logger.warning("Received achievement schema for an unknown job")
            return

        message = CPlayer_GetGameAchievements_Response()
        message.ParseFromString(body)
        if self.game_achievements_handler is not None:
            result = self.game_achievements_handler(game_id, message)
            if asyncio.iscoroutine(result):
                await result
        self._complete_achievement_job(game_id, target_job_id)

    def _complete_achievement_job(self, game_id: str, job_id: int):
        self._achievement_request_types.pop(job_id, None)
        pending_job_ids = self._achievement_job_ids.get(game_id)
        if pending_job_ids is None:
            return

        pending_job_ids.discard(job_id)
        if pending_job_ids:
            return

        self._achievement_job_ids.pop(game_id, None)
        self._achievement_attempts.pop(game_id, None)
        timeout_task = self._achievement_timeout_tasks.pop(game_id, None)
        if timeout_task is not None:
            timeout_task.cancel()

    async def _process_user_time_response(self, body):
        message = CPlayer_GetLastPlayedTimes_Response()
        message.ParseFromString(body)
        for game in message.games:
            logger.debug(f"Processing game times for game {game.appid}, playtime: {game.playtime_forever} last time played: {game.last_playtime}")
            await self.times_handler(game.appid, game.playtime_forever, game.last_playtime)
        await self.times_import_finished_handler(True)

    async def _process_collections_response(self, body):
        message = CCloudConfigStore_Download_Response()
        message.ParseFromString(body)

        for data in message.data:
            for entry in data.entries:
                if entry.is_deleted:
                    continue
                try:
                    loaded_val = json.loads(entry.value)
                    self.collections['collections'][loaded_val['name']] = loaded_val['added']
                except:
                    pass
        self.collections['event'].set()

    async def _process_service_method_response(self, target_job_name, target_job_id, eresult, body):
        target_job_name = self._achievement_request_types.get(target_job_id, target_job_name)
        logger.info("Processing message ServiceMethodResponse %s", target_job_name)
        if target_job_name in (GET_USER_ACHIEVEMENTS, GET_GAME_ACHIEVEMENTS) and eresult not in (EResult.OK, EResult.NoMatch):
            logger.warning("Steam achievement request for %s returned result %s; awaiting retry",
                           self._job_context_map.get(target_job_id), eresult)
            return
        if target_job_name == GET_APP_RICH_PRESENCE:
            await self._process_rich_presence_translations(body)
        elif target_job_name == GET_LAST_PLAYED_TIMES:
            await self._process_user_time_response(body)
        elif target_job_name == CLOUD_CONFIG_DOWNLOAD:
            await self._process_collections_response(body)
        elif target_job_name == GET_USER_ACHIEVEMENTS:
            await self._process_user_achievements_response(target_job_id, body)
        elif target_job_name == GET_GAME_ACHIEVEMENTS:
            await self._process_game_achievements_response(target_job_id, body)
        #elif target_job_name == REQUEST_FRIEND_PERSONA_STATES:
            #pass #no idea what to do here. for now, having it error will let me know when it's called so i can see wtf to do with it.
        elif target_job_name == GET_RSA_KEY:
            await self._process_rsa(eresult, body)
        elif target_job_name == LOGIN_CREDENTIALS:
            await self._process_login(eresult, body)
        elif target_job_name == UPDATE_TWO_FACTOR:
            await self._process_steamguard_update(eresult, body)
        elif target_job_name == CHECK_AUTHENTICATION_STATUS:
            await self._process_auth_poll_status(eresult, body)
        else:
            logger.warning("Unparsed message, no idea what it is. Tell me")
            logger.warning("job name: \"" + target_job_name + "\"")
