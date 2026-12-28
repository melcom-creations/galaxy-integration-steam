import asyncio
import base64
import json
import logging
import random
import ssl
from dataclasses import dataclass
from itertools import count
from typing import Callable, Optional, Any, Dict

import websockets.exceptions
from websockets.asyncio.client import ClientConnection, connect
from galaxy.api.errors import BackendNotAvailable, BackendTimeout, BackendError, InvalidCredentials, NetworkError, AccessDenied, AuthenticationRequired, UnknownBackendResponse

from galaxy.api.jsonrpc import ApplicationError

from .authentication_cache import AuthenticationCache

from .websocket_list import WebSocketList
from .friends_cache import FriendsCache
from .games_cache import GamesCache
from .local_machine_cache import LocalMachineCache
from .protocol_client import ProtocolClient
from .stats_cache import StatsCache, PlayState
from .times_cache import TimesCache
from .user_info_cache import UserInfoCache

from .enums import AuthCall, TwoFactorMethod, UserActionRequired, to_helpful_string, to_UserAction

from .steam_auth_polling_data import SteamPollingData

from traceback import format_exc

logger = logging.getLogger(__name__)
# do not log low level events from websockets
logging.getLogger("websockets").setLevel(logging.WARNING)


RECONNECT_INTERVAL_SECONDS = 20
MAX_RECONNECT_INTERVAL_SECONDS = 300
CONNECT_TIMEOUT_SECONDS = 5
STABLE_CONNECTION_SECONDS = 30
MAX_INCOMING_MESSAGE_SIZE = 2**24
BLACKLISTED_CM_EXPIRATION_SEC = 300


@dataclass
class QrLogin:
    client_id: int
    request_id: bytes
    challenge_url: str
    interval: float
    scanned: bool = False


