"""A stand-in for Steam's connection servers that speaks the real protocol on localhost."""
import asyncio
import base64
import gzip
import json
import random
import struct

import vdf
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

import steam_network.protocol  # makes the generated messages importable
from steam_network.protocol.consts import EFriendRelationship, EMsg, EResult
from steam_network.protocol.messages import (
    service_cloudconfigstore_pb2 as cloud,
    steammessages_auth_pb2 as auth,
    steammessages_base_pb2 as base,
    steammessages_clientserver_appinfo_pb2 as appinfo,
    steammessages_clientserver_friends_pb2 as friends,
    steammessages_clientserver_login_pb2 as login,
    steammessages_clientserver_pb2 as clientserver,
    steammessages_player_pb2 as player,
)

PROTO_MASK = 0x80000000
ACCOUNT_ID = 1234
STEAM_ID = 0x0110000100000000 + ACCOUNT_ID
USER, PASSWORD, GUARD_CODE = "gordon", "correct horse", "ABC12"
# a login token names its account
TOKEN = "header.%s.signature" % base64.urlsafe_b64encode(json.dumps({"sub": str(STEAM_ID)}).encode()).decode().rstrip("=")


def _prime(bits, rng):
    while True:
        n = rng.getrandbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if n % 65537 != 1 and all(pow(a, n - 1, n) == 1 for a in (2, 3, 5, 7, 11, 13)):
            return n


