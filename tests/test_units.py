import asyncio
import ctypes
import hashlib
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from tests import SRC

import vdf

import client
import plugin
import settings
import status
import windows_notification
from galaxy.api import jsonrpc
from galaxy.api.errors import BackendNotAvailable, NetworkError
from http_client import HttpClient
from steam_network import machine_id, presence, qr_code, secure_credential_storage
from steam_network.appinfo import parse_app_info
from steam_network.games_cache import GamesCache
from steam_network.protocol.steam_types import ProtoUserInfo
from steam_network.qr_login import QrLoginPage
from steam_network.websocket_list import WebSocketList

KNOWN_QR_CODES = {
    'https://s.team/q/1/12345678901234567890': (29, 'f817921cab5d05a8'),
    'a': (21, '0b2a5ded825360b8'),
    "https://s.team/" + "0123456789" * 14: (53, 'd634e940273e8cea'),
}


def steam_license(package_id, shared=False, change_number=1):
    return types.SimpleNamespace(
        license=types.SimpleNamespace(package_id=package_id, change_number=change_number), shared=shared)


class AppInfoTest(unittest.TestCase):
    def dump(self, common, **sections):
        return vdf.dumps({"appinfo": {"appid": "1", "common": common, **sections}}, pretty=True)

    def test_reads_same_values_as_full_parser(self):
        for title in ("Portal", 'The "Best" Game', "back\\slash", "{braces}", "two\nlines", "Ōkami", "tab\there"):
            text = self.dump({"clienticon": "x", "name": title, "type": "Game", "languages": {"name": "wrong"}},
                             config={"launch": {"0": {"type": "wrong"}}}, extended={"developer": "d"})
            self.assertEqual(vdf.loads(text)["appinfo"]["common"]["name"], parse_app_info(text).title)
            self.assertEqual("game", parse_app_info(text).type)

    def test_dlc_parent(self):
        common = {"name": "Extra", "type": "DLC", "parent": "7"}
        self.assertEqual("8", parse_app_info(self.dump(common, extended={"DLCForAppID": "8"})).parent)
        self.assertEqual("7", parse_app_info(self.dump(common)).parent)

    def test_no_name(self):
        self.assertIsNone(parse_app_info('"appinfo"\n{\n"appid" "5"\n"public_only" "1"\n}\n'))

    def test_unquoted_text_uses_full_parser(self):
        self.assertEqual("Quake", parse_app_info("appinfo\n{\ncommon\n{\nname Quake\ntype game\n}\n}\n").title)


class QrCodeTest(unittest.TestCase):
    def test_known_codes(self):
        # Checked with OpenCV's QR code reader when they were added.
        for text, expected in KNOWN_QR_CODES.items():
            matrix = qr_code.encode(text)
            packed = "\n".join("".join("#" if dark else "." for dark in row) for row in matrix)
            self.assertEqual(expected, (len(matrix), hashlib.sha256(packed.encode()).hexdigest()[:16]))

    def test_too_long(self):
        with self.assertRaises(ValueError):
            qr_code.encode("x" * 214)


class QrLoginPageTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.page = QrLoginPage()
        await self.page.start()
        self.addCleanup(self.page.close)
        self.host, self.secret = self.page.browser_url.split("/")[2:4]

    async def get(self, path, host=None, method="GET"):
        reader, writer = await asyncio.open_connection(*self.host.split(":"))
        writer.write(f"{method} {path} HTTP/1.1\r\nHost: {host or self.host}\r\n\r\n".encode())
        response = await reader.read()
        writer.close()
        head, _, body = response.partition(b"\r\n\r\n")
        return int(head.split()[1]), body.decode()

    async def test_status(self):
        self.page.show_code("https://s.team/q/1/1")
        status, body = await self.get(f"/{self.secret}/status")
        self.assertEqual((200, "waiting"), (status, json.loads(body)["state"]))
        self.assertTrue(json.loads(body)["code"].startswith("<svg"))
        self.page.show_approved()
        self.assertEqual("", json.loads((await self.get(f"/{self.secret}/status"))[1])["code"])

    async def test_pages(self):
        for name in ("browser", "window"):
            self.assertIn(f'class="{name}"', (await self.get(f"/{self.secret}/{name}"))[1])

    async def test_refuses_strangers(self):
        self.assertEqual(404, (await self.get("/"))[0])
        self.assertEqual(404, (await self.get("/guess/status"))[0])
        self.assertEqual(404, (await self.get(f"/{self.secret}/status", host="evil.example"))[0])
        self.assertEqual(404, (await self.get(f"/{self.secret}/status", method="POST"))[0])
        self.assertEqual(404, (await self.get(f"/{self.secret}/../page.html"))[0])


