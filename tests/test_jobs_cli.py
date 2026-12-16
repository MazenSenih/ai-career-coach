"""CLI contracts: secret-free JSON, opt-in setup, and dependency-free offline use."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from scraper import jobs
from scraper.job_workflow import Batch
from scraper.provider_config import ConfigError, Limits


class CliTests(unittest.TestCase):
    def invoke(self, argv):
        output = io.StringIO()
        with redirect_stdout(output):
            code = jobs.main(argv)
        return code, json.loads(output.getvalue())

    def settings(self):
        return {"enabled": False, "limits": Limits().to_dict()}

    def test_status_never_accesses_or_prints_credentials(self):
        with patch.object(jobs, "load_settings", return_value=self.settings()), \
                patch.object(jobs, "get_token") as token, \
                patch.dict(os.environ, {"APIFY_TOKEN": "secret-sentinel"}):
            code, response = self.invoke(["status"])
        self.assertEqual(code, 0)
        self.assertTrue(response["environment_override_present"])
        self.assertNotIn("secret-sentinel", json.dumps(response))
        token.assert_not_called()

    def test_private_native_setup_saves_validated_limits_and_never_echoes_key(self):
        with patch.object(jobs, "load_settings", return_value=self.settings()), \
                patch.object(jobs.sys.stdin, "isatty", return_value=True), \
                patch.object(jobs.getpass, "getpass", return_value="secret-sentinel"), \
                patch.object(jobs, "set_token") as store, \
                patch.object(jobs, "save_settings") as save:
            code, response = self.invoke(["configure", "--max-results", "12", "--max-charge-usd", "0.5"])
        self.assertEqual(code, 0)
        store.assert_called_once_with("secret-sentinel")
        self.assertEqual(save.call_args.args[1].max_results, 12)
        self.assertNotIn("secret-sentinel", json.dumps(response))

    def test_agent_or_piped_input_cannot_capture_hidden_token(self):
        with patch.object(jobs, "load_settings", return_value=self.settings()), \
                patch.object(jobs.sys.stdin, "isatty", return_value=False), \
                patch.object(jobs.getpass, "getpass") as prompt, \
                patch.object(jobs, "save_settings") as save:
            code, response = self.invoke(["configure"])
        self.assertEqual(code, 2)
        self.assertIn("Never paste", response["message"])
        prompt.assert_not_called()
        save.assert_not_called()

    def test_environment_setup_does_not_persist_key(self):
        with patch.object(jobs, "load_settings", return_value=self.settings()), \
                patch.dict(os.environ, {"APIFY_TOKEN": "secret-sentinel"}), \
                patch.object(jobs, "set_token") as store, \
                patch.object(jobs, "save_settings") as save:
            code, response = self.invoke(["configure", "--env-token", "--posted-within", "1d"])
        self.assertEqual(code, 0)
        store.assert_not_called()
        self.assertNotIn("secret-sentinel", json.dumps(response))
        self.assertEqual(save.call_args.args[1].posted_within, "1d")

    def test_invalid_limits_cannot_trigger_key_entry_or_enable_provider(self):
        with patch.object(jobs, "load_settings", return_value=self.settings()), \
                patch.object(jobs.getpass, "getpass") as prompt, \
                patch.object(jobs, "save_settings") as save:
            code, response = self.invoke(["configure", "--max-charge-usd", "nan"])
        self.assertEqual(code, 2)
        prompt.assert_not_called()
        save.assert_not_called()

    def test_disconnect_disables_even_if_native_cleanup_fails(self):
        events = []
        with patch.object(jobs, "load_settings", return_value=self.settings()), \
                patch.object(jobs, "save_settings", side_effect=lambda enabled, limits: events.append(enabled)), \
                patch.object(jobs, "delete_token", side_effect=ConfigError("Native storage unavailable")):
            code, response = self.invoke(["disconnect"])
        self.assertEqual(events, [False])
        self.assertEqual(code, 1)
        self.assertFalse(response["enabled"])
        self.assertFalse(response["stored_credential_removed"])

    def test_partial_cli_result_is_nonzero_but_has_recoverable_batch_path(self):
        fake_batch = Mock()
        fake_batch.data = {"state": "partial"}
        fake_batch.summary.return_value = {"batch": "/workspace/scraper/out/run", "state": "partial"}
        with patch.object(jobs, "JobWorkflow") as workflow:
            workflow.return_value.fetch.return_value = fake_batch
            code, response = self.invoke(["fetch", "--url", "https://www.linkedin.com/jobs/view/123/", "--workspace", "/workspace"])
        self.assertEqual(code, 1)
        self.assertEqual(response["batch"], "/workspace/scraper/out/run")

    def test_help_works_without_site_packages(self):
        script = Path(jobs.__file__).resolve()
        result = subprocess.run([sys.executable, "-S", str(script), "--help"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("discover", result.stdout)

    def test_show_is_offline_and_does_not_load_provider_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = Batch.create(directory, "discover", {"query": "Engineer", "location": "Germany"}, Limits())
            with patch.object(jobs, "JobWorkflow") as workflow, \
                    patch.object(jobs, "load_settings") as settings, \
                    patch.object(jobs, "get_token") as token:
                code, response = self.invoke(["show", "--batch", str(batch.path)])
        self.assertEqual(code, 0)
        self.assertEqual(response["jobs"], [])
        workflow.assert_not_called()
        settings.assert_not_called()
        token.assert_not_called()


if __name__ == "__main__":
    unittest.main()
