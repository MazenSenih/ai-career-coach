"""Offline tests of source identity, normalization, completeness and exports."""

import csv
import tempfile
import unittest
from pathlib import Path

from scraper.job_records import (
    CSV_FIELDS, RecordError, canonical_job, html_description,
    normalize_apify, normalize_free, write_records,
)


RETRIEVED = "2026-11-26T12:30:00Z"
JOB_ID = "4459772101"
JOB_URL = f"https://www.linkedin.com/jobs/view/{JOB_ID}/"


def actor_item(**changes):
    # Field names follow the public Actor README's trimmed output example.
    item = {
        "id": JOB_ID,
        "jobUrl": JOB_URL,
        "title": "Senior Software Engineer",
        "companyName": "Example GmbH",
        "companyUrl": "https://www.linkedin.com/company/example",
        "location": "Berlin, Germany",
        "contractType": "Full-time",
        "experienceLevel": "Mid-Senior level",
        "applicationsCount": "27 applicants",
        "postedTime": "3 days ago",
        "publishedAt": "2026-11-23",
        "description": "Build useful software.\n\n- Design APIs\n- Help colleagues",
    }
    item.update(changes)
    return item


def free_item(**changes):
    item = {
        "job_id": JOB_ID,
        "url": JOB_URL,
        "title": "Senior Software Engineer",
        "company": "Example GmbH",
        "description": "Build useful software.",
        "posted": "3 days ago",
    }
    item.update(changes)
    return item


class CanonicalJobTests(unittest.TestCase):
    def test_individual_urls_drop_tracking_and_canonicalize_host(self):
        for url in (
            f"https://linkedin.com/jobs/view/{JOB_ID}",
            f"https://de.linkedin.com/jobs/view/senior-software-engineer-at-example-{JOB_ID}/?trackingId=secret#about",
            f"https://www.linkedin.com:443/jobs/view/{JOB_ID}/",
            f"https://www.linkedin.com/jobs/view/entwickler-m%C3%BCnchen-{JOB_ID}/",
        ):
            with self.subTest(url=url):
                self.assertEqual(canonical_job(url), (JOB_ID, JOB_URL))

    def test_explicit_search_selection_becomes_an_individual_job(self):
        for path in ("/jobs", "/jobs/", "/jobs/search", "/jobs/search/"):
            with self.subTest(path=path):
                self.assertEqual(canonical_job(
                    f"https://www.linkedin.com{path}?keywords=developer&currentJobId={JOB_ID}"
                ), (JOB_ID, JOB_URL))

    def test_only_specific_https_linkedin_jobs_are_accepted(self):
        invalid = (
            None, 123, "", JOB_ID,
            f"http://www.linkedin.com/jobs/view/{JOB_ID}",
            f"https://linkedin.com.evil.test/jobs/view/{JOB_ID}",
            f"https://notlinkedin.com/jobs/view/{JOB_ID}",
            f"https://linkedin.com@evil.test/jobs/view/{JOB_ID}",
            f"https://secret@linkedin.com/jobs/view/{JOB_ID}",
            f"https://linkedin.com:1234/jobs/view/{JOB_ID}",
            f"https://linkedin.com/in/person-{JOB_ID}",
            f"https://linkedin.com/company/{JOB_ID}",
            f"https://linkedin.com/in/person?currentJobId={JOB_ID}",
            f"https://linkedin.com/jobs/search/?keywords={JOB_ID}",
            "https://linkedin.com/jobs/view/developer",
            "https://linkedin.com/jobs/search/?currentJobId=",
            "https://linkedin.com/jobs/view/0",
            f"https://linkedin.com/jobs/view/{JOB_ID}/extra",
            f"https://linkedin.com/jobs/view/..%2F{JOB_ID}",
            f"https://linkedin.com/jobs/view/job%5C-{JOB_ID}",
            f"https://linkedin.com/jobs/view/{JOB_ID}\nsecret",
        )
        for url in invalid:
            with self.subTest(url=url), self.assertRaises(RecordError):
                canonical_job(url)

    def test_conflicting_path_or_query_ids_are_rejected(self):
        for url in (
            f"{JOB_URL}?currentJobId=123",
            f"https://linkedin.com/jobs/search/?currentJobId={JOB_ID}&currentJobId=123",
        ):
            with self.subTest(url=url), self.assertRaises(RecordError):
                canonical_job(url)

    def test_bad_url_errors_do_not_echo_input_secrets(self):
        with self.assertRaises(RecordError) as raised:
            canonical_job("https://secret-token@evil.test/?token=more-secret")
        self.assertEqual(str(raised.exception), "invalid_job_url")