class GamesCacheTest(unittest.IsolatedAsyncioTestCase):
    async def test_reads_cache_of_original_plugin(self):
        legacy = json.dumps({"version": "1.0.0", "licenses": json.dumps({
            "licenses": [{"package_id": "10", "shared": False, "app_ids": ["100"]}],
            "apps": {"100": {"appid": "100", "title": "Half-Life", "type": "game", "parent": None}}})})
        cache = GamesCache()
        cache.loads(legacy)
        self.assertEqual(["Half-Life"], [app.title for app in cache.get_owned_games()])
        self.assertEqual(1, len(cache.start_packages_import([steam_license(10)])))

    async def test_damaged_cache_is_ignored(self):
        for damaged in ("", "[]", "{", '{"version": "2.0.0"}', '{"version": "2.0.0", "licenses": [[1]], "apps": []}'):
            cache = GamesCache()
            cache.loads(damaged)
            self.assertEqual([], cache.get_owned_games())


class PluginTest(unittest.IsolatedAsyncioTestCase):
    async def test_cache_is_not_pushed_every_second(self):
        steam = plugin.SteamPlugin(mock.Mock(), mock.Mock(), "token")
        steam.handshake_complete()
        steam.push_cache = mock.Mock()
        for _ in range(5):
            steam._persistent_storage_state.modified = True
            await asyncio.sleep(0)
            steam.tick()
            await asyncio.sleep(0)
        self.assertEqual(1, steam.push_cache.call_count)
        await steam.shutdown()
        self.assertEqual(2, steam.push_cache.call_count)

    async def test_shutdown_before_handshake(self):
        await plugin.SteamPlugin(mock.Mock(), mock.Mock(), "token").shutdown()

    async def test_all_features_are_still_offered(self):
        steam = plugin.SteamPlugin(mock.Mock(), mock.Mock(), "token")
        self.assertEqual({
            "ImportOwnedGames", "ImportAchievements", "ImportGameTime", "ImportFriends", "ImportGameLibrarySettings",
            "ImportUserPresence", "ImportSubscriptions", "ImportSubscriptionGames", "ImportInstalledGames",
            "ImportLocalSize", "LaunchGame", "InstallGame", "UninstallGame", "ShutdownPlatformClient",
        }, {feature.value for feature in steam.features})
        await steam.shutdown()


class LocalSizeTest(unittest.TestCase):
    def test_sizes(self):
        with tempfile.TemporaryDirectory() as folder:
            def manifest(app_id, flags, text='"AppState" {{\n"StateFlags" "{}"\n"SizeOnDisk" "50"\n"BytesDownloaded" "20"\n}}'):
                pathlib.Path(folder, f"appmanifest_{app_id}.acf").write_text(text.format(flags))
            manifest(1, 4)
            manifest(2, 1026)
            manifest(3, 4, "broken")
            with mock.patch.object(client, "get_library_folders", return_value=[folder]):
                self.assertEqual({"1": 50, "2": 20, "3": None}, client.get_local_sizes())


