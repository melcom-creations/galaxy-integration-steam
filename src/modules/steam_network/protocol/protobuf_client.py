import asyncio
import gzip
import json
import logging
import socket as sock
import struct
import ipaddress
from collections import deque
from itertools import count
from typing import Awaitable, Callable, Deque, Dict, Optional, Any, List, NamedTuple, Iterator

import base64

import vdf

from websockets.asyncio.client import ClientConnection

from websockets.exceptions import ConnectionClosed

from .consts import EMsg, EResult, EAccountType, EFriendRelationship, EPersonaState
from .messages.steammessages_base_pb2 import (
    CMsgMulti,
    CMsgProtoBufHeader,
)
from .messages.steammessages_clientserver_login_pb2 import (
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
    CAuthentication_BeginAuthSessionViaQR_Request,
    CAuthentication_BeginAuthSessionViaQR_Response,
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
)
from .messages.steammessages_webui_friends_pb2 import (
    CCommunity_GetAppRichPresenceLocalization_Request,
    CCommunity_GetAppRichPresenceLocalization_Response,
)

from .steam_types import ProtoUserInfo
from ..appinfo import AppInfo, parse_app_info

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
LOG_SENSITIVE_DATA = False
MAX_INFLIGHT_JOBS = 8
ACHIEVEMENT_RESPONSE_TIMEOUT = 10 #times the number of the attempt. Steam usually answers in a quarter of a second
MAX_ACHIEVEMENT_ATTEMPTS = 3
ACHIEVEMENT_RETRY_DELAY = 2
PICS_APP_BATCH_SIZE = 1000
UNNAMED_APP = AppInfo('unknown', 'unknown', None) #internal apps that Steam describes without a name