class NormalizationTests(unittest.TestCase):
    def test_documented_actor_output_maps_to_legacy_and_provenance_fields(self):
        result = normalize_apify(actor_item(), RETRIEVED, "run123")
        self.assertTrue(result["complete"])
        self.assertIsNone(result["error"])
        self.assertEqual(result["company"], "Example GmbH")
        self.assertEqual(result["employment_type"], "Full-time")
        self.assertEqual(result["seniority_level"], "Mid-Senior level")
        self.assertEqual(result["posted"], "2026-11-23")
        self.assertEqual(result["posted_raw"], "3 days ago")
        self.assertEqual(result["provider"], "apify")
        self.assertEqual(result["retrieved_at"], RETRIEVED)
        self.assertEqual(result["run_id"], "run123")

    def test_free_record_is_dependency_free_and_keeps_unknown_date_unknown(self):
        result = normalize_free(free_item(), RETRIEVED)
        self.assertTrue(result["complete"])
        self.assertEqual(result["provider"], "linkedin-free")
        self.assertIsNone(result["run_id"])
        self.assertIsNone(result["posted"])
        self.assertEqual(result["posted_raw"], "3 days ago")

    def test_missing_or_relative_dates_never_become_retrieval_dates(self):
        for published in (None, "", "3 days ago", "2026-02-30", "unknown"):
            with self.subTest(published=published):
                result = normalize_apify(actor_item(publishedAt=published, postedTime=None), RETRIEVED)
                self.assertIsNone(result["posted"])
                self.assertEqual(result["retrieved_at"], RETRIEVED)

    def test_posting_date_accepts_valid_iso_and_explicit_millisecond_timestamp(self):
        self.assertEqual(normalize_apify(actor_item(
            publishedAt="2026-11-23T23:00:00+01:00"
        ), RETRIEVED)["posted"], "2026-11-23")
        self.assertEqual(normalize_apify(actor_item(
            publishedAt=None, postedTime=None, postedAtTimestamp=1704067200000
        ), RETRIEVED)["posted"], "2024-01-01")
        self.assertEqual(normalize_free(free_item(posted="2026-11-23"), RETRIEVED)["posted"], "2026-11-23")

    def test_unknown_extra_actor_fields_are_discarded(self):
        result = normalize_apify(actor_item(
            posterFullName="Personal recruiter name", posterProfileUrl="https://linkedin.com/in/person",
            companyDescription="Unneeded company enrichment", scrapingInfo={"title": "Developer"},
        ), RETRIEVED)
        self.assertNotIn("posterFullName", result)
        self.assertNotIn("posterProfileUrl", result)
        self.assertNotIn("companyDescription", result)

    def test_plain_description_precedes_legacy_and_html_fallback(self):
        result = normalize_apify(actor_item(
            description="The actual full text.", descriptionText="Old text.",
            descriptionHtml="<p>HTML fallback.</p>",
        ), RETRIEVED)
        self.assertEqual(result["description"], "The actual full text.")
        result = normalize_apify(actor_item(description=None, descriptionText="Legacy text."), RETRIEVED)
        self.assertEqual(result["description"], "Legacy text.")

    def test_html_fallback_preserves_lists_and_omits_script_and_style(self):
        result = normalize_apify(actor_item(
            description=None,
            descriptionHtml='<p>Build &amp; learn.</p><p>Skills:</p><ul><li>C#</li><li>SQL<br>and APIs</li></ul>'
                            '<script>alert("secret")</script><style>.secret{color:red}</style>',
        ), RETRIEVED)
        self.assertTrue(result["complete"])
        self.assertEqual(result["description"], "Build & learn.\n\nSkills:\n\n- C#\n\n- SQL\nand APIs")
        self.assertNotIn("secret", result["description"])

    def test_html_only_noise_is_missing_description(self):
        result = normalize_apify(actor_item(description=None, descriptionHtml="<script>bad</script>"), RETRIEVED)
        self.assertFalse(result["complete"])
        self.assertEqual(result["error"], "missing_description")

    def test_meaningful_short_description_is_not_rejected_by_length(self):
        result = normalize_apify(actor_item(description="Build APIs."), RETRIEVED)
        self.assertTrue(result["complete"])

    def test_application_login_instructions_are_not_mistaken_for_a_description_gate(self):
        result = normalize_apify(actor_item(
            description="Build APIs. After applying, sign in to view your application status."
        ), RETRIEVED)
        self.assertTrue(result["complete"])

    def test_missing_required_content_is_incomplete(self):
        for changes, code in (
            ({"description": ""}, "missing_description"),
            ({"title": None}, "missing_title"),
            ({"companyName": ""}, "missing_company"),
            ({"description": None, "descriptionPreview": "Preview"}, "missing_description"),
        ):
            with self.subTest(changes=changes):
                result = normalize_apify(actor_item(**changes), RETRIEVED)
                self.assertFalse(result["complete"])
                self.assertEqual(result["error"], code)

    def test_explicit_partial_flags_prevent_full_looking_text_from_passing(self):
        for field, value in (("complete", False), ("isComplete", False), ("descriptionComplete", False),
                             ("isPartial", True), ("partial", True), ("descriptionTruncated", True)):
            with self.subTest(field=field):
                result = normalize_apify(actor_item(**{field: value}), RETRIEVED)
                self.assertFalse(result["complete"])
                self.assertEqual(result["error"], "partial_description")

    def test_login_closed_and_teaser_results_are_not_complete(self):
        examples = (
            ({"description": "Sign in to see the full job description."}, "login_required"),
            ({"description": "Join LinkedIn to view this job."}, "login_required"),
            ({"description": "No longer accepting applications."}, "closed_job"),
            ({"description": "This job posting is no longer available."}, "closed_job"),
            ({"description": "Great opportunity... See more"}, "partial_description"),
            ({"jobState": "CLOSED"}, "closed_job"),
            ({"status": "EXPIRED"}, "closed_job"),
            ({"isClosed": True}, "closed_job"),
        )
        for changes, code in examples:
            with self.subTest(changes=changes):
                result = normalize_apify(actor_item(**changes), RETRIEVED)
                self.assertFalse(result["complete"])
                self.assertEqual(result["error"], code)

    def test_provider_error_is_replaced_with_a_constant_error(self):
        result = normalize_apify(actor_item(error="token=secret https://apify.com/private"), RETRIEVED)
        self.assertEqual(result["error"], "retrieval_failed")
        self.assertNotIn("secret", str(result))

    def test_identity_can_be_derived_from_one_explicit_identity_field(self):
        for changes in ({"id": None}, {"jobUrl": None}, {"id": int(JOB_ID)}):
            with self.subTest(changes=changes):
                result = normalize_apify(actor_item(**changes), RETRIEVED)
                self.assertEqual((result["job_id"], result["url"]), (JOB_ID, JOB_URL))

    def test_conflicting_or_unsafe_identity_is_rejected(self):
        for changes in ({"id": "123"}, {"id": "../private"}, {"jobUrl": "https://evil.test/123"},
                        {"id": None, "jobUrl": None}, {"id": True}):
            with self.subTest(changes=changes), self.assertRaises(RecordError):
                normalize_apify(actor_item(**changes), RETRIEVED)
        with self.assertRaisesRegex(RecordError, "inconsistent_job_identity"):
            normalize_free(free_item(job_id="123"), RETRIEVED)

    def test_changed_response_types_raise_safe_errors_instead_of_stringifying(self):
        for item in (None, [], {}, {"newSchema": "private-data"},
                     actor_item(title={"new": "shape"}), actor_item(companyName=["New shape"]),
                     actor_item(description={"text": "secret"}), actor_item(descriptionHtml=[]),
                     actor_item(complete="false"), actor_item(applicationsCount={"count": 3})):
            with self.subTest(item=item), self.assertRaises(RecordError) as raised:
                normalize_apify(item, RETRIEVED)
            self.assertNotIn("secret", str(raised.exception))
            self.assertNotIn("private-data", str(raised.exception))


class WriteRecordTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.batch = self.root / "batch"

    def test_csv_preserves_legacy_columns_and_exports_complete_markdown(self):
        job = normalize_apify(actor_item(), RETRIEVED, "run123")
        write_records(self.batch, [job])
        with (self.batch / "jobs.csv").open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            self.assertEqual(reader.fieldnames, CSV_FIELDS)
            rows = list(reader)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["description"], job["description"])
        self.assertEqual(rows[0]["complete"], "True")
        markdown = (self.batch / "jobs" / f"{JOB_ID}.md").read_text(encoding="utf-8")
        self.assertIn(f"**Source URL:** {JOB_URL}", markdown)
        self.assertIn("**Provider:** apify", markdown)
        self.assertIn("**Run ID:** run123", markdown)
        self.assertIn(job["description"], markdown)

    def test_errors_stay_in_csv_without_creating_misleading_markdown(self):
        job = normalize_apify(actor_item(description=""), RETRIEVED)
        write_records(self.batch, [job])
        self.assertFalse((self.batch / "jobs" / f"{JOB_ID}.md").exists())
        with (self.batch / "jobs.csv").open(encoding="utf-8", newline="") as handle:
            row = next(csv.DictReader(handle))
        self.assertEqual(row["error"], "missing_description")
        self.assertEqual(row["complete"], "False")

    def test_rewrite_removes_previous_markdown_when_job_is_incomplete(self):
        write_records(self.batch, [normalize_apify(actor_item(), RETRIEVED)])
        write_records(self.batch, [normalize_apify(actor_item(jobState="CLOSED"), RETRIEVED)])
        self.assertFalse((self.batch / "jobs" / f"{JOB_ID}.md").exists())

    def test_invalid_id_and_duplicate_id_rejected_before_writes(self):
        job = normalize_apify(actor_item(), RETRIEVED)
        for jobs in ([{**job, "job_id": "../outside"}], [job, job]):
            with self.subTest(jobs=jobs), self.assertRaises(RecordError):
                write_records(self.batch, jobs)
            self.assertFalse(self.batch.exists())

    def test_inconsistent_completion_rejected_before_writes(self):
        job = normalize_apify(actor_item(), RETRIEVED)
        for changes in ({"complete": "true"}, {"description": ""}, {"error": "failed"}):
            with self.subTest(changes=changes), self.assertRaises(RecordError):
                write_records(self.batch, [{**job, **changes}])
            self.assertFalse(self.batch.exists())

    def test_symlinked_jobs_directory_is_rejected(self):
        self.batch.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (self.batch / "jobs").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(RecordError, "unsafe_output_path"):
            write_records(self.batch, [normalize_apify(actor_item(), RETRIEVED)])
        self.assertEqual(list(outside.iterdir()), [])

    def test_existing_output_symlink_is_not_followed(self):
        (self.batch / "jobs").mkdir(parents=True)
        outside = self.root / "outside.md"
        outside.write_text("original", encoding="utf-8")
        (self.batch / "jobs" / f"{JOB_ID}.md").symlink_to(outside)
        with self.assertRaisesRegex(RecordError, "unsafe_output_path"):
            write_records(self.batch, [normalize_apify(actor_item(), RETRIEVED)])
        self.assertEqual(outside.read_text(encoding="utf-8"), "original")

    def test_exports_do_not_create_active_html_or_spreadsheet_formulas(self):
        job = normalize_apify(actor_item(
            title='=HYPERLINK("https://evil.test")',
            description='<script>alert(1)</script>\n[click](javascript:alert(1))\n`code`',
        ), RETRIEVED)
        write_records(self.batch, [job])
        with (self.batch / "jobs.csv").open(encoding="utf-8", newline="") as handle:
            row = next(csv.DictReader(handle))
        self.assertTrue(row["title"].startswith("'="))
        markdown = (self.batch / "jobs" / f"{JOB_ID}.md").read_text(encoding="utf-8")
        self.assertNotIn("<script>", markdown)
        self.assertIn("&lt;script&gt;", markdown)
        self.assertIn("\\[click\\]", markdown)
        self.assertIn("\\`code\\`", markdown)

    def test_empty_batch_still_has_csv_header(self):
        write_records(self.batch, [])
        with (self.batch / "jobs.csv").open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            self.assertEqual(reader.fieldnames, CSV_FIELDS)
            self.assertEqual(list(reader), [])


if __name__ == "__main__":
    unittest.main()
