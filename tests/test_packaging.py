"""Settings, the data directory, start-up checks and what ships with the image."""
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import debugarr.__main__ as entry
import debugarr.store
from test_bug_board import BoardSetup

ROOT = Path(__file__).resolve().parent.parent
# Settings the code accepts that the documentation leaves out: another name
# for HTTP_PORT, and two switches that are rarely needed.
UNDOCUMENTED = {"SEERR_WEBHOOK_PORT", "DISCORD_CLIENT_ID", "PLEX_VERIFY_TLS"}


class DataDirTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        patch = mock.patch.dict(os.environ, {"DATA_DIR": str(self.folder)})
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_data_directory_comes_from_the_setting_when_it_is_read(self):
        self.assertEqual(debugarr.store.data_dir(), self.folder)
        with mock.patch.dict(os.environ, {"DATA_DIR": ""}):
            self.assertEqual(debugarr.store.data_dir(), Path("data"))

    def test_a_database_with_the_other_spelling_keeps_being_used(self):
        self.assertEqual(debugarr.store.db_path().name, "debugarr.db")
        (self.folder / "debuggarr.db").write_bytes(b"")
        self.assertEqual(debugarr.store.db_path().name, "debuggarr.db")


class EntryTests(unittest.TestCase):
    def test_a_named_settings_file_must_exist(self):
        with self.assertRaises(SystemExit):
            entry.load_settings(Path("/nonexistent/debugarr.env"))

    def test_settings_come_from_the_first_file_that_exists(self):
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder) / "a.env", Path(folder) / "b.env"
            second.write_text('EXAMPLE_SETTING="from the file"\n')
            with mock.patch.object(entry, "ENV_FILES", (first, second)), mock.patch.dict(os.environ, {}):
                self.assertEqual(entry.load_settings(None), second)
                self.assertEqual(os.environ["EXAMPLE_SETTING"], "from the file")
            with mock.patch.object(entry, "ENV_FILES", (first,)):
                self.assertIsNone(entry.load_settings(None))

    def test_the_health_check_fails_when_nothing_answers(self):
        with mock.patch.dict(os.environ, {"HTTP_PORT": "1", "HTTP_HOST": "0.0.0.0"}):
            self.assertEqual(entry.healthcheck(), 1)

    def test_the_health_check_asks_the_configured_port(self):
        asked = []

        class Answer:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch.dict(os.environ, {"HTTP_PORT": "9001", "HTTP_HOST": "0.0.0.0"}), \
                mock.patch("urllib.request.urlopen", side_effect=lambda url, timeout: asked.append(url) or Answer()):
            self.assertEqual(entry.healthcheck(), 0)
        self.assertEqual(asked, ["http://127.0.0.1:9001/health"])

    def test_root_hands_over_the_data_and_becomes_the_configured_user(self):
        calls = []
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "bundles").mkdir()
            (Path(folder) / "bundles" / "plex.log").write_text("x")
            patches = [
                mock.patch.dict(os.environ, {"DATA_DIR": folder, "PUID": "1234", "PGID": "5678"}),
                mock.patch.object(os, "geteuid", return_value=0),
                mock.patch.object(os, "chown", side_effect=lambda path, uid, gid, follow_symlinks=True:
                                  calls.append(("chown", os.path.basename(str(path)), uid, gid))),
                mock.patch.object(os, "setgroups", side_effect=lambda groups: calls.append(("setgroups", groups))),
                mock.patch.object(os, "setgid", side_effect=lambda gid: calls.append(("setgid", gid))),
                mock.patch.object(os, "setuid", side_effect=lambda uid: calls.append(("setuid", uid))),
                mock.patch.object(entry, "DOCKER_SOCKET", Path(folder) / "no-socket"),
            ]
            for patch in patches:
                patch.start()
                self.addCleanup(patch.stop)
            entry.drop_privileges()
        owned = {name for kind, name, *_ in calls if kind == "chown"}
        self.assertTrue({"bundles", "plex.log"} <= owned)
        self.assertTrue(all(call[2:] == (1234, 5678) for call in calls if call[0] == "chown"))
        self.assertEqual(calls[-3:], [("setgroups", [5678]), ("setgid", 5678), ("setuid", 1234)])

    def test_puid_zero_and_a_normal_user_change_nothing(self):
        for euid, puid in ((0, "0"), (1000, "1000")):
            with mock.patch.dict(os.environ, {"PUID": puid}), mock.patch.object(os, "geteuid", return_value=euid), \
                    mock.patch.object(os, "setuid") as setuid, mock.patch.object(os, "chown") as chown:
                entry.drop_privileges()
            setuid.assert_not_called()
            chown.assert_not_called()


class StartupTests(BoardSetup):
    async def test_the_start_up_report_names_what_is_on_and_what_is_missing(self):
        granted = {"view_channel": True, "send_messages": True, "embed_links": False,
                   "read_message_history": True, "manage_messages": True, "pin_messages": False}
        self.channel.guild.me = object()
        self.channel.permissions_for = lambda member: SimpleNamespace(**granted)
        bot = self.make_bot(API_SECRET="", SEERR_WEBHOOK_SECRET="")
        bot.is_ready = lambda: True
        bot.get_guild = lambda ident: SimpleNamespace(id=ident)
        report = "\n".join(bot.startup_report())
        self.assertIn("missing in #bug-reports: Embed Links, Pin Messages", report)
        self.assertIn("the HTTP API is off", report)
        self.assertIn("the Seerr webhook is off", report)
        self.assertIn("reporter_updates", report)


class ShippedFilesTests(unittest.TestCase):
    def test_every_dependency_is_pinned(self):
        lines = [line for line in (ROOT / "requirements.txt").read_text().splitlines() if line.strip()]
        self.assertTrue(lines)
        for line in lines:
            self.assertRegex(line, r"^[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+$")

    def test_every_setting_the_code_reads_is_documented(self):
        code = "\n".join(path.read_text() for path in (ROOT / "debugarr").glob("*.py"))
        settings = set(re.findall(r'os\.(?:getenv|environ\.get)\(\s*"([A-Z][A-Z0-9_]+)"', code)) - UNDOCUMENTED
        example = (ROOT / ".env.example").read_text()
        readme = (ROOT / "README.md").read_text()
        for name in sorted(settings):
            self.assertIn(name, example, f"{name} is missing from .env.example")
            self.assertIn(f"`{name}`", readme, f"{name} is missing from the README")

    def test_the_example_settings_file_holds_no_values_for_secrets(self):
        for line in (ROOT / ".env.example").read_text().splitlines():
            name, _, value = line.lstrip("#").partition("=")
            if re.search(r"TOKEN|SECRET|API_KEY$", name.strip()):
                self.assertEqual(value.strip(), "", line)


if __name__ == "__main__":
    unittest.main()