class LocalGamesTest(unittest.TestCase):
    def test_games_of_two_libraries(self):
        folder = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        libraries = (folder / "steam", folder / "extra")
        for library, app_ids in zip(libraries, ((10, 12230, 30), (10, 40))):
            (library / "steamapps").mkdir(parents=True)
            for app_id in app_ids:
                (library / "steamapps" / f"appmanifest_{app_id}.acf").write_text("")
        config = libraries[0] / "steamapps" / "libraryfolders.vdf"
        config.write_text('"libraryfolders"\n{\n"1"\n{\n"path" "%s"\n}\n}' % libraries[1].as_posix())
        self.enterContext(mock.patch.object(client.platform, "system", return_value="Windows"))
        winreg = self.enterContext(mock.patch.object(client, "winreg", mock.MagicMock()))
        winreg.QueryValueEx.return_value = [str(libraries[0])]
        self.enterContext(mock.patch.object(client, "registry_apps_as_dict", return_value={
            "10": {"Installed": 1, "Running": 1}, "12100": {"installed": 0}, "12230": {"installed": 1},
            "40": {"Installed": 0}, "99": {"Installed": 1}}))

        installed, running = client.LocalGameState.Installed, client.LocalGameState.Running
        self.assertEqual({"10": installed | running, "12100": installed, "40": client.LocalGameState.None_},
                         {game.game_id: game.local_game_state for game in client.local_games_list()})
        config.write_text("{ broken")
        self.assertEqual({"10", "12100"}, {game.game_id for game in client.local_games_list()})
        winreg.OpenKey.side_effect = OSError  # Steam isn't installed
        self.assertEqual([], client.local_games_list())

    @unittest.skipIf(sys.platform == "win32", "Windows has the registry instead")
    def test_games_on_macos(self):
        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict("os.environ", {"HOME": str(home)}))
        self.enterContext(mock.patch.object(client.platform, "system", return_value="Darwin"))
        with self.assertNoLogs(client.logger, "ERROR"):
            self.assertFalse(plugin.get_steam_registry_monitor().is_updated())  # Steam isn't installed

        folder = home / "Library" / "Application Support" / "Steam" / "steamapps"
        folder.mkdir(parents=True)
        (folder / "libraryfolders.vdf").write_text('"libraryfolders"\n{\n}')

        def set_game(app_id, flags):
            (folder / f"appmanifest_{app_id}.acf").write_text('"AppState"\n{\n"StateFlags" "%d"\n}' % flags)

        set_game(10, 4)
        set_game(12230, 4)
        monitor = plugin.get_steam_registry_monitor()
        self.assertFalse(monitor.is_updated())
        installed, running = client.LocalGameState.Installed, client.LocalGameState.Running
        states = lambda: {game.game_id: game.local_game_state for game in client.local_games_list()}
        self.assertEqual({"10": installed, "12100": installed}, states())
        set_game(10, 4 | 64)
        self.assertTrue(monitor.is_updated())
        self.assertEqual({"10": installed | running, "12100": installed}, states())
        (folder / "appmanifest_12230.acf").unlink()
        self.assertTrue(monitor.is_updated())
        self.assertFalse(monitor.is_updated())

    @unittest.skipUnless(sys.platform == "win32", "needs Windows")
    def test_reads_the_real_registry(self):
        self.assertIsInstance(client.registry_apps_as_dict(), dict)
        self.assertFalse(plugin.is_uri_handler_installed("no-such-protocol"))
        plugin.get_steam_registry_monitor().close()
        with mock.patch.object(machine_id.logger, "warning") as failed:
            self.assertEqual(32, len(machine_id.machine_id()))
        failed.assert_not_called()