class RsaKey:
    def __init__(self, bits=1024):
        rng = random.Random(7)
        p, q = _prime(bits // 2, rng), _prime(bits // 2, rng)
        self.n, self.e, self.d = p * q, 65537, pow(65537, -1, (p - 1) * (q - 1))

    def decrypt(self, data):
        size = (self.n.bit_length() + 7) // 8
        block = pow(int.from_bytes(data, "big"), self.d, self.n).to_bytes(size, "big")
        assert block[:2] == b"\x00\x02"
        end = block.index(b"\x00", 2)
        assert end >= 10, "padding must be at least 8 bytes"
        return block[end + 1:]


class FakeSteam:
    def __init__(self):
        self.key = RsaKey()
        # package id -> (owner, change number, app ids); app id -> metadata
        self.packages = {
            10: (ACCOUNT_ID, 1, [100, 101]),
            11: (ACCOUNT_ID, 1, [110]),
            12: (999, 1, [120]),
        }
        self.apps = {
            100: ("Half-Life", "Game", None),
            101: ("Opposing Force", "DLC", 100),
            110: ("Portal", "game", None),
            120: ("Borrowed Game", "game", None),
        }
        self.unknown_apps, self.unknown_packages = set(), set()
        self.times = {100: (5000, 60), 110: (4000, 30)}
        self.achievements = {100: [(1, "ACH_START", "Good Morning", 4900)]}
        self.collections = {"Favourites": [100], "hidden": [110]}
        self.logon_results = []  # results to use before accepting
        self.silent_games = set()
        self.qr_codes = 0
        self.qr_answers = []  # what the next polls find: 'waiting', 'renewed', 'scanned', 'expired' or 'approved'
        self.connections = []
        self.logons = 0
        self.requested_packages, self.requested_apps, self.requested_achievements = [], [], []

    async def __aenter__(self):
        self._server = await serve(self._serve, "127.0.0.1", 0)
        self.address = "ws://127.0.0.1:%d/" % self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self._server.close()
        await self._server.wait_closed()

    @property
    def qr_url(self):
        return f"https://s.team/q/1/{10**18 + self.qr_codes}"

    def drop_connections(self):
        for connection in self.connections:
            connection.transport.abort()

    def forget_requests(self):
        for requests in (self.requested_packages, self.requested_apps, self.requested_achievements):
            requests.clear()

    async def _serve(self, connection):
        self.connections.append(connection)
        try:
            async for packet in connection:
                raw_emsg, header_length = struct.unpack("<2I", packet[:8])
                header = base.CMsgProtoBufHeader.FromString(packet[8:8 + header_length])
                await self._handle(connection, raw_emsg & ~PROTO_MASK, header, packet[8 + header_length:])
        except ConnectionClosed:
            pass

    @staticmethod
    def _pack(emsg, message, header=None):
        header = (header or base.CMsgProtoBufHeader()).SerializeToString()
        return struct.pack("<2I", emsg | PROTO_MASK, len(header)) + header + message.SerializeToString()

    async def send(self, connection, emsg, message, request=None, result=EResult.OK):
        header = base.CMsgProtoBufHeader(client_sessionid=5)
        if request is not None:
            header.jobid_target = request.jobid_source
            header.target_job_name = request.target_job_name
            header.eresult = result
        await connection.send(self._pack(emsg, message, header))

    async def _handle(self, connection, emsg, header, body):
        if emsg == EMsg.ClientLogon:
            await self._handle_logon(connection, login.CMsgClientLogon.FromString(body))
        elif emsg == EMsg.ClientPICSProductInfoRequest:
            await self._handle_product_info(connection, appinfo.CMsgClientPICSProductInfoRequest.FromString(body))
        elif emsg in (EMsg.ServiceMethodCallFromClient, EMsg.ServiceMethodCallFromClientNonAuthed):
            response = self._handle_service_method(header.target_job_name, body)
            if isinstance(response, tuple):
                await self.send(connection, EMsg.ServiceMethodResponse, response[1], header, response[0])
            elif response is not None:
                await self.send(connection, EMsg.ServiceMethodResponse, response, header)

    async def _handle_logon(self, connection, message):
        self.logons += 1
        result = self.logon_results.pop(0) if self.logon_results else EResult.OK
        if message.access_token != TOKEN:
            result = EResult.AccessDenied
        response = login.CMsgClientLogonResponse(
            eresult=result, heartbeat_seconds=30, client_supplied_steamid=STEAM_ID)
        await self.send(connection, EMsg.ClientLogOnResponse, response)
        if result == EResult.OK:
            await self.send_licenses(connection)

    async def refuse_idle_connection(self):
        """Steam does this to every connection that isn't logged in after about a minute."""
        await self.send(self.connections[-1], EMsg.ClientLogOnResponse,
                        login.CMsgClientLogonResponse(eresult=EResult.TryAnotherCM))

    async def send_licenses(self, connection):
        licenses = clientserver.CMsgClientLicenseList()
        for package_id, (owner, change_number, _) in self.packages.items():
            licenses.licenses.add(package_id=package_id, owner_id=owner, change_number=change_number)
        packet = self._pack(EMsg.ClientLicenseList, licenses)
        payload = struct.pack("<I", len(packet)) + packet
        await self.send(connection, EMsg.Multi, base.CMsgMulti(
            size_unzipped=len(payload), message_body=gzip.compress(payload)))

    async def send_friends(self, connection, steam_id, name, nickname):
        relationships = friends.CMsgClientFriendsList(bincremental=False)
        relationships.friends.add(ulfriendid=steam_id, efriendrelationship=EFriendRelationship.Friend)
        await self.send(connection, EMsg.ClientFriendsList, relationships)
        state = friends.CMsgClientPersonaState()
        state.friends.add(friendid=steam_id, player_name=name, persona_state=1, avatar_hash=b"\1" * 20)
        await self.send(connection, EMsg.ClientPersonaState, state)
        nicknames = friends.CMsgClientPlayerNicknameList()
        nicknames.nicknames.add(steamid=steam_id, nickname=nickname)
        await self.send(connection, EMsg.ClientPlayerNicknameList, nicknames)

    async def _handle_product_info(self, connection, request):
        response = appinfo.CMsgClientPICSProductInfoResponse()
        for item in request.packages:
            self.requested_packages.append(item.packageid)
            if item.packageid in self.unknown_packages:
                response.unknown_packageids.append(item.packageid)
                continue
            content = {str(item.packageid): {"appids": {
                str(i): app_id for i, app_id in enumerate(self.packages[item.packageid][2])}}}
            response.packages.add(packageid=item.packageid, buffer=b"\0\0\0\0" + vdf.binary_dumps(content))
        for item in request.apps:
            self.requested_apps.append(item.appid)
            if item.appid in self.unknown_apps:
                response.unknown_appids.append(item.appid)
                continue
            title, type_, parent = self.apps[item.appid]
            content = {"appinfo": {"appid": str(item.appid), "common": {"name": title, "type": type_}}}
            if parent is not None:
                content["appinfo"]["extended"] = {"dlcforappid": str(parent)}
            response.apps.add(appid=item.appid, buffer=vdf.dumps(content).encode() + b"\0")
        await self.send(connection, EMsg.ClientPICSProductInfoResponse, response)

    def _handle_service_method(self, name, body):
        if name == "Authentication.GetPasswordRSAPublicKey#1":
            return auth.CAuthentication_GetPasswordRSAPublicKey_Response(
                publickey_mod="%x" % self.key.n, publickey_exp="%x" % self.key.e, timestamp=1)

        if name == "Authentication.BeginAuthSessionViaCredentials#1":
            request = auth.CAuthentication_BeginAuthSessionViaCredentials_Request.FromString(body)
            assert request.account_name == USER
            assert self.key.decrypt(base64.b64decode(request.encrypted_password)).decode() == PASSWORD
            response = auth.CAuthentication_BeginAuthSessionViaCredentials_Response(
                client_id=1, steamid=STEAM_ID, request_id=b"id", interval=1)
            response.allowed_confirmations.add(
                confirmation_type=auth.EAuthSessionGuardType.k_EAuthSessionGuardType_DeviceCode)
            return response

        if name == "Authentication.UpdateAuthSessionWithSteamGuardCode#1":
            request = auth.CAuthentication_UpdateAuthSessionWithSteamGuardCode_Request.FromString(body)
            assert request.code == GUARD_CODE
            return auth.CAuthentication_UpdateAuthSessionWithSteamGuardCode_Response()

        if name == "Authentication.BeginAuthSessionViaQR#1":
            request = auth.CAuthentication_BeginAuthSessionViaQR_Request.FromString(body)
            assert "GOG Galaxy" in request.device_friendly_name
            self.qr_codes += 1
            return auth.CAuthentication_BeginAuthSessionViaQR_Response(
                client_id=self.qr_codes, challenge_url=self.qr_url, request_id=b"qr", interval=0.01)

        if name == "Authentication.PollAuthSessionStatus#1" and self.qr_codes:
            request = auth.CAuthentication_PollAuthSessionStatus_Request.FromString(body)
            assert (request.client_id, request.request_id) == (self.qr_codes, b"qr")
            answer = self.qr_answers.pop(0) if self.qr_answers else "waiting"
            response = auth.CAuthentication_PollAuthSessionStatus_Response()
            if answer == "expired":
                return EResult.Expired, response
            if answer == "renewed":
                self.qr_codes += 1
                response.new_client_id, response.new_challenge_url = self.qr_codes, self.qr_url
            response.had_remote_interaction = answer in ("scanned", "approved")
            if answer == "approved":
                response.refresh_token, response.account_name = TOKEN, USER
            return response

        if name == "Authentication.PollAuthSessionStatus#1":
            return auth.CAuthentication_PollAuthSessionStatus_Response(refresh_token=TOKEN, account_name=USER)

        if name == "Player.ClientGetLastPlayedTimes#1":
            response = player.CPlayer_GetLastPlayedTimes_Response()
            for app_id, (last_played, minutes) in self.times.items():
                response.games.add(appid=app_id, last_playtime=last_played, playtime_forever=minutes)
            return response

        if name == "Player.GetUserAchievements#1":
            app_id = player.CPlayer_GetUserAchievements_Request.FromString(body).appid
            self.requested_achievements.append(app_id)
            if app_id in self.silent_games:
                return None
            response = player.CPlayer_GetUserAchievements_Response()
            for key, _, _, unlock_time in self.achievements.get(app_id, []):
                response.achievements.add(internal_key=key, unlocked=True, unlock_time=unlock_time)
            return response

        if name == "Player.GetGameAchievements#1":
            app_id = player.CPlayer_GetGameAchievements_Request.FromString(body).appid
            if app_id in self.silent_games:
                return None
            response = player.CPlayer_GetGameAchievements_Response()
            for key, internal_name, title, _ in self.achievements.get(app_id, []):
                response.achievements.add(internal_key=key, internal_name=internal_name, localized_name=title)
            return response

        if name == "CloudConfigStore.Download#1":
            response = cloud.CCloudConfigStore_Download_Response()
            data = response.data.add()
            for collection, app_ids in self.collections.items():
                data.entries.add(key=collection, value=json.dumps({"name": collection, "added": app_ids}))
            return response
        return None