class WebSocketClient:
    def __init__(
        self,
        websocket_list: WebSocketList,
        ssl_context: ssl.SSLContext,
        friends_cache: FriendsCache,
        games_cache: GamesCache,
        translations_cache: Dict[int, Optional[Any]],
        stats_cache: StatsCache,
        times_cache: TimesCache,
        authentication_cache: AuthenticationCache,
        user_info_cache: UserInfoCache,
        local_machine_cache: LocalMachineCache,
        auth_lost_callback: Callable[[], None] = lambda: None,
        connection_lost_callback: Callable[[bool], None] = lambda steady: None,
        connection_restored_callback: Callable[[], None] = lambda: None,
    ):
        self._ssl_context : ssl.SSLContext = ssl_context
        self._websocket: Optional[ClientConnection] = None
        self._protocol_client: Optional[ProtocolClient] = None
        self._websocket_list : WebSocketList = websocket_list

        self._friends_cache : FriendsCache = friends_cache
        self._games_cache : GamesCache = games_cache
        self._translations_cache: Dict[int, Optional[Any]] = translations_cache
        self._stats_cache :StatsCache = stats_cache
        self._authentication_cache : AuthenticationCache = authentication_cache
        self._user_info_cache : UserInfoCache = user_info_cache
        self._local_machine_cache : LocalMachineCache = local_machine_cache
        self._times_cache : TimesCache = times_cache

        self._auth_lost_callback = auth_lost_callback
        self._connection_lost_callback = connection_lost_callback #gets whether the waits between attempts stay the same
        self._connection_restored_callback = connection_restored_callback
        self._auth_requests : asyncio.Queue = asyncio.Queue()
        self._auth_results : asyncio.Queue = asyncio.Queue()
        self._auth_request_ids = count(1)
        self._unanswered_auth_request : Optional[Dict[str, Any]] = None
        self._connected_at : Optional[float] = None #None while there is no connection
        self._logged_in = False #whether to log in again by ourselves after a reconnection
        self._failed_connections = 0
        self.used_server_cell_id: int = 0
        self._current_ws_address: Optional[str] = None

        self._steam_polling_data : Optional[SteamPollingData] = None
        self.qr_login : Optional[QrLogin] = None

    async def request_auth(self, mode: str, timeout: float, **params) -> UserActionRequired:
        """Run one step of the login and return what has to happen next."""
        request_id = next(self._auth_request_ids)
        await self._auth_requests.put({'id': request_id, 'mode': mode, **params})
        async with asyncio.timeout(timeout):
            while True:
                result_id, result = await self._auth_results.get()
                if result_id != request_id:
                    continue #answers an earlier step that was given up on
                if isinstance(result, Exception):
                    raise result
                return result

    def _answer_auth_request(self, result):
        if self._unanswered_auth_request is not None:
            self._auth_results.put_nowait((self._unanswered_auth_request['id'], result))
            self._unanswered_auth_request = None

    async def run(self):
        #this loop lets us recover from certain errors by restarting the tasks that handle logging in and receiving information from Steam.
        #we expect it to run once, close down normally, then break the while loop. But when we hit an error we can recover from, we need to start over. 
        while True:
            offline = False
            try:
                await self._ensure_connected()

                protocol_client = self._require_protocol_client()
                run_task = asyncio.create_task(protocol_client.run())
                auth_lost = asyncio.get_running_loop().create_future()
                auth_task = asyncio.create_task(self._all_auth_calls(auth_lost))
                try:
                    done, _ = await asyncio.wait({run_task, auth_task}, return_when=asyncio.FIRST_COMPLETED)
                    if auth_task in done:
                        await auth_task

                    done, _ = await asyncio.wait({run_task, auth_lost}, return_when=asyncio.FIRST_COMPLETED)
                    if auth_lost in done:
                        try:
                            await auth_lost
                        except (InvalidCredentials, AccessDenied) as e:
                            logger.warning(f"Auth lost by a reason: {repr(e)}")
                            await self._close_socket()
                            await self._close_protocol_client()
                            self._report_auth_lost()
                            break

                    assert run_task in done
                    await run_task
                    break
                finally:
                    # Own all session tasks, including authentication that may
                    # still be pending when the protocol finishes or is canceled.
                    for task in (run_task, auth_task, auth_lost):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(run_task, auth_task, auth_lost, return_exceptions=True)
            except asyncio.CancelledError as e:
                logger.warning(f"Websocket task cancelled {repr(e)}")
                raise
            except websockets.exceptions.ConnectionClosedOK as e:
                logger.debug(format_exc())
                logger.debug("Expected WebSocket disconnection")
            except websockets.exceptions.ConnectionClosedError as error:
                logger.warning("WebSocket disconnected (%s), reconnecting...", error)
            except websockets.exceptions.InvalidState as error:
                logger.warning(f"WebSocket is trying to connect... {repr(error)}")
            except (BackendNotAvailable, BackendTimeout, BackendError) as error:
                logger.warning(f"{repr(error)}. Trying with different CM...")
                #Steam also drops every connection that isn't logged in after a minute. The server is fine then.
                if self._current_ws_address is not None and not self._was_connection_stable():
                    self._websocket_list.add_server_to_ignored(self._current_ws_address, timeout_sec=BLACKLISTED_CM_EXPIRATION_SEC)
            except NetworkError as error:
                logger.error(
                    "Failed to establish authenticated WebSocket connection: %r", error
                )
                #The computer is probably offline. Trying costs nothing then, so keep the wait short to be back soon.
                self._failed_connections = 1
                offline = True
            #lost authorization mid-run. We need to propegate this error to gog so it knows to notify the user and get them to log back in.
            except AuthenticationRequired:
                logger.error("Authentication lost mid use. resetting the run and auth tasks so they are ready for the user to log in again.")
                #all calls from the gog client check the user info cache before running. by clearing it here, these calls will realize 
                #we are not authenticated. They will throw an error, which gog will handle by notifying the user authentication was lost.
                self._user_info_cache.Clear()
                self._answer_auth_request(AuthenticationRequired())
                await self._close_socket()
                await self._close_protocol_client()
                self._report_auth_lost()
                break
            except Exception as e:
                if not (self._logged_in and isinstance(e, ApplicationError)):
                    logger.error(f"Failed to establish authenticated WebSocket connection {repr(e)}")
                    logger.error(format_exc())
                    self._answer_auth_request(e)
                    raise
                #the session was fine before, so this is something temporary such as a rate limit
                logger.warning("Steam refused to restore the session: %r", e)

            await self._close_socket()
            await self._close_protocol_client()

            #A single drop reconnects at once. Repeated failures wait longer each time, so that an outage isn't hammered.
            if self._was_connection_stable():
                self._failed_connections = 0 #Steam also drops idle connections, for example while the user is typing a password
            #Forget the ended connection. Otherwise its long life would excuse every failure that follows.
            self._connected_at = None
            self._current_ws_address = None
            if self._failed_connections:
                delay = min(RECONNECT_INTERVAL_SECONDS * 2 ** (self._failed_connections - 1), MAX_RECONNECT_INTERVAL_SECONDS)
                delay *= random.uniform(0.8, 1.2)
                logger.info("Reconnecting in %d seconds", delay)
                self._connection_lost_callback(offline)
                await asyncio.sleep(delay)
            self._failed_connections += 1

    def _was_connection_stable(self) -> bool:
        return self._connected_at is not None and asyncio.get_running_loop().time() - self._connected_at > STABLE_CONNECTION_SECONDS

    def _report_auth_lost(self):
        self._logged_in = False
        self._stats_cache.fail(self._stats_cache.pending_game_ids)
        self._times_cache.abort_game_times_import()
        self._auth_lost_callback()

    async def _close_socket(self):
        if self._websocket is not None:
            logger.info("Closing websocket")
            await self._websocket.close()
            await self._websocket.wait_closed()
            self._websocket = None

    async def _close_protocol_client(self):
        is_socket_connected = True if self._websocket else False
        if self._protocol_client is not None:
            logger.info("Closing protocol client")
            await self._protocol_client.close(send_log_off=is_socket_connected)
            await self._protocol_client.wait_closed()
            self._protocol_client = None

    async def close(self):
        is_socket_connected = True if self._websocket else False
        if self._protocol_client is not None:
            await self._protocol_client.close(send_log_off=is_socket_connected)
        if self._websocket is not None:
            await self._websocket.close()

    async def disconnect(self):
        """Drop the current session, so that run() can start a new one."""
        await self._close_socket()
        await self._close_protocol_client()
        self._logged_in = False
        self._unanswered_auth_request = None
        while not self._auth_requests.empty():
            self._auth_requests.get_nowait()
        self._failed_connections = 0

    async def wait_closed(self):
        if self._protocol_client is not None:
            await self._protocol_client.wait_closed()
        if self._websocket is not None:
            await self._websocket.wait_closed()

    def _require_protocol_client(self) -> ProtocolClient:
        if self._protocol_client is None:
            raise BackendNotAvailable("Steam protocol client is not connected")
        return self._protocol_client

    async def get_friends(self):
        await self._friends_cache.wait_ready()
        return [str(user_id) for user_id in self._friends_cache.get_keys()]

    async def get_friends_nicknames(self):
        await self._friends_cache.wait_nicknames_ready()
        return self._friends_cache.get_nicknames()

    async def get_friends_info(self, users):
        await self._friends_cache.wait_ready()
        result = {}
        for user_id in users:
            int_user_id = int(user_id)
            user_info = self._friends_cache.get(int_user_id)
            if user_info is not None:
                result[user_id] = user_info
        return result

    async def refresh_game_stats(self, games: Dict[str, PlayState]):
        """Request achievements, most recently played games first."""
        pending = set(self._stats_cache.pending_game_ids)
        new_games = sorted(games.keys() - pending, key=lambda game_id: games[game_id][0] or 0, reverse=True)
        self._stats_cache.start_import({game_id: games[game_id] for game_id in new_games})
        logger.info("Requesting achievements of %d game(s)", len(new_games))
        if self._protocol_client is not None: #otherwise they are requested after reconnecting
            await self._protocol_client.import_game_stats(new_games)

    async def refresh_game_times(self):
        self._times_cache.start_game_times_import()
        if self._protocol_client is not None:
            await self._protocol_client.import_game_times()

    async def retrieve_collections(self):
        return await self._require_protocol_client().retrieve_collections()


    async def _ensure_connected(self):
        if self._protocol_client is not None:
            return # already connected

        while True:
            async for ws_address in self._websocket_list.get(self.used_server_cell_id):
                self._current_ws_address = ws_address
                try:
                    self._websocket = await connect(
                        ws_address,
                        ssl=self._ssl_context if ws_address.startswith("wss:") else None,
                        max_size=MAX_INCOMING_MESSAGE_SIZE,
                        open_timeout=CONNECT_TIMEOUT_SECONDS,
                        proxy=None,
                    )
                    self._protocol_client = ProtocolClient(self._websocket, self._friends_cache, self._games_cache, self._translations_cache, self._stats_cache, self._times_cache, self._authentication_cache, self._user_info_cache, self._local_machine_cache, self.used_server_cell_id)
                    logger.info(f'Connected to Steam on CM {ws_address} on cell_id {self.used_server_cell_id}. Sending Hello')
                    await self._require_protocol_client().finish_handshake()
                    self._connected_at = asyncio.get_running_loop().time()
                    if not self._logged_in: #otherwise the session has to be restored first
                        self._connection_restored_callback()
                    return
                except (TimeoutError, OSError, websockets.exceptions.InvalidURI, websockets.exceptions.InvalidHandshake):
                    self._websocket_list.add_server_to_ignored(ws_address, timeout_sec=BLACKLISTED_CM_EXPIRATION_SEC)
                    continue

            logger.error(
                "Failed to connect to any server, reconnecting in %d seconds...",
                RECONNECT_INTERVAL_SECONDS
            )
            self._connection_lost_callback(True)
            await asyncio.sleep(RECONNECT_INTERVAL_SECONDS)

    async def _all_auth_calls(self, auth_lost_future):
        async def auth_lost_handler(error):
            logger.warning("WebSocket client authentication lost")
            if not auth_lost_future.done():
                auth_lost_future.set_exception(error)

        if self._logged_in and self._user_info_cache.is_initialized():
            await self._resume_session(auth_lost_handler)
            return

        ret_code : Optional[UserActionRequired] = None
        while ret_code != UserActionRequired.NoActionRequired:
            #a request that was cut off by a lost connection is repeated on the new one, unless a newer one replaced it
            if self._unanswered_auth_request is None or not self._auth_requests.empty():
                self._unanswered_auth_request = await self._auth_requests.get()
            while not self._auth_requests.empty(): #nobody waits for the older ones anymore
                self._unanswered_auth_request = self._auth_requests.get_nowait()
            response : Dict[str,Any] = self._unanswered_auth_request
            log_level = logging.DEBUG if response['mode'] == AuthCall.QR_POLL else logging.INFO #repeats every few seconds
            logger.log(log_level, "Handling login step %s", response['mode'])

            #auth flow changes (version 1.0.4+): Now, instead of just using the client login call, we need to do a few more steps. 
            #Each of these steps is represented by an AuthCall enum value, and the backend sends us this value along with what they want us to do.

            mode = response.get('mode', AuthCall.RSA_AND_LOGIN)
            if (mode == AuthCall.RSA_AND_LOGIN):
                ret_code = UserActionRequired.InvalidAuthData

                username_value = response.get('username')
                password_value = response.get('password')
                username = username_value if isinstance(username_value, str) else None
                password = password_value if isinstance(password_value, str) else None

                if (username is not None and username and password is not None and password):
                    logger.info("Retrieving a uniquely generated RSA public key from steam")
                    protocol_client = self._require_protocol_client()
                    (successful, key) = await protocol_client.get_rsa_public_key(username, auth_lost_handler)
                    if successful and key is not None:
                        enciphered = key.encrypt(password.encode('utf-8',errors="ignore"))
                        logger.info(f'Authenticating with user credentials')
                        self._steam_polling_data = await protocol_client.authenticate_password(username, enciphered, key.timestamp, auth_lost_handler)
                        if (self._steam_polling_data is not None and self._steam_polling_data.has_valid_confirmation_method()):
                            
                            self._user_info_cache.account_username = username
                            self._authentication_cache.update_authentication_cache(self._steam_polling_data.allowed_confirmations)

                            method, _ = self._authentication_cache.two_factor_allowed_methods[0]
                            ret_code = to_UserAction(method)

                        if (ret_code != UserActionRequired.InvalidAuthData):
                            logger.info("GOT THE LOGIN DONE! ON TO 2FA")
                        else:
                            logger.info("LOGIN FAILED :( But hey, at least you're here!")

            elif (mode == AuthCall.UPDATE_TWO_FACTOR):
                code = response.get('two-factor-code')
                method = response.get('two-factor-method')
                if (self._steam_polling_data is None or not self._steam_polling_data.has_valid_confirmation_method()
                        or not isinstance(code, str) or not isinstance(method, TwoFactorMethod)):
                    ret_code = UserActionRequired.InvalidAuthData
                else:
                    logger.info(f'Updating two-factor with provided ' + to_helpful_string(method))
                    ret_code = await self._require_protocol_client().update_two_factor(
                        self._steam_polling_data.client_id, self._steam_polling_data.steam_id,
                        code, method, auth_lost_handler
                    )
            elif (mode == AuthCall.POLL_TWO_FACTOR):
                is_confirm = bool(response.get('is-confirm', False))
                logger.info("Polling to see if the user has completed any steam-guard related stuff")
                if self._steam_polling_data is None:
                    ret_code = UserActionRequired.InvalidAuthData
                else:
                    (ret_code, new_client_id) = await self._require_protocol_client().check_auth_status(
                        self._steam_polling_data.client_id, self._steam_polling_data.request_id,
                        is_confirm, auth_lost_handler
                    )
                    if new_client_id is not None:
                        self._steam_polling_data.client_id = new_client_id
            elif (mode == AuthCall.QR_BEGIN):
                message = await self._require_protocol_client().begin_qr_login()
                self.qr_login = QrLogin(message.client_id, message.request_id, message.challenge_url, message.interval)
                ret_code = UserActionRequired.NoActionConfirmLogin
            elif (mode == AuthCall.QR_POLL):
                ret_code = await self._poll_qr_login(auth_lost_handler)
            elif (mode == AuthCall.TOKEN):
                logger.info("Finalizing Log in using the new auth refresh token and the classic login call")
                username = self._user_info_cache.account_username
                steam_id = self._user_info_cache.steam_id
                refresh_token = self._user_info_cache.refresh_token
                if username is None or steam_id is None or refresh_token is None:
                    ret_code = UserActionRequired.InvalidAuthData
                else:
                    ret_code = await self._require_protocol_client().finalize_login(
                        username, steam_id, refresh_token, auth_lost_handler
                    )
            else:
                ret_code = UserActionRequired.InvalidAuthData

            logger.log(log_level, "Response from auth %r", ret_code)
            if ret_code == UserActionRequired.NoActionRequired:
                self._logged_in = True
                self._failed_connections = 0
            self._answer_auth_request(ret_code)

        logger.info("Finished authentication")

    async def _poll_qr_login(self, auth_lost_handler) -> UserActionRequired:
        if self.qr_login is None:
            return UserActionRequired.TwoFactorExpired
        message = await self._require_protocol_client().poll_qr_login(
            self.qr_login.client_id, self.qr_login.request_id, auth_lost_handler)
        if message is None:
            self.qr_login = None
            return UserActionRequired.TwoFactorExpired
        if message.refresh_token:
            #Steam doesn't send the account separately after a QR login, but the token names it
            try:
                payload = message.refresh_token.split(".")[1]
                account = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                self._user_info_cache.steam_id = int(account["sub"])
            except (IndexError, KeyError, TypeError, ValueError):
                raise UnknownBackendResponse()
            self._user_info_cache.account_username = message.account_name
            self._user_info_cache.persona_name = message.account_name
            self._user_info_cache.access_token = message.access_token
            self._user_info_cache.refresh_token = message.refresh_token
            self.qr_login = None
            return UserActionRequired.NoActionConfirmToken
        #Steam replaces the code every now and then
        if message.new_client_id:
            self.qr_login.client_id = message.new_client_id
        if message.new_challenge_url:
            self.qr_login.challenge_url = message.new_challenge_url
        self.qr_login.scanned = message.had_remote_interaction
        return UserActionRequired.NoActionConfirmLogin

    async def _resume_session(self, auth_lost_handler):
        """Log in with the saved token after a reconnection, and repeat the imports that were cut off."""
        logger.info("Restoring the Steam session")
        try:
            result = await self._require_protocol_client().finalize_login(
                self._user_info_cache.account_username, self._user_info_cache.steam_id,
                self._user_info_cache.refresh_token, auth_lost_handler
            )
        except (InvalidCredentials, AccessDenied) as error:
            await auth_lost_handler(error)
            return
        if result != UserActionRequired.NoActionRequired:
            await auth_lost_handler(InvalidCredentials())
            return

        logger.info("Steam session restored")
        self._connection_restored_callback()
        self._failed_connections = 0
        protocol_client = self._require_protocol_client()
        if self._times_cache.import_in_progress:
            await protocol_client.import_game_times()
        await protocol_client.import_game_stats(self._stats_cache.pending_game_ids)

