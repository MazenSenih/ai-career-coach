"""Behavioral tests for paid-run ownership and reusable job batches; no network."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from scraper.apify_provider import ProviderError
from scraper.job_records import normalize_free
from scraper.job_workflow import Batch, JobWorkflow, WorkflowError, batch_lock, failed_job
from scraper.provider_config import ConfigError, Limits


URL = "https://www.linkedin.com/jobs/view/1234567890/"
OTHER = "https://www.linkedin.com/jobs/view/2234567890/"


def record(url=URL):
    return normalize_free({"job_id": url.rstrip("/").split("/")[-1], "url": url,
        "title": "Senior software engineer", "company": "Example", "location": "Germany",
        "description": "Build services in Python. Collaborate with the team and maintain reliable systems."},
        "2026-11-26T12:00:00+00:00")


def actor_item(job_id="1234567890", **extra):
    return {"id": job_id, "jobUrl": f"https://www.linkedin.com/jobs/view/{job_id}/",
            "title": "Senior software engineer", "companyName": "Example", "location": "Germany",
            "description": "Build services in Python. Collaborate with the team and maintain reliable systems.",
            **extra}


class FakeClient:
    def __init__(self, items=None):
        self.items = [actor_item()] if items is None else items
        self.starts = []
        self.aborts = []
        self.reads = []
        self.run = {"id": "run123", "status": "SUCCEEDED", "defaultDatasetId": "dataset123",
                    "buildId": "build123", "buildNumber": "0.0.123", "usageTotalUsd": 0.001}
        self.start_error = None
        self.read_error = None
        self.dataset_error = None

    def start(self, actor_input, limits):
        self.starts.append((deepcopy(actor_input), limits))
        if self.start_error:
            raise self.start_error
        return dict(self.run)

    def get_run(self, run_id):
        self.reads.append(run_id)
        if self.read_error:
            raise self.read_error
        return dict(self.run)

    def iter_items(self, dataset_id, limit):
        yield from self.items[:limit]
        if self.dataset_error:
            raise self.dataset_error

    def abort(self, run_id):
        self.aborts.append(run_id)
        self.run["status"] = "ABORTED"
        return dict(self.run)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve()
        self.client = FakeClient()
        self.free = Mock(side_effect=lambda url: failed_job(url, "free_retrieval_failed"))
        self.token = Mock(return_value="synthetic-token")
        self.client_factory = Mock(return_value=self.client)

    def workflow(self, enabled=True, **kwargs):
        return JobWorkflow(settings={"enabled": enabled, "limits": Limits().to_dict()},
            token_loader=self.token, client_factory=self.client_factory, free_loader=self.free,
            sleep=lambda _: None, **kwargs)

    def test_free_success_never_loads_credentials_or_pays(self):
        self.free.side_effect = record
        batch = self.workflow().fetch([URL], self.workspace)
        self.assertEqual(batch.data["state"], "succeeded")
        self.token.assert_not_called()
        self.assertEqual(self.client.starts, [])
        self.assertTrue((batch.path / "jobs/1234567890.md").is_file())

    def test_disabled_provider_retains_failure_and_never_pays(self):
        batch = self.workflow(False).fetch([URL], self.workspace)
        self.assertEqual(batch.data["state"], "failed")
        self.assertEqual(batch.data["jobs"][0]["error"], "free_retrieval_failed")
        self.token.assert_not_called()

    def test_paid_fallback_only_includes_failed_urls(self):
        self.free.side_effect = lambda url: record(url) if url == OTHER else failed_job(url, "failed")
        batch = self.workflow().fetch([OTHER, URL, URL + "?tracking=ignored"], self.workspace)
        self.assertEqual(batch.data["state"], "succeeded")
        self.assertEqual(len(self.client.starts), 1)
        self.assertEqual(len(self.client.starts[0][0]["startUrls"]), 1)
        self.assertEqual(len(batch.data["jobs"]), 2)
        self.assertEqual(batch.data["jobs"][0]["provider"], "linkedin-free")
        self.assertEqual(batch.data["jobs"][1]["provider"], "apify")

    def test_missing_credentials_preserves_successful_free_rows(self):
        self.free.side_effect = lambda url: record(url) if url == OTHER else failed_job(url, "failed")
        self.token.side_effect = ConfigError("Native storage unavailable; use APIFY_TOKEN.")
        batch = self.workflow().fetch([OTHER, URL], self.workspace)
        self.assertEqual(batch.data["state"], "partial")
        self.assertEqual(self.client.starts, [])
        self.assertFalse(batch.data["paid_attempted"])

    def test_missing_provider_dependency_finalizes_existing_batch(self):
        self.client_factory.side_effect = ProviderError("dependency", "Install optional scraping requirements.")
        batch = self.workflow().fetch([URL], self.workspace)
        self.assertEqual(batch.data["state"], "failed")
        self.assertEqual(batch.data["errors"][0]["code"], "dependency")
        self.assertFalse(batch.data["paid_attempted"])

    def test_discovery_is_disabled_without_explicit_setup(self):
        with self.assertRaisesRegex(WorkflowError, "setup"):
            self.workflow(False).discover("Engineer", "Germany", self.workspace)
        self.assertFalse((self.workspace / "scraper").exists())

    def test_discovery_is_one_bounded_search_and_records_build_and_cost(self):
        batch = self.workflow().discover("Engineer", "Germany", self.workspace,
                                         max_results=3, work_types=["remote"])
        actor_input, limits = self.client.starts[0]
        self.assertEqual(actor_input["titles"], ["Engineer"])
        self.assertEqual(actor_input["locations"], ["Germany"])
        self.assertEqual(actor_input["rows"], 3)
        self.assertEqual(limits.max_charge_usd, 1.0)
        self.assertEqual(batch.data["build_number"], "0.0.123")
        self.assertEqual(batch.data["usage"]["usageTotalUsd"], 0.001)
        self.assertIsNone(batch.data["jobs"][0]["posted"])
        self.assertTrue(batch.data["jobs"][0]["posting_date_unverified"])
        self.free.assert_not_called()

    def test_call_cannot_raise_saved_limit(self):
        with self.assertRaisesRegex(WorkflowError, "saved limit"):
            self.workflow().discover("Engineer", "Germany", self.workspace, max_results=26)
        self.assertEqual(self.client.starts, [])

    def test_empty_discovery_is_no_matches_not_retrieval_failure(self):
        self.client.items = []
        batch = self.workflow().discover("Engineer", "Germany", self.workspace)
        self.assertEqual(batch.data["state"], "no_matches")

    def test_old_postings_are_excluded_without_inventing_current_dates(self):
        self.client.items = [actor_item(publishedAt="2000-01-01")]
        batch = self.workflow().discover("Engineer", "Germany", self.workspace)
        self.assertEqual(batch.data["state"], "no_matches")
        self.assertEqual(batch.data["excluded_jobs"][0]["reason"], "outside_date_window")

    def test_ambiguous_start_never_reposts_on_resume(self):
        self.client.start_error = ProviderError("network", "Unconfirmed start", ambiguous=True)
        batch = self.workflow().discover("Engineer", "Germany", self.workspace)
        self.assertEqual(batch.data["state"], "unknown_start_outcome")
        with self.assertRaisesRegex(WorkflowError, "unknown"):
            self.workflow().resume(batch.path)
        self.assertEqual(len(self.client.starts), 1)

    def test_checkpoint_exists_before_post_even_if_process_is_interrupted(self):
        def start(actor_input, limits):
            manifest = next((self.workspace / "scraper/out").glob("*/manifest.json"))
            saved = json.loads(manifest.read_text())
            self.assertEqual(saved["state"], "starting")
            self.assertTrue(saved["paid_attempted"])
            raise KeyboardInterrupt
        self.client.start = start
        batch = self.workflow().discover("Engineer", "Germany", self.workspace)
        self.assertEqual(Batch.load(batch.path).data["state"], "unknown_start_outcome")

    def test_resume_known_run_reuses_id_and_original_limits(self):
        self.client.read_error = ProviderError("network", "Read interrupted")
        workflow = self.workflow()
        batch = workflow.discover("Engineer", "Germany", self.workspace, max_results=2)
        self.assertEqual(batch.data["state"], "interrupted")
        self.client.read_error = None
        batch = workflow.resume(batch.path)
        self.assertEqual(batch.data["state"], "succeeded")
        self.assertEqual(len(self.client.starts), 1)
        self.assertEqual(set(self.client.reads), {"run123"})
        self.assertEqual(batch.data["limits"]["max_results"], 2)

    def test_dataset_read_failure_preserves_rows_and_resume_deduplicates(self):
        self.client.dataset_error = ProviderError("network", "Dataset read interrupted")
        workflow = self.workflow()
        batch = workflow.discover("Engineer", "Germany", self.workspace)
        self.assertEqual(batch.data["state"], "interrupted")
        self.assertEqual(len(batch.data["jobs"]), 1)
        self.client.dataset_error = None
        batch = workflow.resume(batch.path)
        self.assertEqual(batch.data["state"], "succeeded")
        self.assertEqual(len(batch.data["jobs"]), 1)
        self.assertEqual(len(self.client.starts), 1)

    def test_timeout_preserves_active_run_instead_of_claiming_it_stopped(self):
        self.client.run["status"] = "RUNNING"
        clock = iter([0, 400])
        batch = self.workflow(monotonic=lambda: next(clock)).discover("Engineer", "Germany", self.workspace)
        self.assertEqual(batch.data["state"], "interrupted")
        self.assertEqual(batch.data["cloud_status"], "RUNNING")
        self.assertEqual(batch.data["errors"][0]["code"], "polling_timeout")

    def test_cancel_verifies_abort_and_keeps_partial_results(self):
        self.client.read_error = ProviderError("network", "Read interrupted")
        workflow = self.workflow()
        batch = workflow.discover("Engineer", "Germany", self.workspace)
        self.client.read_error = None
        self.client.run["status"] = "RUNNING"
        batch = workflow.cancel(batch.path)
        self.assertEqual(self.client.aborts, ["run123"])
        self.assertEqual(batch.data["state"], "cancelled")
        self.assertEqual(len(batch.data["jobs"]), 1)

    def test_unknown_start_cannot_be_falsely_cancelled(self):
        self.client.start_error = ProviderError("network", "Unknown start", ambiguous=True)
        workflow = self.workflow()
        batch = workflow.discover("Engineer", "Germany", self.workspace)
        with self.assertRaisesRegex(WorkflowError, "without a run ID"):
            workflow.cancel(batch.path)
        self.assertEqual(self.client.aborts, [])

    def test_successful_batch_reuse_is_completely_offline(self):
        workflow = self.workflow()
        previous = workflow.discover("Engineer", "Germany", self.workspace)
        self.token.reset_mock()
        self.free.reset_mock()
        result = workflow.fetch([URL], self.workspace, reuse=previous.path)
        self.assertEqual(result.data["state"], "succeeded")
        self.assertNotEqual(result.path, previous.path)
        self.assertEqual(result.data["jobs"][0]["reused_from"], str(previous.path))
        self.token.assert_not_called()
        self.free.assert_not_called()
        self.assertEqual(len(self.client.starts), 1)

    def test_resume_terminal_batch_is_offline(self):
        workflow = self.workflow()
        batch = workflow.discover("Engineer", "Germany", self.workspace)
        self.token.reset_mock()
        workflow.resume(batch.path)
        self.token.assert_not_called()
        self.assertEqual(len(self.client.starts), 1)

    def test_duplicates_incomplete_rows_and_history_remain_distinct(self):
        self.client.items = [actor_item(), actor_item(), actor_item("2234567890", description="")]
        (self.workspace / "jd-log.md").write_text(f"Already reviewed {URL}\n")
        batch = self.workflow().discover("Engineer", "Germany", self.workspace)
        self.assertEqual(batch.data["state"], "partial")
        self.assertEqual(len(batch.data["jobs"]), 2)
        self.assertTrue(batch.data["jobs"][0]["previously_seen"])
        self.assertEqual(batch.data["jobs"][0]["history_sources"], ["jd-log.md"])
        self.assertFalse((batch.path / "jobs/2234567890.md").exists())

    def test_unrelated_returned_job_cannot_replace_requested_job(self):
        self.client.items = [actor_item("2234567890")]
        batch = self.workflow().fetch([URL], self.workspace)
        self.assertEqual(batch.data["state"], "failed")
        self.assertEqual(batch.data["jobs"][0]["job_id"], "1234567890")
        self.assertEqual(batch.data["errors"][0]["code"], "unexpected_job")

    def test_incompatible_actor_schema_is_explicit(self):
        self.client.items = [{"unexpected": "changed schema"}]
        batch = self.workflow().discover("Engineer", "Germany", self.workspace)
        self.assertEqual(batch.data["state"], "failed")
        self.assertTrue(batch.data["errors"])

    def test_plugin_workspace_is_rejected_before_network(self):
        with patch("scraper.job_workflow.PLUGIN_ROOT", self.workspace):
            with self.assertRaisesRegex(WorkflowError, "outside"):
                self.workflow().discover("Engineer", "Germany", self.workspace)
        self.assertEqual(self.client.starts, [])

    def test_concurrent_resume_is_rejected(self):
        batch = Batch.create(self.workspace, "discover", {}, Limits())
        with batch_lock(batch):
            with self.assertRaisesRegex(WorkflowError, "already"):
                self.workflow().resume(batch.path)

    def test_corrupted_manifest_reports_error_without_loading_credentials(self):
        batch = Batch.create(self.workspace, "discover", {}, Limits())
        del batch.data["state"]
        (batch.path / "manifest.json").write_text(json.dumps(batch.data))
        with self.assertRaisesRegex(WorkflowError, "supported job batch"):
            self.workflow().resume(batch.path)
        self.token.assert_not_called()

    def test_manifest_cannot_claim_empty_description_is_complete(self):
        batch = Batch.create(self.workspace, "discover", {}, Limits())
        batch.data["jobs"] = [{**record(), "description": ""}]
        (batch.path / "manifest.json").write_text(json.dumps(batch.data))
        with self.assertRaisesRegex(WorkflowError, "supported job batch"):
            Batch.load(batch.path)


if __name__ == "__main__":
    unittest.main()