class PresenceTest(unittest.IsolatedAsyncioTestCase):
    async def test_status_is_translated(self):
        def tokens(**values):
            return {5: types.SimpleNamespace(tokens=[
                types.SimpleNamespace(name="#" + name, value=value) for name, value in values.items()])}

        async def status(translations):
            info = ProtoUserInfo(game_id=5, rich_presence={"steam_display": "#Status", "map": "#Map_A"})
            return (await presence.presence_from_user_info(info, translations)).in_game_status

        self.assertEqual("Playing Old Town", await status(tokens(Status="Playing %map%", Map_A="Old Town")))
        self.assertIsNone(await status(tokens(Status="again #Status")))  # never ends
        self.assertIsNone(await status({}))


class HttpClientTest(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, response):
        async def serve(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(response)
            await writer.drain()
            writer.close()
        async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with mock.patch.dict("os.environ", {"no_proxy": "127.0.0.1"}):
                return await HttpClient(None).get_json(f"http://127.0.0.1:{port}/")

    async def test_responses(self):
        self.assertEqual({"a": 1}, await self.fetch(b'HTTP/1.0 200 OK\r\n\r\n{"a": 1}'))
        with self.assertRaises(BackendNotAvailable):
            await self.fetch(b"HTTP/1.0 503 Busy\r\n\r\n")
        with self.assertRaises(NetworkError):
            await self.fetch(b"")


class WebSocketListTest(unittest.IsolatedAsyncioTestCase):
    async def test_failed_servers_are_avoided_but_never_all(self):
        http_client = mock.Mock(get_servers=mock.AsyncMock(return_value=["one.example:443", "two.example:443", "one.example:27018"]))
        servers = WebSocketList(http_client)

        async def hosts():
            return [url.split("/")[2] async for url in servers.get(0)]

        servers.add_server_to_ignored("wss://one.example:443/cmsocket/", 300)
        self.assertEqual(["two.example:443"], await hosts())
        servers.add_server_to_ignored("wss://two.example:443/cmsocket/", 300)
        self.assertEqual(3, len(await hosts()))


class LogPrivacyTest(unittest.IsolatedAsyncioTestCase):
    async def test_messages_are_logged_without_personal_data(self):
        lines, writer = [], mock.Mock()
        connection = jsonrpc.Connection(mock.Mock(), writer)

        def log(*args):
            template, *values = args
            lines.append(template % tuple(values))

        with mock.patch.object(jsonrpc, "logger", mock.Mock(info=log)):
            friend = {"user_id": "76561190000000001", "user_name": "Alyx"}
            connection._send_response("1", {"friend_info_list": [friend]})
            connection._send_response("2", friend)
            connection.send_notification("user_presence_updated", {"user_id": 76561190000000001, "presence": "Alyx"})
            connection.send_notification("game_time_updated", {"game_id": "400", "x": None})
            connection._log_request(jsonrpc.Request("start", {"user_id_list": ["76561190000000001"]}, "3"), False)
        text = "\n".join(lines)
        self.assertEqual(5, len(lines))
        self.assertNotIn("Alyx", text)
        self.assertNotIn("7656119", text)
        self.assertIn("<1 items>", text)
        self.assertIn("'game_id': '400'", text)
        self.assertIn(b"Alyx", writer.write.call_args_list[0].args[0])  # Galaxy still gets everything


class SettingsTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict("os.environ", {"LOCALAPPDATA": folder}))
        self.path = settings.settings_path()

    def test_creates_file_with_defaults(self):
        self.assertEqual(settings.Settings(import_demos=False), settings.load_settings())
        text = self.path.read_text()
        self.path.write_text(text.replace("import_demos = no", "import_demos = yes"), encoding="utf-8-sig")
        self.assertTrue(settings.load_settings().import_demos)
        self.assertIn("yes", self.path.read_text())

    def test_damaged_file_means_defaults(self):
        self.path.parent.mkdir(parents=True)
        for text in ("", "nonsense", "[steam]\nimport_demos = maybe", "[other]\nx = 1", "import_demos = yes"):
            self.path.write_text(text)
            self.assertEqual(settings.Settings(), settings.load_settings())
        self.path.write_bytes(b"\xff\xfe\x00")
        self.assertEqual(settings.Settings(), settings.load_settings())

    def test_saving_keeps_the_rest_of_the_file(self):
        settings.load_settings()
        self.path.write_text("; my note é\n[steam]\nother = 5\nImport_Demos: no\n", encoding="utf-8-sig")
        self.assertTrue(settings.save_import_demos(settings.Settings(import_demos=True)))
        self.assertEqual("; my note é\n[steam]\nother = 5\nimport_demos = yes\n", self.path.read_text(encoding="utf-8"))
        self.assertTrue(settings.load_settings().import_demos)

    def test_saving_repairs_missing_or_damaged_file(self):
        for damaged in (None, b"nonsense", b"\xff\xfe\x00", b"[other]\nimport_demos = no\n"):
            if damaged is not None:
                self.path.write_bytes(damaged)
            self.assertTrue(settings.save_import_demos(settings.Settings(import_demos=True)))
            self.assertTrue(settings.load_settings().import_demos)
            self.assertIn("; Also import demos", self.path.read_text())

    def test_repairing_keeps_notifications_off(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("nonsense")
        settings.save_import_demos(settings.Settings(import_demos=True, notifications=False))
        self.assertEqual(settings.Settings(import_demos=True, notifications=False), settings.load_settings())

    def test_unusable_location(self):
        with mock.patch.dict("os.environ", {"LOCALAPPDATA": __file__}):
            self.assertFalse(settings.save_import_demos(settings.Settings()))
        with mock.patch.dict("os.environ", {"LOCALAPPDATA": __file__}):
            self.assertEqual(settings.Settings(), settings.load_settings())


class StatusTest(unittest.TestCase):
    def test_texts(self):
        skipped = {"beta": 1, "config": 9, "demo": 24, "dlc": 1, "music": 25, "tool": 23, "unknown": 8, "video": 2}
        self.assertEqual("Imported 629 of 722 items. Ignored 24 demos, 1 playtest, 25 soundtracks, 2 videos, "
                         "23 tools and 18 others.", status.import_text(629, skipped))
        self.assertEqual("Imported 1 of 1 item.", status.import_text(1, {}))
        self.assertEqual("Found 1 game to import. Ignoring 1 demo.", status.found_text(1, {"demo": 1}))

    def test_durations(self):
        for seconds, text in ((0.2, "1 second"), (45, "45 seconds"), (200, "3 minutes"), (3600, "1 hour"),
                              (3 * 3600 + 61, "3 hours and 1 minute")):
            self.assertEqual(text, status.duration_text(seconds))

    def test_file_is_kept_short_and_errors_are_harmless(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        with mock.patch.dict("os.environ", {"LOCALAPPDATA": folder}):
            path = status.status_path()
            path.parent.mkdir(parents=True)
            path.write_text("old\n" * 2000)
            status.StatusReporter().started("1")
            lines = path.read_text().splitlines()
            self.assertLess(len(lines), 510)
            self.assertRegex(lines[-1], r"^\d\d:\d\d:\d\d Steam plugin 1 started$")
        with mock.patch.dict("os.environ", {"LOCALAPPDATA": __file__}):
            status.StatusReporter().started("1")


class PluginUpdaterTest(unittest.TestCase):
    def test_notifier_code_can_be_inserted(self):
        """melcom's Plugin Updater inserts code for the Steam Achievement Notifier at these places."""
        source = pathlib.Path(plugin.__file__).read_text(encoding="utf-8")
        for anchor in ("logger = logging.getLogger(__name__)", "    async def _update_local_games(self):",
                       "        for game in notify_list:"):
            self.assertEqual(1, source.count(anchor), anchor)
        for name in ("is_windows", "os", "subprocess", "logger", "LocalGameState"):  # used by the inserted code
            self.assertTrue(hasattr(plugin, name), name)
        manifest = json.loads(pathlib.Path(plugin.__file__).with_name("manifest.json").read_text())
        self.assertEqual("melcom-creations/galaxy-integration-steam", manifest["external_updater"]["repo"])


class NotificationTest(unittest.TestCase):
    def test_xml(self):
        self.assertEqual(
            '<toast><visual><binding template="ToastGeneric"><text>Signed in.</text><text>Imported &lt;2&gt; &amp; 3. Bye.'
            '</text></binding></visual><audio silent="true"/></toast>',
            windows_notification.to_xml("Signed in. Imported <2> & 3. Bye.", False))
        self.assertNotIn("audio", windows_notification.to_xml("Lost.", True))

    @unittest.skipUnless(sys.platform == "win32", "needs Windows")
    def test_arrives_in_the_notification_centre(self):
        toasts = windows_notification.Toasts()
        manager = toasts.factory(
            "Windows.UI.Notifications.ToastNotificationManager", "7ab93c52-0e48-4750-ba9d-1a4113981847")
        history = toasts.query(toasts.get(manager, 6), "3bc3d253-2f31-4092-9129-8ad5abf067da")

        def arrived():
            size = ctypes.c_uint32()
            toasts.call(toasts.get(history, 7, windows_notification.APP_ID), 7, ctypes.byref(size))
            return size.value

        before = arrived()
        notifier = windows_notification.WindowsNotifier()
        with mock.patch.object(windows_notification.logger, "exception") as failed:
            notifier.show("Steam connection lost. Retrying about every 20 seconds.", True)
            notifier.show("Steam connection restored after 3 minutes – é & <b>.")
            notifier.close()
        failed.assert_not_called()
        deadline = time.monotonic() + 10
        while arrived() < before + 2 and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(before + 2, arrived())


class CredentialStorageTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "DPAPI is part of Windows")
    def test_dpapi(self):
        credentials = {"refresh_token": "secret-token", "persona_name": "Gördon"}
        stored = secure_credential_storage.encrypt_credentials(credentials)
        self.assertNotIn("secret-token", json.dumps(stored))
        self.assertEqual(credentials, secure_credential_storage.decrypt_credentials(json.loads(json.dumps(stored))))
        stored["data"] = stored["data"][:-8] + "AAAAAAA="
        with self.assertRaises(secure_credential_storage.CredentialStorageError):
            secure_credential_storage.decrypt_credentials(stored)

    @unittest.skipUnless(sys.platform == "darwin", "the Keychain is part of macOS")
    def test_keychain(self):
        account = "test-of-steam-plugin"
        self.addCleanup(subprocess.run, [
            "security", "delete-generic-password", "-s", secure_credential_storage._KEYCHAIN_SERVICE.decode(),
            "-a", account], capture_output=True)
        for token in ("secret-token", "a-longer-secret-token", "short"):  # saved, then replaced
            credentials = {"steam_id": account, "refresh_token": token, "persona_name": "Gördon"}
            stored = secure_credential_storage.encrypt_credentials(credentials)
            self.assertNotIn(token, json.dumps(stored))
            self.assertEqual(credentials, secure_credential_storage.decrypt_credentials(stored))
        with self.assertRaises(secure_credential_storage.CredentialStorageError):
            secure_credential_storage.decrypt_credentials({**stored, "data": "somebody-else"})

    def test_login_of_original_plugin_is_refused(self):
        with self.assertRaises(secure_credential_storage.CredentialStorageError):
            secure_credential_storage.decrypt_credentials({"_format_version": "v3_encrypted"})


class DependenciesTest(unittest.TestCase):
    def test_removed_libraries_are_not_imported(self):
        removed = ("aiohttp", "yarl", "rsa", "cryptography", "dataclasses_json", "marshmallow", "websockets.legacy")
        self.assertEqual([], [name for name in removed if name in sys.modules])
        self.assertTrue((SRC / "modules" / "steam_network").is_dir())


if __name__ == "__main__":
    unittest.main()
