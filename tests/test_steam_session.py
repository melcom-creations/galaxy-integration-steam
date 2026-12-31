import asyncio
import re
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

from tests.fake_steam import FakeSteam, GUARD_CODE, PASSWORD, STEAM_ID, USER

from galaxy.api.consts import PresenceState
from galaxy.api.errors import BackendNotAvailable, BackendTimeout, NetworkError
from galaxy.api.types import Authentication, NextStep

import backend_steam_network
from backend_steam_network import SteamNetworkBackend
from persistent_cache_state import PersistentCacheState
from settings import Settings, load_settings, settings_path
from status import StatusReporter, status_path
from steam_network import secure_credential_storage, websocket_client
from steam_network.protocol import protobuf_client
from steam_network.protocol.consts import EResult


async def eventually(condition, timeout=5):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


class SteamSessionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.steam = await self.enterAsyncContext(FakeSteam())
        self.cache, self.credentials, self.added_games, self.lost = {}, None, [], 0
        self.backends, self.popups = [], []
        # DPAPI and the Keychain have their own tests, which need Windows and macOS
        keychain = {}
        self.enterContext(mock.patch.object(
            secure_credential_storage, "_keychain",
            lambda account, secret=None: keychain.setdefault(account, secret) if secret else keychain[account]))
        self.enterContext(mock.patch.object(secure_credential_storage, "_dpapi", lambda _, data: data[::-1]))
        self.enterContext(mock.patch.object(websocket_client, "RECONNECT_INTERVAL_SECONDS", 0.05))
        self.enterContext(mock.patch.object(backend_steam_network, "QR_MIN_POLL_INTERVAL", 0.01))
        self.open_browser = self.enterContext(mock.patch.object(
            backend_steam_network.webbrowser, "open", return_value=True))
        self.addAsyncCleanup(self.stop)

    async def stop(self):
        while self.backends:
            await self.backends.pop().shutdown()

    def start(self, settings=Settings()):
        def store(credentials):
            self.credentials = credentials

        def lost():
            self.lost += 1

        http_client = mock.Mock()
        backend = SteamNetworkBackend(
            http_client, None, PersistentCacheState(), self.cache,
            mock.Mock(), store, self.added_games.append, lost, settings,
            StatusReporter(lambda text, warning: self.popups.append(text)))

        async def servers(_cell_id):
            yield self.steam.address

        backend._websocket_client._websocket_list.get = servers
        self.backends.append(backend)
        return backend

    async def log_in(self):
        """The full sign-in with a password and a Steam Guard code."""
        backend = self.start()
        self.assertIsInstance(await backend.authenticate(), NextStep)
        step = await backend.pass_login_credentials("", {
            "end_uri": "x/login_finished?" + urlencode({"username": USER, "password": PASSWORD})}, [])
        self.assertIn("steamauthenticator", step.auth_params["start_uri"])
        result = await backend.pass_login_credentials("", {
            "end_uri": "x/two_factor_mobile_finished?" + urlencode({"code": GUARD_CODE})}, [])
        result = await self.leave_summary(backend, result)
        self.assertEqual(result, Authentication(str(STEAM_ID), USER))
        backend.tick()
        return backend

    async def leave_summary(self, backend, step):
        self.assertIn("signed_in.html", step.auth_params["start_uri"])
        self.assertNotRegex(step.auth_params["start_uri"], step.auth_params["end_uri_regex"])
        end_uri = "file:///C:/signed_in_finished"
        self.assertRegex(end_uri, step.auth_params["end_uri_regex"])
        return await backend.pass_login_credentials("", {"end_uri": end_uri}, [])

    async def start_qr_login(self):
        backend = self.start()
        step = await backend.authenticate()
        self.assertRegex("file:///qr_start_finished", step.auth_params["end_uri_regex"])
        step = await backend.pass_login_credentials("", {"end_uri": "file:///qr_start_finished"}, [])
        return backend, step.auth_params

    async def restart(self, settings=Settings()):
        await self.stop()
        self.steam.forget_requests()
        backend = self.start(settings)
        self.assertEqual(await backend.authenticate(self.credentials), Authentication(str(STEAM_ID), USER))
        return backend

    async def import_achievements(self, backend, game_ids):
        await backend.prepare_achievements_context(game_ids)
        result = {game_id: await backend.get_unlocked_achievements(game_id, None) for game_id in game_ids}
        backend.achievements_import_complete()
        return result

    async def test_imports_library(self):
        backend = await self.log_in()
        games = {game.game_id: game for game in await backend.get_owned_games()}
        self.assertEqual({"100": "Half-Life", "110": "Portal"}, {i: g.game_title for i, g in games.items()})
        self.assertEqual(["101"], [dlc.dlc_id for dlc in games["100"].dlcs])
        self.assertTrue((await backend.get_subscriptions())[0].owned)
        shared = [game async for batch in backend.get_subscription_games("", None) for game in batch]
        self.assertEqual(["120"], [game.game_id for game in shared])

        await backend.prepare_game_times_context(["100"])
        game_time = await backend.get_game_time("100", None)
        self.assertEqual((60, 5000), (game_time.time_played, game_time.last_played_time))

        settings = await backend.prepare_game_library_settings_context(["100", "110"])
        first = await backend.get_game_library_settings("100", settings)
        second = await backend.get_game_library_settings("110", settings)
        self.assertEqual((["Favourites"], False, [], True), (first.tags, first.hidden, second.tags, second.hidden))

    async def test_qr_login(self):
        self.steam.qr_answers = ["waiting", "renewed", "scanned", "approved"]
        backend, step = await self.start_qr_login()
        page = backend._qr_login_page
        await eventually(lambda: page._status["state"] == "approved")
        self.open_browser.assert_called_once_with(page.browser_url)
        self.assertEqual("https://s.team/q/1/1000000000000000002", page._challenge_url)

        end_uri = step["start_uri"].replace("/window", "/qr_approved_finished")
        self.assertRegex(end_uri, step["end_uri_regex"])
        self.assertNotRegex(step["start_uri"], step["end_uri_regex"])
        result = await backend.pass_login_credentials("", {"end_uri": end_uri}, [])
        result = await self.leave_summary(backend, result)
        self.assertEqual(Authentication(str(STEAM_ID), USER), result)
        self.assertEqual(2, len(await backend.get_owned_games()))
        backend.tick()
        await self.restart()

    async def test_expired_qr_code_is_replaced(self):
        self.steam.qr_answers = ["expired", "expired", "approved"]
        backend, _ = await self.start_qr_login()
        await eventually(lambda: backend._qr_login_page._status["state"] == "approved")
        self.assertEqual(3, self.steam.qr_codes)

    async def test_qr_login_survives_dropped_connection(self):
        backend, _ = await self.start_qr_login()
        await eventually(lambda: backend._qr_login_page._status["state"] == "waiting")
        self.steam.drop_connections()
        self.steam.qr_answers = ["approved"]
        await eventually(lambda: backend._qr_login_page._status["state"] == "approved")

    async def test_waiting_at_the_sign_in_page_does_not_use_up_servers(self):
        with mock.patch.object(websocket_client, "STABLE_CONNECTION_SECONDS", 0):
            backend, _ = await self.start_qr_login()
            await eventually(lambda: backend._qr_login_page._status["state"] == "waiting")
            for connections in range(2, 8):
                await self.steam.refuse_idle_connection()
                await eventually(lambda: len(self.steam.connections) == connections)
            self.assertEqual({}, backend._websocket_client._websocket_list._servers_blacklist)
            self.steam.qr_answers = ["approved"]
            await eventually(lambda: backend._qr_login_page._status["state"] == "approved")

    async def test_password_instead_of_qr_code(self):
        backend, _ = await self.start_qr_login()
        page = backend._qr_login_page
        step = await backend.pass_login_credentials("", {"end_uri": "http://x/qr_password_finished"}, [])
        self.assertIn("view=login", step.auth_params["start_uri"])
        self.assertIsNone(page._server)
        self.steam.qr_codes = 0
        step = await backend.pass_login_credentials("", {
            "end_uri": "x/login_finished?" + urlencode({"username": USER, "password": PASSWORD})}, [])
        self.assertIn("steamauthenticator", step.auth_params["start_uri"])

    async def test_nobody_scans_and_then_tries_again(self):
        with mock.patch.object(backend_steam_network, "QR_LOGIN_TIMEOUT", 0.2):
            backend, _ = await self.start_qr_login()
            await eventually(lambda: backend._qr_login_page._status["state"] == "failed")
        self.steam.qr_answers = ["approved"]
        await backend.pass_login_credentials("", {"end_uri": "http://x/qr_start_finished"}, [])
        await eventually(lambda: backend._qr_login_page._status["state"] == "approved")

    async def test_window_shows_code_when_browser_does_not_open(self):
        self.open_browser.return_value = False
        backend, _ = await self.start_qr_login()
        await eventually(lambda: not backend._qr_login_page._status["browser_opened"])

    async def test_restart_uses_saved_login_and_library(self):
        await (await self.log_in()).get_owned_games()
        backend = await self.restart()
        self.assertEqual(2, len(await backend.get_owned_games()))
        await asyncio.sleep(0.1)
        self.assertEqual(([], []), (self.steam.requested_packages, self.steam.requested_apps))

    async def test_purchase_requests_only_the_new_package(self):
        backend = await self.log_in()
        await backend.get_owned_games()
        self.steam.forget_requests()
        self.steam.packages[13] = (1234, 1, [130])
        self.steam.apps[130] = ("New Game", "game", None)
        await self.steam.send_licenses(self.steam.connections[-1])
        await eventually(lambda: 130 in self.steam.requested_apps and backend._games_cache.ready)
        self.assertEqual(([13], [130]), (self.steam.requested_packages, self.steam.requested_apps))
        await backend._update_owned_games()
        self.assertEqual(["130"], [game.game_id for game in self.added_games])

    async def test_changed_and_removed_packages(self):
        backend = await self.log_in()
        await backend.get_owned_games()
        self.steam.packages[10] = (1234, 2, [100])
        del self.steam.packages[11]
        backend = await self.restart()
        games = await backend.get_owned_games()
        self.assertEqual([10], self.steam.requested_packages)
        self.assertEqual([("100", [])], [(game.game_id, game.dlcs) for game in games])

    async def test_borrowed_game_is_not_added_as_owned(self):
        backend = await self.log_in()
        await backend.get_owned_games()
        self.steam.packages[14] = (999, 1, [140])
        self.steam.apps[140] = ("Friend's Game", "game", None)
        await self.steam.send_licenses(self.steam.connections[-1])
        await eventually(lambda: 140 in self.steam.requested_apps and backend._games_cache.ready)
        await backend._update_owned_games()
        self.assertEqual([], self.added_games)

    def add_other_apps(self):
        self.steam.packages[20] = (1234, 1, [200, 201, 202, 203, 204])
        self.steam.apps.update({
            200: ("Swan Demo", "Demo", 9999), 201: ("Edge Playtest", "Beta", None), 202: ("Server", "Tool", None),
            203: ("Songs", "Music", None), 204: ("Lonely DLC", "DLC", 9999)})

    async def test_demos_are_optional_and_skipped_apps_are_logged(self):
        self.add_other_apps()
        lines = []
        with mock.patch.object(backend_steam_network.logger, "info", lambda text, *args: lines.append(text % args)):
            backend = await self.log_in()
            games = await backend.get_owned_games()
        self.assertEqual({"100", "110"}, {game.game_id for game in games})
        self.assertIn("Imported 2 games and skipped 1 beta, 1 demo, 1 dlc, 1 music, 1 tool", lines)
        self.assertEqual(["Skipped beta: 201", "Skipped demo: 200", "Skipped dlc: 204"],
                         [line for line in lines if line.startswith("Skipped")])

        # switching it on needs nothing new from Steam, and switching it off removes them again
        backend = await self.restart(Settings(import_demos=True))
        self.assertEqual({"100", "110", "200", "201"}, {game.game_id for game in await backend.get_owned_games()})
        self.assertEqual([], self.steam.requested_apps)
        backend = await self.restart()
        self.assertEqual({"100", "110"}, {game.game_id for game in await backend.get_owned_games()})

    async def test_tickbox_applies_to_the_first_import_and_is_saved(self):
        self.add_other_apps()
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict("os.environ", {"LOCALAPPDATA": folder}))
        backend = self.start()
        step = await backend.authenticate()
        self.assertIn("import_demos=no", step.auth_params["start_uri"])

        end_uri = "file:///C:/qr_start_finished?import_demos=yes"
        self.assertRegex(end_uri, step.auth_params["end_uri_regex"])
        step = await backend.pass_login_credentials("", {"end_uri": end_uri}, [])
        self.assertIn("/window", step.auth_params["start_uri"])
        self.assertTrue(load_settings().import_demos)
        step = await backend.pass_login_credentials("", {"end_uri": "http://x/qr_password_finished"}, [])
        self.assertIn("import_demos=yes", step.auth_params["start_uri"])

        await backend.pass_login_credentials("", {"end_uri": "http://x/qr_start_finished"}, [])  # "Try again" keeps it
        self.steam.qr_answers = ["approved"]
        await eventually(lambda: backend._qr_login_page._status["state"] == "approved")
        await backend.pass_login_credentials("", {"end_uri": "http://x/qr_approved_finished"}, [])
        self.assertIn("200", {game.game_id for game in await backend.get_owned_games()})

    async def test_tickbox_with_password_login(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict("os.environ", {"LOCALAPPDATA": folder}))
        backend = self.start(Settings(import_demos=True))
        await backend.authenticate()
        step = await backend.pass_login_credentials("", {"end_uri": "file:///login_finished?" + urlencode(
            {"username": USER, "password": PASSWORD, "import_demos": "no"})}, [])
        self.assertIn("steamauthenticator", step.auth_params["start_uri"])
        self.assertFalse(backend._games_cache.import_demos)
        self.assertIn("import_demos = no", settings_path().read_text())

    async def test_choice_applies_even_if_it_cannot_be_saved(self):
        backend = self.start()
        await backend.authenticate()
        with mock.patch.dict("os.environ", {"LOCALAPPDATA": __file__}):
            await backend.pass_login_credentials("", {"end_uri": "file:///qr_start_finished?import_demos=yes"}, [])
        self.assertTrue(backend._games_cache.import_demos)

    async def test_new_demo_is_added_only_when_wanted(self):
        await self.log_in()
        for settings, expected in ((Settings(), []), (Settings(import_demos=True), ["200", "201"])):
            self.steam.packages.pop(20, None)
            backend = await self.restart(settings)
            await backend.get_owned_games()
            self.add_other_apps()
            self.steam.packages[20] = (1234, len(expected) + 5, [200, 201])
            await self.steam.send_licenses(self.steam.connections[-1])
            await eventually(lambda: 20 in self.steam.requested_packages and backend._games_cache.ready)
            await backend._update_owned_games()
            self.assertEqual(expected, sorted(game.game_id for game in self.added_games))

    async def test_items_steam_will_not_describe_do_not_block(self):
        self.steam.unknown_apps, self.steam.unknown_packages = {110}, {12}
        backend = await self.log_in()
        started = time.monotonic()
        self.assertEqual(["100"], [game.game_id for game in await backend.get_owned_games()])
        self.assertLess(time.monotonic() - started, 5)

    async def test_achievements(self):
        backend = await self.log_in()
        achievements = await self.import_achievements(backend, ["100", "110"])
        self.assertEqual([("ACH_START", "Good Morning", 4900)], [
            (a.achievement_id, a.achievement_name, a.unlock_time) for a in achievements["100"]])
        self.assertEqual([], achievements["110"])

    async def test_only_played_games_are_requested_again(self):
        achievements = await self.import_achievements(await self.log_in(), ["100", "110"])
        backend = await self.restart()
        self.steam.times[110] = (6000, 45)
        self.steam.achievements[110] = [(1, "CAKE", "Cake", 5900)]
        again = await self.import_achievements(backend, ["100", "110"])
        self.assertEqual([110], self.steam.requested_achievements)
        self.assertEqual(achievements["100"], again["100"])
        self.assertEqual("CAKE", again["110"][0].achievement_id)

    async def test_achievements_arrive_while_another_game_is_stuck(self):
        self.steam.silent_games = {110}
        backend = await self.log_in()
        await backend.prepare_achievements_context(["100", "110"])
        stuck = asyncio.create_task(backend.get_unlocked_achievements("110", None))
        async with asyncio.timeout(2):
            self.assertEqual(1, len(await backend.get_unlocked_achievements("100", None)))
        self.assertFalse(stuck.done())
        stuck.cancel()

    async def test_unanswered_game_is_retried_and_then_fails(self):
        self.steam.silent_games = {110}
        backend = await self.log_in()
        with mock.patch.multiple(protobuf_client, ACHIEVEMENT_RESPONSE_TIMEOUT=0.05, ACHIEVEMENT_RETRY_DELAY=0.01):
            await backend.prepare_achievements_context(["110"])
            with self.assertRaises(BackendTimeout):
                await backend.get_unlocked_achievements("110", None)
        self.assertEqual([110] * 3, self.steam.requested_achievements)

    async def test_many_achievements_with_few_slots(self):
        backend = await self.log_in()
        game_ids = [str(i) for i in range(1000, 1200)]
        async with asyncio.timeout(20):
            await self.import_achievements(backend, game_ids)
        self.assertEqual(sorted(map(int, game_ids)), sorted(self.steam.requested_achievements))

    async def test_requests_do_not_wait_for_other_traffic(self):
        backend = await self.log_in()
        await backend.get_owned_games()
        await asyncio.sleep(0.2)
        started = time.monotonic()
        await backend.prepare_game_times_context([])
        self.assertLess(time.monotonic() - started, 1)

    async def test_logs_in_again_after_dropped_connection(self):
        backend = await self.log_in()
        for expected_logons in (2, 3):
            self.steam.drop_connections()
            await eventually(lambda: self.steam.logons == expected_logons)
            await backend.prepare_game_times_context([])
            self.assertEqual(60, (await backend.get_game_time("100", None)).time_played)
        self.assertEqual(0, self.lost)

    async def test_import_survives_dropped_connection(self):
        self.steam.silent_games = {100}
        backend = await self.log_in()
        await backend.prepare_achievements_context(["100"])
        await eventually(lambda: self.steam.requested_achievements == [100])
        self.steam.silent_games = set()
        self.steam.drop_connections()
        async with asyncio.timeout(5):
            self.assertEqual(1, len(await backend.get_unlocked_achievements("100", None)))

    async def test_waits_between_attempts_while_offline(self):
        for error in (NetworkError, BackendNotAvailable, BackendTimeout):
            with self.subTest(error=error.__name__), mock.patch.multiple(
                    websocket_client, STABLE_CONNECTION_SECONDS=0.05, RECONNECT_INTERVAL_SECONDS=0.1):
                self.steam.logons = 0
                backend = await self.log_in()
                await asyncio.sleep(0.1)  # a long, healthy session
                attempts = []

                async def offline(_cell_id):
                    attempts.append(time.monotonic())
                    raise error()
                    yield

                online = backend._websocket_client._websocket_list.get
                backend._websocket_client._websocket_list.get = offline
                self.steam.drop_connections()
                await asyncio.sleep(0.65)
                self.assertGreaterEqual(len(attempts), 2)
                self.assertLessEqual(len(attempts), 9)
                if error is NetworkError:  # back within one interval, however long it took
                    self.assertGreaterEqual(len(attempts), 5)

                backend._websocket_client._websocket_list.get = online
                await eventually(lambda: self.steam.logons == 2)
                await self.stop()

    async def test_reconnects_when_steam_is_briefly_unavailable(self):
        backend = await self.log_in()
        self.steam.logon_results = [
            EResult.ServiceUnavailable, EResult.RateLimitExceeded, EResult.TryAnotherCM, EResult.ConnectFailed]
        self.steam.drop_connections()
        await eventually(lambda: self.steam.logons == 6)
        await backend.prepare_game_times_context([])
        self.assertEqual(0, self.lost)

    async def test_first_login_is_repeated_on_another_server(self):
        await self.log_in()
        await self.stop()
        self.steam.logon_results = [EResult.TryAnotherCM]
        await self.restart()

    async def test_revoked_login_is_reported_and_can_be_repeated(self):
        backend = await self.log_in()
        self.steam.logon_results = [EResult.AccessDenied]
        self.steam.drop_connections()
        await eventually(lambda: self.lost == 1)
        self.assertEqual(Authentication(str(STEAM_ID), USER), await backend.authenticate(self.credentials))
        await backend.prepare_game_times_context([])

    async def test_authenticating_twice_replaces_the_session(self):
        backend = await self.log_in()
        self.assertEqual(Authentication(str(STEAM_ID), USER), await backend.authenticate(self.credentials))
        await backend.prepare_game_times_context([])
        self.assertEqual(2, self.steam.logons)

    async def test_unreadable_saved_login_asks_to_sign_in(self):
        backend = self.start()
        self.assertIsInstance(await backend.authenticate({"_format_version": "v3_encrypted", "steam_id": "x"}), NextStep)

    async def test_friends_and_presence(self):
        backend = await self.log_in()
        friend_id = STEAM_ID + 1
        await self.steam.send_friends(self.steam.connections[-1], friend_id, "Alyx", "A")
        async with asyncio.timeout(5):
            friend, = await backend.get_friends()
        self.assertEqual((str(friend_id), "Alyx (A)"), (friend.user_id, friend.user_name))
        context = await backend.prepare_user_presence_context([str(friend_id)])
        presence = await backend.get_user_presence(str(friend_id), context)
        self.assertEqual(PresenceState.Online, presence.presence_state)

    async def test_shutdown_before_login(self):
        await self.start().shutdown()
        self.backends.clear()

    # status messages

    @staticmethod
    def library_text(step):
        return parse_qs(urlsplit(step.auth_params["start_uri"]).query)["library"][0]

    async def test_messages_at_sign_in_and_start_up(self):
        self.add_other_apps()
        with mock.patch.object(backend_steam_network, "next_step_response",
                               wraps=backend_steam_network.next_step_response) as pages:
            backend = await self.log_in()
        self.assertEqual("Found 2 games to import. Ignoring 1 demo, 1 playtest, 1 soundtrack, 1 tool and 1 other.",
                         parse_qs(urlsplit(pages.call_args.args[0]).query)["library"][0])
        await backend.get_owned_games()
        self.assertEqual([], self.popups)  # the window has just said it

        backend = await self.restart()
        self.assertEqual([], self.popups)
        await backend.get_owned_games()
        await backend.get_owned_games()  # a sync that finds nothing new is silent
        self.assertEqual([
            "Signed in to Steam with your saved login. Imported 2 of 7 items. "
            "Ignored 1 demo, 1 playtest, 1 soundtrack, 1 tool and 1 other."], self.popups)

    async def test_sign_in_does_not_wait_for_a_slow_library(self):
        with mock.patch.object(backend_steam_network, "SIGNED_IN_PAGE_TIMEOUT", 0.05), \
                mock.patch.object(self.steam, "_handle_product_info", mock.AsyncMock()):
            backend, _ = await self.start_qr_login()
            self.steam.qr_answers = ["approved"]
            await eventually(lambda: backend._qr_login_page._status["state"] == "approved")
            step = await backend.pass_login_credentials("", {"end_uri": "http://x/qr_approved_finished"}, [])
        self.assertEqual("Your library is still loading.", self.library_text(step))
        await self.leave_summary(backend, step)
        with mock.patch.object(backend_steam_network, "GAME_CACHE_IS_READY_TIMEOUT", 0.05):
            await backend.get_owned_games()
        self.assertTrue(self.popups[0].startswith("Signed in to Steam. Imported 0 of "), self.popups)

    async def test_messages_about_library_changes(self):
        backend = await self.log_in()
        await backend.get_owned_games()
        self.steam.packages[13] = (1234, 1, [130])
        self.steam.apps[130] = ("New Game", "game", None)
        await self.steam.send_licenses(self.steam.connections[-1])
        await eventually(lambda: 130 in self.steam.requested_apps and backend._games_cache.ready)
        await backend._update_owned_games()
        self.assertEqual(["Steam library updated: 1 game added, 3 in total."], self.popups)
        await backend.get_owned_games()
        del self.steam.packages[13]
        await self.steam.send_licenses(self.steam.connections[-1])
        await eventually(lambda: "13" not in backend._games_cache._licenses)
        await backend.get_owned_games()
        self.assertEqual("Steam library updated: 1 game removed, 2 in total.", self.popups[-1])
        self.assertEqual(2, len(self.popups))

    async def test_one_pair_of_messages_per_outage(self):
        backend = await self.log_in()
        servers = backend._websocket_client._websocket_list

        async def offline(_cell_id):
            raise NetworkError()
            yield

        for _ in range(2):
            self.popups.clear()
            self.steam.logons = 0
            online, servers.get = servers.get, offline
            self.steam.drop_connections()
            await asyncio.sleep(0.3)
            self.assertEqual(["Steam connection lost. Retrying about every 20 seconds."], self.popups)
            servers.get = online
            await eventually(lambda: len(self.popups) == 2)
            self.assertEqual("Steam connection restored after 1 second.", self.popups[1])

    async def test_brief_drop_is_silent(self):
        await self.log_in()
        self.steam.drop_connections()
        await eventually(lambda: self.steam.logons == 2)
        await asyncio.sleep(0.1)
        self.assertEqual([], self.popups)

    async def test_message_when_starting_offline(self):
        await self.log_in()
        await self.stop()
        backend = self.start()
        servers = backend._websocket_client._websocket_list

        async def offline(_cell_id):
            raise NetworkError()
            yield

        online, servers.get = servers.get, offline
        with mock.patch.object(backend_steam_network, "AUTH_STEP_TIMEOUT", 0.2), self.assertRaises(BackendTimeout):
            await backend.authenticate(self.credentials)
        servers.get = online
        await backend.authenticate(self.credentials)
        self.assertEqual(["Can't reach Steam. Retrying about every 20 seconds.",
                          "Connected to Steam after 1 second."], self.popups)

    async def test_message_when_the_saved_login_ends(self):
        refused = "Steam no longer accepts your saved login. Reconnect Steam in Galaxy's settings."
        await self.log_in()
        self.steam.logon_results = [EResult.AccessDenied]
        self.steam.drop_connections()
        await eventually(lambda: self.lost == 1)
        self.assertEqual([refused], self.popups)

        await self.stop()
        self.popups.clear()
        self.steam.logon_results = [EResult.AccessDenied]
        self.assertIsInstance(await self.start().authenticate(self.credentials), NextStep)
        self.assertEqual([refused], self.popups)

    async def test_status_file(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict("os.environ", {"LOCALAPPDATA": folder}))
        await self.log_in()
        backend = await self.restart()
        await backend.get_owned_games()
        await self.import_achievements(backend, ["100", "110"])
        self.steam.silent_games, self.steam.times[110] = {110}, (6000, 45)
        with mock.patch.multiple(protobuf_client, ACHIEVEMENT_RESPONSE_TIMEOUT=0.05, ACHIEVEMENT_RETRY_DELAY=0.01):
            await backend.prepare_achievements_context(["100", "110"])
            await backend.get_unlocked_achievements("110", None)
            backend.achievements_import_complete()
        text = status_path().read_text(encoding="utf-8")
        for line in ("Signed in to Steam.\n", f"Saved login unlocked with {secure_credential_storage.PROTECTION}\n",
                     "Signed in to Steam with your saved login.\n", "Imported 2 of 2 items.\n",
                     "Achievements up to date for 2 games\n", "Achievements up to date for 1 game. Steam didn't answer for 1,"):
            self.assertRegex(text, r"\d\d:\d\d:\d\d " + re.escape(line))
        self.assertNotIn(USER, text)
        self.assertNotIn(str(STEAM_ID), text)

    async def test_other_account_does_not_get_saved_achievements(self):
        backend = await self.log_in()
        await self.import_achievements(backend, ["100"])
        saved = self.cache["achievements"]
        backend._stats_cache.loads(saved, "another account")
        self.assertIsNone(backend._stats_cache.get("100"))


if __name__ == "__main__":
    unittest.main()