GET_APP_RICH_PRESENCE = "Community.GetAppRichPresenceLocalization#1"
GET_LAST_PLAYED_TIMES = 'Player.ClientGetLastPlayedTimes#1'
CLOUD_CONFIG_DOWNLOAD = 'CloudConfigStore.Download#1'
REQUEST_FRIEND_PERSONA_STATES = "Chat.RequestFriendPersonaStates#1"
GET_RSA_KEY = "Authentication.GetPasswordRSAPublicKey#1"
LOGIN_QR = "Authentication.BeginAuthSessionViaQR#1"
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

    def __init__(self, set_socket : ClientConnection):
        self._socket :                      ClientConnection = set_socket
        #new auth flow
        self.rsa_handler:                   Optional[Callable[[EResult, int, int, int], Awaitable[None]]] = None
        self.login_handler:                 Optional[Callable[[EResult,CAuthentication_BeginAuthSessionViaCredentials_Response], Awaitable[None]]] = None
        self.qr_login_handler:              Optional[Callable[[EResult, CAuthentication_BeginAuthSessionViaQR_Response], Awaitable[None]]] = None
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
        self.app_info_handler:              Optional[Callable[[str, str, str, Optional[str]], None]] = None
        self.app_unavailable_handler:       Optional[Callable[[str], None]] = None
        self.package_info_handler:          Optional[Callable[[str, List[str]], List[str]]] = None #returns the apps whose info is needed
        self.package_unavailable_handler:   Optional[Callable[[str], None]] = None
        self.translations_handler:          Optional[Callable[[int, Any], Awaitable[None]]] = None
        self.game_achievements_handler:     Optional[Callable[[str, Any], Any]] = None
        self.user_achievements_handler:     Optional[Callable[[str, Any], Any]] = None
        self.confirmed_steam_id:            Optional[int] = None #this should only be set when the steam id is confirmed. this occurs when we actually complete the login. before then, it will cause errors.
        self.times_handler:                 Optional[Callable[[str, int, int], None]] = None
        self.times_import_finished_handler: Optional[Callable[[bool], None]] = None
        self.achievement_timeout_handler:   Optional[Callable[[str], Any]] = None
        self._session_id:                   Optional[int] = None
        self._job_id_iterator:              Iterator[int] = count(1) #this is actually clever. A lazy iterator that increments every time you call next.
        self._job_context_map:              Dict[int, str] = {}
        self._achievement_job_ids:          Dict[str, set] = {}
        self._achievement_request_types:    Dict[int, str] = {}
        self._achievement_attempts:         Dict[str, int] = {}
        self._achievement_timeout_tasks:    Dict[str, asyncio.Task] = {}
        self._jobs:                         Deque[Dict[str, Any]] = deque()
        self._jobs_changed = asyncio.Event()
        self._dispatch_task:                Optional[asyncio.Task] = None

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
            self._run_task, self._dispatch_task, self._heartbeat_task,
            *self._achievement_timeout_tasks.values(),
        ) if task is not None and task is not asyncio.current_task()]
        for task in self._closing_tasks:
            task.cancel()
        self._achievement_timeout_tasks.clear()
        self._achievement_job_ids.clear()
        self._achievement_request_types.clear()
        self._achievement_attempts.clear()
        self._job_context_map.clear()
        self._jobs.clear()
        self.collections['event'].set() #nothing more will arrive
        if send_log_off:
            logger.info("Sending log off message")
            try:
                await self._send(EMsg.ClientLogOff, CMsgClientLogOff())
            except Exception as e:
                logger.error(f"Unable to send logoff message {repr(e)}")

    async def wait_closed(self):
        if self._closing_tasks:
            await asyncio.gather(*self._closing_tasks, return_exceptions=True)
            self._closing_tasks.clear()

    def queue_job(self, job: Dict[str, Any], urgent: bool = False):
        """Queue a request. It is sent at once, or when an achievement slot frees up."""
        if self._closing:
            return
        if urgent:
            self._jobs.appendleft(job)
        else:
            self._jobs.append(job)
        self._jobs_changed.set()

    def requested_achievements(self) -> set:
        """Games whose achievements are queued, on their way, or about to be retried."""
        queued = {job['game_id'] for job in self._jobs if job['job_name'] == "import_game_stats"}
        return queued.union(self._achievement_attempts)

    async def run(self):
        if self._closing:
            return
        if self._run_task is not None:
            raise RuntimeError("Steam protocol receive loop is already running")
        self._run_task = asyncio.current_task()
        self._dispatch_task = asyncio.create_task(self._dispatch_loop())
        try:
            while not self._closing:
                await self._process_packet(await self._socket.recv())
        except asyncio.CancelledError:
            if not self._closing:
                raise
        finally:
            self._dispatch_task.cancel()
            self._run_task = None

    async def _dispatch_loop(self):
        # Separate from the receive loop, so requests never wait for unrelated packets.
        while True:
            await self._jobs_changed.wait()
            self._jobs_changed.clear()
            await self._dispatch_queued_jobs()

    async def _dispatch_queued_jobs(self):
        if self.confirmed_steam_id is None:
            return #the login wakes us up again
        while self._jobs and not self._closing:
            job = self._jobs[0]
            if job['job_name'] == "import_game_stats" and len(self._achievement_job_ids) >= MAX_INFLIGHT_JOBS:
                return
            self._jobs.popleft()
            try:
                if job['job_name'] == "import_game_stats":
                    await self._import_game_stats(job['game_id'], job.get('request_types'), job.get('attempt', 1))
                elif job['job_name'] == "import_collections":
                    message = CCloudConfigStore_Download_Request()
                    message.versions.add().enamespace = 1
                    await self._send(EMsg.ServiceMethodCallFromClient, message, next(self._job_id_iterator),
                                     target_job_name=CLOUD_CONFIG_DOWNLOAD)
                elif job['job_name'] == "import_game_times":
                    logger.info("Importing game times")
                    message = CPlayer_GetLastPlayedTimes_Request()
                    message.min_last_played = 0
                    await self._send(EMsg.ServiceMethodCallFromClient, message, next(self._job_id_iterator),
                                     target_job_name=GET_LAST_PLAYED_TIMES)
                else:
                    logger.warning(f'Unknown job {job}')
            except ConnectionClosed:
                #the receive loop reports this too. The job stays queued, so its game is known to be pending
                self._jobs.appendleft(job)
                return
            except Exception:
                logger.exception("Cannot send %s", job['job_name'])
                if job['job_name'] == "import_game_stats":
                    self.achievement_timeout_handler(job['game_id'])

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

    async def log_on_qr(self, os_value: int):
        """Ask for a QR code that signs this device in once the user scans and approves it in the Steam app."""
        friendly_name: str = sock.gethostname() + " (GOG Galaxy)"

        message = CAuthentication_BeginAuthSessionViaQR_Request()
        message.website_id = "Client"
        message.device_friendly_name = friendly_name
        message.platform_type = EAuthTokenPlatformType.k_EAuthTokenPlatformType_SteamClient
        message.device_details.device_friendly_name = friendly_name
        message.device_details.os_type = os_value if os_value >= 0 else 0
        message.device_details.platform_type = EAuthTokenPlatformType.k_EAuthTokenPlatformType_SteamClient

        await self._send_service_method_with_name(message, LOGIN_QR)

    async def update_steamguard_data(self, client_id: int, steam_id:int, code:str, code_type:EAuthSessionGuardType):
        message = CAuthentication_UpdateAuthSessionWithSteamGuardCode_Request()

        message.client_id = client_id
        message.steamid= steam_id
        message.code = code
        message.code_type = code_type

        await self._send_service_method_with_name(message, UPDATE_TWO_FACTOR)

    async def poll_auth_status(self, client_id:int, request_id:bytes):
        message = CAuthentication_PollAuthSessionStatus_Request()
        message.client_id = client_id
        message.request_id = request_id

        await self._send_service_method_with_name(message, CHECK_AUTHENTICATION_STATUS)

    #old auth flow. Still necessary for remaining logged in and confirming after doing the new auth flow.
    async def send_log_on_token_message(self, account_name: str, steam_id:int, access_token: str, cell_id: int, machine_id: bytes, os_value: int):
        
        try:
            private_ip = int(ipaddress.IPv4Address(self._socket.local_address[0]))
        except ValueError:
            private_ip = 0 #connected through IPv6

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
        message.obfuscated_private_ip.v4 = private_ip ^ self._IP_OBFUSCATION_MASK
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
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
            self._heartbeat_task = asyncio.create_task(self._heartbeat(interval))
            self._jobs_changed.set()
        else:
            logger.info("Failed to log on, result: %d", result)
            logger.info(f"Extended info : {message.eresult_extended}")

        if self.log_on_token_handler is not None:
            account_id = message.client_supplied_steamid - self._ACCOUNT_ID_MASK if message.client_supplied_steamid else None
            await self.log_on_token_handler(result, message.client_supplied_steamid, account_id)
        else:
            logger.warning("NO LOGIN TOKEN HANDLER SET!")

    #retrieve info

    async def _import_game_stats(self, game_id, request_types=None, attempt=1):
        game_id = str(game_id)
        if request_types is None:
            request_types = (GET_USER_ACHIEVEMENTS, GET_GAME_ACHIEVEMENTS)
        logger.debug("Importing achievements for %s (attempt %d/%d)", game_id, attempt, MAX_ACHIEVEMENT_ATTEMPTS)

        requests = {}
        for request_type in request_types:
            if request_type == GET_USER_ACHIEVEMENTS:
                request = CPlayer_GetUserAchievements_Request()
                request.steamid = self.confirmed_steam_id
            else:
                request = CPlayer_GetGameAchievements_Request()
                request.language = "english"
            request.appid = int(game_id)
            requests[next(self._job_id_iterator)] = (request_type, request)

        #register everything before sending, because a response can arrive while the next request goes out
        self._achievement_attempts[game_id] = attempt
        self._achievement_job_ids[game_id] = set(requests)
        for job_id, (request_type, _) in requests.items():
            self._job_context_map[job_id] = game_id
            self._achievement_request_types[job_id] = request_type
        self._achievement_timeout_tasks[game_id] = asyncio.create_task(self._expire_achievement_request(game_id))

        for job_id, (request_type, request) in requests.items():
            await self._send(EMsg.ServiceMethodCallFromClient, request, job_id, None, request_type)

    async def _expire_achievement_request(self, game_id: str):
        try:
            timeout = ACHIEVEMENT_RESPONSE_TIMEOUT * self._achievement_attempts[game_id]
            await asyncio.sleep(timeout)
            pending_job_ids = self._achievement_job_ids.pop(game_id, set())
            request_types = sorted({self._achievement_request_types.pop(job_id)
                                    for job_id in pending_job_ids})
            for job_id in pending_job_ids:
                self._job_context_map.pop(job_id, None)
            if not pending_job_ids:
                return
            self._jobs_changed.set() #a slot is free
            attempt = self._achievement_attempts[game_id]
            if attempt < MAX_ACHIEVEMENT_ATTEMPTS:
                delay = ACHIEVEMENT_RETRY_DELAY * (2 ** (attempt - 1))
                logger.warning(
                    "Achievement responses timed out for %s after %ds (%d response(s) missing); "
                    "retrying attempt %d/%d after %ds",
                    game_id, timeout, len(pending_job_ids),
                    attempt + 1, MAX_ACHIEVEMENT_ATTEMPTS, delay,
                )
                # Keep completed halves and retry missing responses through the bounded queue.
                await asyncio.sleep(delay)
                if not self._closing:
                    self.queue_job({
                        "job_name": "import_game_stats", "game_id": game_id,
                        "request_types": request_types, "attempt": attempt + 1,
                    })
                return
            self._achievement_attempts.pop(game_id, None)
            logger.warning(
                "Achievement responses timed out for %s after %ds (%d response(s) missing); "
                "all %d attempts exhausted",
                game_id, timeout, len(pending_job_ids), MAX_ACHIEVEMENT_ATTEMPTS,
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
        logger.debug(f"Sending call for rich presence localization with {appid}, {language}")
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
            logger.info("[Out] %s (%dB), params: %r", repr(emsg), len(data), message)
        else:
            logger.debug("[Out] %s (%dB)", repr(emsg), len(data))
        await self._socket.send(data)

    async def _process_packet(self, packet):
        package_size = len(packet)
        logger.debug("Processing packet of %d bytes", package_size)
        if package_size < 8:
            logger.warning("Package too small, ignoring...")
            return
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
                    logger.warning('Received session_id %s while client one is %s', header.client_sessionid, self._session_id)
            await self._process_message(emsg, header, packet[8 + header_len:])
        else:
            logger.debug("Packet for %d with extended header - ignoring", emsg)

    async def _process_message(self, emsg: int, header, body):
        logger.debug("[In] %d", emsg)
        if emsg == EMsg.Multi:
            await self._process_multi(body)
        elif emsg == EMsg.ClientLogOnResponse:
            await self._process_client_log_on_response(body)
        elif emsg == EMsg.ClientLoggedOff:
            message = CMsgClientLoggedOff()
            message.ParseFromString(body)
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
            if self.log_off_handler is not None:
                await self.log_off_handler(message.eresult)
        elif emsg == EMsg.ClientFriendsList:
            await self._process_client_friend_list(body)
        elif emsg == EMsg.ClientPersonaState:
            await self._process_client_persona_state(body)
        elif emsg == EMsg.ClientLicenseList:
            await self._process_license_list(body)
        elif emsg == EMsg.ClientPICSProductInfoResponse:
            await self._process_product_info_response(body)
        elif emsg == EMsg.ClientPlayerNicknameList:
            message = CMsgClientPlayerNicknameList()
            message.ParseFromString(body)
            await self.user_nicknames_handler({str(friend.steamid): friend.nickname for friend in message.nicknames})
        elif emsg == EMsg.ServiceMethod:
            await self._process_service_method_response(header.target_job_name, header.jobid_target, header.eresult, body)
        elif emsg == EMsg.ServiceMethodResponse:
            await self._process_service_method_response(header.target_job_name, header.jobid_target, header.eresult, body)
        else:
            logger.debug("Ignored message %d", emsg)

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

    async def _process_client_friend_list(self, body):
        logger.debug("Processing message ClientFriendsList")
        if self.relationship_handler is None:
            return

        message = CMsgClientFriendsList()
        message.ParseFromString(body)
        friends = {}
        for relationship in message.friends:
            steam_id = relationship.ulfriendid
            if (steam_id >> 52) & 0xF == EAccountType.Individual: #bits 52 to 55 hold the type of account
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
                        logger.warning("Unsupported presence type: %s", type(element.value))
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
        expired_packages = []

        for license in message.licenses:
            # license.type 1024 = free games
            # license.flags 520 = expired (8) and region restriction expired (512): neither owned nor free
            if int(license.flags) == 520:
                expired_packages.append(license.package_id)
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

        if expired_packages:
            logger.info("Skipped %d expired license(s), packages: %s", len(expired_packages), expired_packages)
        await self.license_import_handler(list(licenses_by_package.values()))

    async def _process_product_info_response(self, body):
        logger.debug("Processing message ClientPICSProductInfoResponse")
        message = CMsgClientPICSProductInfoResponse()
        message.ParseFromString(body)

        parsed_packages, parsed_apps = await asyncio.get_running_loop().run_in_executor(
            None, self._parse_product_info, message.packages, message.apps,
        )

        apps_to_request = set()
        for package_id, app_ids in parsed_packages:
            if app_ids is None:
                self.package_unavailable_handler(package_id)
            else:
                apps_to_request.update(self.package_info_handler(package_id, app_ids))

        for appid, info in parsed_apps:
            if info is None:
                self.app_unavailable_handler(appid)
            else:
                self.app_info_handler(appid, info.title, info.type, info.parent)

        #Steam lists what it won't describe. Without this the import would wait for these forever
        if message.unknown_packageids or message.unknown_appids:
            logger.info("Steam has no details of %d package(s) and %d app(s)",
                        len(message.unknown_packageids), len(message.unknown_appids))
        for package_id in message.unknown_packageids:
            self.package_unavailable_handler(str(package_id))
        for appid in message.unknown_appids:
            self.app_unavailable_handler(str(appid))

        if apps_to_request:
            sorted_app_ids = sorted(apps_to_request, key=int)
            for offset in range(0, len(sorted_app_ids), PICS_APP_BATCH_SIZE):
                await self.get_apps_info(sorted_app_ids[offset:offset + PICS_APP_BATCH_SIZE])

    @staticmethod
    def _parse_product_info(packages, apps):
        """Runs in a worker thread. One unreadable item must not cost the others, so it becomes None."""
        parsed_packages = []
        for info in packages:
            package_id = str(info.packageid)
            app_ids = None
            try:
                package = vdf.binary_loads(info.buffer[4:]).get(package_id)
                if package is not None:
                    app_ids = [str(app) for app in package.get('appids', {}).values()]
            except Exception:
                logger.exception("Cannot read package %s", package_id)
            parsed_packages.append((package_id, app_ids))

        parsed_apps = []
        for info in apps:
            appid = str(info.appid)
            app_info = None
            try:
                app_info = parse_app_info(info.buffer[:-1].decode('utf-8', 'replace')) or UNNAMED_APP
            except Exception:
                logger.exception("Cannot read app %s", appid)
            parsed_apps.append((appid, app_info))

        return parsed_packages, parsed_apps

    async def _process_service_method_response(self, target_job_name, target_job_id, eresult, body):
        target_job_name = self._achievement_request_types.get(target_job_id, target_job_name)
        logger.debug("Processing message ServiceMethodResponse %s", target_job_name)
        if target_job_name in (GET_USER_ACHIEVEMENTS, GET_GAME_ACHIEVEMENTS) and eresult not in (EResult.OK, EResult.NoMatch):
            logger.warning("Steam achievement request for %s returned result %s; awaiting retry",
                           self._job_context_map.get(target_job_id), eresult)
            return
        if target_job_name == GET_APP_RICH_PRESENCE:
            message = CCommunity_GetAppRichPresenceLocalization_Response()
            message.ParseFromString(body)
            await self.translations_handler(message.appid, message.token_lists)
        elif target_job_name == GET_LAST_PLAYED_TIMES:
            message = CPlayer_GetLastPlayedTimes_Response()
            message.ParseFromString(body)
            for game in message.games:
                self.times_handler(str(game.appid), game.playtime_forever, game.last_playtime)
            self.times_import_finished_handler(True)
        elif target_job_name == CLOUD_CONFIG_DOWNLOAD:
            message = CCloudConfigStore_Download_Response()
            message.ParseFromString(body)
            for entry in (entry for data in message.data for entry in data.entries if not entry.is_deleted):
                try:
                    collection = json.loads(entry.value)
                    self.collections['collections'][collection['name']] = collection['added']
                except (ValueError, KeyError, TypeError):
                    pass #not a collection
            self.collections['event'].set()
        elif target_job_name in (GET_USER_ACHIEVEMENTS, GET_GAME_ACHIEVEMENTS):
            game_id = self._job_context_map.pop(target_job_id, None)
            if game_id is None:
                logger.warning("Received achievements for an unknown job")
                return
            if target_job_name == GET_USER_ACHIEVEMENTS:
                message, handler = CPlayer_GetUserAchievements_Response(), self.user_achievements_handler
            else:
                message, handler = CPlayer_GetGameAchievements_Response(), self.game_achievements_handler
            message.ParseFromString(body)
            handler(game_id, message)

            self._achievement_request_types.pop(target_job_id, None)
            pending_job_ids = self._achievement_job_ids.get(game_id)
            if pending_job_ids is None:
                return
            pending_job_ids.discard(target_job_id)
            if not pending_job_ids:
                del self._achievement_job_ids[game_id]
                self._achievement_attempts.pop(game_id, None)
                self._jobs_changed.set() #a slot is free
                timeout_task = self._achievement_timeout_tasks.pop(game_id, None)
                if timeout_task is not None:
                    timeout_task.cancel()
        #elif target_job_name == REQUEST_FRIEND_PERSONA_STATES:
            #pass #no idea what to do here. for now, having it error will let me know when it's called so i can see wtf to do with it.
        elif target_job_name == GET_RSA_KEY:
            message = CAuthentication_GetPasswordRSAPublicKey_Response()
            message.ParseFromString(body)
            await self.rsa_handler(eresult, int(message.publickey_mod, 16), int(message.publickey_exp, 16), message.timestamp)
        elif target_job_name == LOGIN_CREDENTIALS:
            message = CAuthentication_BeginAuthSessionViaCredentials_Response()
            message.ParseFromString(body)
            await self.login_handler(eresult, message)
        elif target_job_name == LOGIN_QR:
            message = CAuthentication_BeginAuthSessionViaQR_Response()
            message.ParseFromString(body)
            await self.qr_login_handler(eresult, message)
        elif target_job_name == UPDATE_TWO_FACTOR:
            message = CAuthentication_UpdateAuthSessionWithSteamGuardCode_Response()
            message.ParseFromString(body)
            await self.two_factor_update_handler(eresult, message.agreement_session_url)
        elif target_job_name == CHECK_AUTHENTICATION_STATUS:
            message = CAuthentication_PollAuthSessionStatus_Response()
            message.ParseFromString(body)
            await self.poll_status_handler(eresult, message)
        else:
            logger.debug("Ignored service message %s", target_job_name)
