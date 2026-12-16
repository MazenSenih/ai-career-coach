"""Exercise the legacy HTML parser through the new free-first boundary offline."""

import importlib.util
import unittest
from unittest.mock import patch

from scraper.job_workflow import free_fetch


URL = "https://www.linkedin.com/jobs/view/1234567890/"
AVAILABLE = all(importlib.util.find_spec(name) for name in ("requests", "bs4"))
PAGE = '''
<div class="top-card-layout">
  <a class="topcard__link" href="https://de.linkedin.com/jobs/view/engineer-at-example-1234567890?trk=topcard">Role</a>
  <h1 class="top-card-layout__title">Senior Engineer</h1>
  <a class="topcard__org-name-link" href="https://www.linkedin.com/company/example/">Example</a>
  <span class="topcard__flavor--bullet">Germany</span>
</div>
<div class="show-more-less-html__markup"><p>Build services in Python.</p><ul><li>Maintain APIs.</li><li>Work with our team.</li></ul></div>
'''


class FreeDependenciesTests(unittest.TestCase):
    def test_missing_dependencies_return_actionable_incomplete_record(self):
        with patch("scraper.job_workflow.importlib.util.find_spec", return_value=None):
            result = free_fetch(URL)
        self.assertFalse(result["complete"])
        self.assertEqual(result["error"], "free_scraper_dependencies_missing")


@unittest.skipUnless(AVAILABLE, "Install requirements-dev.txt for HTML parser integration tests")
class FreeRetrievalTests(unittest.TestCase):
    def fetch(self, page):
        from scraper import linkedin_jd_scraper
        with patch.object(linkedin_jd_scraper, "fetch", return_value=page):
            return free_fetch(URL)

    def test_primary_topcard_identity_and_full_description_are_required(self):
        result = self.fetch(PAGE)
        self.assertTrue(result["complete"])
        self.assertEqual(result["company"], "Example")
        self.assertIn("- Maintain APIs.", result["description"])
        self.assertEqual(result["url"], URL)

    def test_requested_id_in_related_jobs_cannot_validate_wrong_primary_job(self):
        page = PAGE.replace("1234567890", "2234567890")
        page += '<aside data-semaphore-content-urn="urn:li:jobPosting:1234567890">Related role</aside>'
        result = self.fetch(page)
        self.assertEqual(result["error"], "free_job_identity_unverified")

    def test_closed_banner_outside_description_does_not_pass(self):
        page = PAGE.replace('<h1 class=', '<p>No longer accepting applications</p><h1 class=')
        result = self.fetch(page)
        self.assertFalse(result["complete"])
        self.assertEqual(result["error"], "closed_job")

    def test_topcard_scoped_urn_is_an_identity_fallback(self):
        page = PAGE.replace('class="topcard__link"', 'class="other"')
        page = page.replace('class="top-card-layout"', 'class="top-card-layout" data-semaphore-content-urn="urn:li:jobPosting:1234567890"')
        self.assertTrue(self.fetch(page)["complete"])

    def test_conflicting_canonical_identity_is_rejected(self):
        page = '<link rel="canonical" href="https://www.linkedin.com/jobs/view/2234567890/">' + PAGE
        self.assertFalse(self.fetch(page)["complete"])

    def test_response_without_primary_identity_does_not_pass(self):
        self.assertFalse(self.fetch(PAGE.replace('class="topcard__link"', 'class="other"'))["complete"])

    def test_network_exception_content_is_never_exposed(self):
        from scraper import linkedin_jd_scraper
        with patch.object(linkedin_jd_scraper, "fetch", side_effect=RuntimeError("secret-sentinel")):
            result = free_fetch(URL)
        self.assertEqual(result["error"], "free_retrieval_failed")
        self.assertNotIn("secret-sentinel", str(result))


if __name__ == "__main__":
    unittest.main()
