"""Firstboot recovery-address behavior without a running Nextcloud instance."""

import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch


HOOK = Path(__file__).resolve().parents[1] / "overlay/usr/lib/inithooks/bin/nextcloud.py"


class RecoveryEmailTests(unittest.TestCase):
    def setUp(self):
        package = ModuleType("libinithooks")
        dialog = ModuleType("libinithooks.dialog_wrapper")
        dialog.Dialog = MagicMock()
        dialog.EMAIL_RE = re.compile(r"(?:^|\s).*\S@\S+(?:\s|$)", re.IGNORECASE)
        logging = ModuleType("libinithooks.inithooks_log")
        logging.InitLog = MagicMock()
        cache = ModuleType("libinithooks.inithooks_cache")
        cache.write = MagicMock()
        cache.read = MagicMock(return_value="")
        package.inithooks_cache = cache
        modules = {
            "libinithooks": package,
            "libinithooks.dialog_wrapper": dialog,
            "libinithooks.inithooks_log": logging,
            "libinithooks.inithooks_cache": cache,
        }
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location("nextcloud_firstboot", HOOK)
            self.hook = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.hook)
        self.cache = cache
        self.dialog = dialog.Dialog.return_value
        self.dialog.get_email.return_value = "Owner@Example.org"
        self.dialog.get_input.return_value = "cloud.example.org"
        self.dialog.get_password.return_value = "new-password"
        self.email = ""
        self.cli_url = "http://localhost"
        self.events = []
        self.calls = []

    def run_command(self, args, **kwargs):
        self.calls.append(args)
        if args[1:3] == ["config:system:get", "overwrite.cli.url"]:
            return SimpleNamespace(stdout=self.cli_url + "\n")
        if args[1:3] == ["config:system:set", "overwrite.cli.url"]:
            self.cli_url = args[3].removeprefix("--value=")
        if "user:info" in args:
            return SimpleNamespace(stdout=json.dumps({"email": self.email}))
        if "user:setting" in args:
            # Official 34.0.5 Setting.php declares a positional value
            # argument. Reject invented options rather than accepting any
            # subprocess invocation as a successful backend write.
            self.assertEqual(args[:5], ["/usr/local/bin/turnkey-occ", "user:setting", "admin", "settings", "email"])
            self.assertEqual(len(args), 6)
            self.assertFalse(args[-1].startswith("-"))
            self.events.append("email")
            self.email = args[-1]
        return SimpleNamespace(stdout="", returncode=0)

    def password(self, value):
        self.events.append("password")
        return (self.hook.SUCCESS, "", [])

    def run_main(self, args, stdin=""):
        with (
            patch.object(sys, "argv", [str(HOOK), *args]),
            patch.object(sys, "stdin", io.StringIO(stdin)),
            patch.object(sys, "stderr", io.StringIO()) as errors,
            patch.object(self.hook.subprocess, "run", side_effect=self.run_command),
            patch.object(self.hook.os.path, "exists", return_value=False),
            patch.object(self.hook.os, "chown"),
            patch.object(self.hook.os, "chmod"),
            patch.object(self.hook, "remove_legacy_read_only_config"),
            patch.object(self.hook, "set_password", side_effect=self.password),
        ):
            with self.assertRaises(SystemExit) as raised:
                self.hook.main()
        return raised.exception.code, errors.getvalue()

    def test_normal_setup_prompts_and_applies_after_password(self):
        code, _ = self.run_main([])
        self.assertEqual(code, 0)
        self.dialog.get_email.assert_called_once()
        self.assertEqual(self.events, ["password", "email"])
        self.assertEqual(self.email, "owner@example.org")
        self.cache.write.assert_any_call("APP_EMAIL", "owner@example.org")

    def test_headless_fallback_prompts_for_actual_recovery_owner(self):
        self.email = "admin@example.com"
        code, _ = self.run_main([])
        self.assertEqual(code, 0)
        self.dialog.get_email.assert_called_once()
        self.assertEqual(self.email, "owner@example.org")
        self.assertEqual(self.events, ["password", "email"])
        self.cache.write.assert_any_call("APP_EMAIL", "owner@example.org")

    def test_default_cli_url_uses_selected_https_domain(self):
        self.email = "owner@example.org"
        code, _ = self.run_main(["--pass=new-password", "--domain=cloud.example.org:8443"])
        self.assertEqual(code, 0)
        self.assertEqual(self.cli_url, "https://cloud.example.org:8443")
        self.cache.write.assert_any_call(self.hook.CLI_URL_CACHE, self.cli_url)

    def test_generated_cli_url_tracks_reconfiguration(self):
        self.email = "owner@example.org"
        self.cli_url = "https://old.example.org"
        self.cache.read.return_value = self.cli_url
        code, _ = self.run_main(["--pass=new-password", "--domain=new.example.org"])
        self.assertEqual(code, 0)
        self.assertEqual(self.cli_url, "https://new.example.org")

    def test_custom_cli_url_is_preserved(self):
        self.email = "owner@example.org"
        self.cli_url = "https://public.example.org/nextcloud"
        self.cache.read.return_value = "https://old.example.org"
        code, _ = self.run_main(["--pass=new-password", "--domain=new.example.org"])
        self.assertEqual(code, 0)
        self.assertEqual(self.cli_url, "https://public.example.org/nextcloud")
        self.assertNotIn(self.hook.CLI_URL_CACHE, [call.args[0] for call in self.cache.write.call_args_list])

    def test_unattended_fallback_requires_explicit_owner(self):
        self.email = "admin@example.com"
        code, error = self.run_main(["--pass=new-password", "--domain=DEFAULT"])
        self.assertEqual(code, 1)
        self.assertIn("APP_EMAIL/--email is required", error)
        self.assertEqual(self.email, "admin@example.com")
        self.assertFalse(self.events)
        self.cache.write.assert_not_called()
        self.hook.Dialog.assert_not_called()

    def test_explicit_email_keeps_preseed_contract_even_for_fallback_address(self):
        self.email = "existing@example.org"
        code, _ = self.run_main([
            "--pass=new-password", "--domain=DEFAULT", "--email=admin@example.com",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(self.email, "admin@example.com")
        self.assertEqual(self.events, ["password", "email"])
        self.hook.Dialog.assert_not_called()

    def test_new_preseed_applies_normalized_email_and_default_domain(self):
        code, _ = self.run_main(
            ["--pass-stdin", "--domain=DEFAULT", "--email= Owner@Example.org "],
            stdin="new-password\n",
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.events, ["password", "email"])
        self.cache.write.assert_any_call("APP_DOMAIN", self.hook.DEFAULT_DOMAIN)
        self.cache.write.assert_any_call("APP_EMAIL", "owner@example.org")
        self.hook.Dialog.assert_not_called()

    def test_legacy_complete_preseed_fails_before_mutations_or_prompts(self):
        for domain in ("DEFAULT", "cloud.example.org"):
            with self.subTest(domain=domain):
                code, error = self.run_main(["--pass-stdin", f"--domain={domain}"], "new-password\n")
                self.assertEqual(code, 1)
                self.assertIn("APP_EMAIL/--email is required", error)
        self.assertFalse(self.events)
        self.cache.write.assert_not_called()
        self.assertTrue(all("user:info" in args or args == ["/usr/local/sbin/turnkey-nextcloud-config-permissions"] for args in self.calls))
        self.hook.Dialog.assert_not_called()

    def test_omitted_email_preserves_actual_user_setting(self):
        self.email = "existing@example.org"
        code, _ = self.run_main(["--pass=new-password", "--domain=DEFAULT"])
        self.assertEqual(code, 0)
        self.assertEqual(self.email, "existing@example.org")
        self.assertEqual(self.events, ["password"])
        self.assertNotIn("APP_EMAIL", [call.args[0] for call in self.cache.write.call_args_list])
        self.hook.Dialog.assert_not_called()

    def test_explicit_change_replaces_existing_address(self):
        self.email = "existing@example.org"
        code, _ = self.run_main(["--pass=new-password", "--domain=DEFAULT", "--email=new@example.org"])
        self.assertEqual(code, 0)
        self.assertEqual(self.email, "new@example.org")
        self.assertEqual(self.events, ["password", "email"])

    def test_invalid_preseed_fails_before_mutations(self):
        code, error = self.run_main(["--pass=new-password", "--domain=DEFAULT", "--email=DEFAULT"])
        self.assertEqual(code, 1)
        self.assertIn("email is not valid", error)
        self.assertFalse(self.calls)
        self.cache.write.assert_not_called()

    def test_legacy_permission_migration_precedes_service_user_inspection(self):
        self.email = "existing@example.org"
        code, _ = self.run_main(["--pass=new-password", "--domain=DEFAULT"])
        self.assertEqual(code, 0)
        self.assertEqual(self.calls[0], ["/usr/local/sbin/turnkey-nextcloud-config-permissions"])
        self.assertIn("user:info", self.calls[1])

    def test_failed_password_does_not_change_email(self):
        self.password = MagicMock(return_value=(self.hook.ERR_UNKNOWN, "failure", []))
        code, _ = self.run_main(["--pass=new-password", "--domain=DEFAULT", "--email=owner@example.org"])
        self.assertEqual(code, 1)
        self.assertFalse(any("user:setting" in args for args in self.calls))
        self.assertNotIn("APP_EMAIL", [call.args[0] for call in self.cache.write.call_args_list])

    def test_mismatched_readback_is_not_cached(self):
        with patch.object(self.hook.subprocess, "run", return_value=SimpleNamespace(stdout='{"email":"other@example.org"}')):
            with self.assertRaisesRegex(RuntimeError, "verification failed"):
                self.hook.set_admin_email("owner@example.org")
        self.cache.write.assert_not_called()

    def test_failed_backend_write_is_not_cached(self):
        with patch.object(self.hook.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "occ")):
            with self.assertRaises(subprocess.CalledProcessError):
                self.hook.set_admin_email("owner@example.org")
        self.cache.write.assert_not_called()

    def test_only_exact_legacy_policy_is_removed(self):
        for content, removed in [
            (self.hook.LEGACY_READ_ONLY_CONFIG, True),
            (self.hook.LEGACY_READ_ONLY_CONFIG + "// owner policy\n", False),
            (self.hook.LEGACY_READ_ONLY_CONFIG.replace("\n", "\r\n"), False),
        ]:
            with self.subTest(removed=removed), tempfile.TemporaryDirectory() as directory:
                active = Path(directory) / "active.php"
                parked = Path(directory) / "parked.php"
                active.write_text(content)
                parked.write_text(content)
                with (
                    patch.object(self.hook, "LEGACY_READ_ONLY_CONF", str(active)),
                    patch.object(self.hook, "LEGACY_READ_ONLY_DISABLED", str(parked)),
                ):
                    self.hook.remove_legacy_read_only_config()
                self.assertEqual(active.exists(), not removed)
                self.assertEqual(parked.exists(), not removed)
                if not removed:
                    self.assertEqual(active.read_bytes(), content.encode())
                    self.assertEqual(parked.read_bytes(), content.encode())

    def test_updater_removes_only_exact_legacy_policy(self):
        updater = HOOK.parents[3] / "local/sbin/turnkey-nextcloud-update"
        for content, removed in [
            (self.hook.LEGACY_READ_ONLY_CONFIG, True),
            (self.hook.LEGACY_READ_ONLY_CONFIG + "// owner policy\n", False),
        ]:
            with self.subTest(removed=removed), tempfile.TemporaryDirectory() as directory:
                config = Path(directory) / "config"
                config.mkdir()
                active = config / "turnkey-read-only.config.php"
                parked = Path(directory) / "parked.php"
                active.write_text(content)
                parked.write_text(content)
                subprocess.run(
                    ["bash", "-c", 'source "$1"; WEBROOT="$2"; LEGACY_READ_ONLY_DISABLED="$3"; remove_legacy_read_only_config',
                     "test", str(updater), directory, str(parked)], check=True,
                )
                self.assertEqual(active.exists(), not removed)
                self.assertEqual(parked.exists(), not removed)


if __name__ == "__main__":
    unittest.main()
