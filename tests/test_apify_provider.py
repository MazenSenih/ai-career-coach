"""Mocked HTTP tests: no credentials are read and no Actor runs are made."""

from datetime import datetime, timedelta, timezone
import json
import os
import unittest
from unittest.mock import Mock, patch

try:
    import requests
except ImportError:
    requests = None

from scraper.apify_provider import ApifyClient, ProviderError, detail_input, search_input
from scraper.provider_config import Limits


URL = "https://www.linkedin.com/jobs/view/1234567890"
RUN = {"id": "Run123", "status": "RUNNING", "defaultDatasetId": "Dataset123"}


def response(body=None, status=200):
    item = Mock(status_code=status)
    item.json.return_value = body
    return item


def pricing(model="PAY_PER_EVENT", minimum=None):
    return response({"data": {"actorPermissionLevel": "LIMITED_PERMISSIONS", "pricingInfos": [
        {"pricingModel": "FLAT_PRICE_PER_MONTH", "startedAt": "2023-01-01T00:00:00.000Z"},
        {"pricingModel": model, "startedAt": "2024-01-01T00:00:00.000Z",
         "minimalMaxTotalChargeUsd": minimum}]}})


class ApifyProviderTests(unittest.TestCase):
    def client(self, *responses):
        session = Mock()
        session.request.side_effect = responses
        sleep = Mock()
        client = ApifyClient("fixture-token", session=session, sleep=sleep)
        return client, session, sleep

    def test_single_job_payload_canonicalizes_and_deduplicates(self):
        payload = detail_input([URL, "https://de.linkedin.com/jobs/view/senior-developer-1234567890?tracking=1"])
        self.assertEqual(payload, {"startUrls": [{"url": URL}], "maxRowsPerUrl": 1,
                                   "companyProfile": False, "enrichCompany": False})

    def test_detail_payload_refuses_search_company_and_non_linkedin_urls(self):
        for url in ("https://www.linkedin.com/jobs/search/?keywords=test", "https://www.linkedin.com/company/example",
                    "https://linkedin.com.evil.example/jobs/view/123", "https://evil.example/jobs/view/123",
                    "http://www.linkedin.com/jobs/view/123", "https://user:pass@linkedin.com/jobs/view/123",
                    "https://linkedin.com:999/jobs/view/123", "https://linkedin.com/jobs/view/abc"):
            with self.subTest(url=url), self.assertRaises(ProviderError):
                detail_input([url])

    def test_search_payload_is_one_query_and_has_bounded_filters(self):
        payload = search_input(" Senior engineer ", " Germany ", Limits(), ["remote"], ["full-time"])
        self.assertEqual(payload["titles"], ["Senior engineer"])
        self.assertEqual(payload["locations"], ["Germany"])
        self.assertEqual(payload["rows"], 25)
        self.assertEqual(payload["publishedAt"], "r604800")
        self.assertEqual(payload["workTypes"], ["2"])
        self.assertEqual(payload["contractTypes"], ["F"])
        self.assertFalse(payload["companyProfile"])
        self.assertFalse(payload["enrichCompany"])
        for value, expected in (("1d", "r86400"), ("30d", "r2592000")):
            self.assertEqual(search_input("Engineer", "Berlin", Limits(posted_within=value))["publishedAt"], expected)

    def test_empty_search_or_unsupported_filters_fail_before_network(self):
        for query, location, work_types in (("", "Germany", None), ("Engineer", "", None),
                                              ("Engineer", "Germany", ["occasionally remote"])):
            with self.subTest(query=query), self.assertRaises(ProviderError):
                search_input(query, location, Limits(), work_types)

    def test_start_sends_caps_as_run_options_and_never_follows_redirects(self):
        client, session, sleep = self.client(pricing(), response({"data": RUN}, 201))
        self.assertEqual(client.start(detail_input([URL]), Limits()), RUN)
        self.assertEqual(session.request.call_count, 2)
        call = session.request.call_args
        self.assertEqual(call.args, ("POST", "https://api.apify.com/v2/acts/bebity~linkedin-jobs-scraper/runs"))
        self.assertEqual(call.kwargs["params"]["maxTotalChargeUsd"], 1.0)
        self.assertEqual(call.kwargs["params"]["timeout"], 300)
        self.assertEqual(call.kwargs["params"]["build"], "latest")
        self.assertEqual(call.kwargs["params"]["forcePermissionLevel"], "LIMITED_PERMISSIONS")
        self.assertNotIn("maxTotalChargeUsd", call.kwargs["json"])
        for call in session.request.call_args_list:
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer fixture-token")
            self.assertNotIn("fixture-token", call.args[1])
        sleep.assert_not_called()

    def test_unknown_rental_result_or_missing_pricing_prevents_post(self):
        for metadata in (pricing("FLAT_PRICE_PER_MONTH"), pricing("PRICE_PER_DATASET_ITEM"),
                         response({"data": {"actorPermissionLevel": "LIMITED_PERMISSIONS"}}),
                         response({"data": {"actorPermissionLevel": "LIMITED_PERMISSIONS", "pricingInfos": [{}]}})):
            client, session, _ = self.client(metadata)
            with self.assertRaises(ProviderError) as caught:
                client.start(detail_input([URL]), Limits())
            self.assertEqual(caught.exception.code, "pricing")
            self.assertFalse(caught.exception.ambiguous)
            self.assertEqual(session.request.call_count, 1)

    def test_full_missing_or_unknown_actor_permissions_prevent_post(self):
        for permission in ("FULL_PERMISSIONS", None, "UNKNOWN"):
            metadata = pricing()
            if permission is None:
                del metadata.json.return_value["data"]["actorPermissionLevel"]
            else:
                metadata.json.return_value["data"]["actorPermissionLevel"] = permission
            client, session, _ = self.client(metadata)
            with self.subTest(permission=permission), self.assertRaises(ProviderError) as caught:
                client.start(detail_input([URL]), Limits())
            self.assertEqual(caught.exception.code, "permissions")
            self.assertFalse(caught.exception.ambiguous)
            self.assertEqual(session.request.call_count, 1)

    @unittest.skipIf(requests is None, "optional requests dependency not installed")
    def test_explicit_bearer_ignores_netrc_and_session_auth_but_preserves_environment(self):
        for session_auth in (None, ("unwanted-user", "unwanted-password")):
            session = requests.Session()
            session.auth = session_auth
            successful = requests.Response()
            successful.status_code = 200
            successful._content = json.dumps({"data": RUN}).encode()
            with self.subTest(session_auth=session_auth), patch.object(session, "send", return_value=successful) as send, \
                    patch("requests.sessions.get_netrc_auth", side_effect=AssertionError("netrc must not be read")) as netrc, \
                    patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.example:8080", "REQUESTS_CA_BUNDLE": "/fixture-ca.pem"}, clear=True):
                client = ApifyClient("fixture-token", session=session)
                self.assertEqual(client.get_run("Run123"), RUN)
                prepared = send.call_args.args[0]
                self.assertEqual(prepared.headers["Authorization"], "Bearer fixture-token")
                self.assertEqual(send.call_args.kwargs["verify"], "/fixture-ca.pem")
                self.assertEqual(send.call_args.kwargs["proxies"]["https"], "http://proxy.example:8080")
                netrc.assert_not_called()

    def test_future_pricing_change_does_not_replace_current_pricing(self):
        metadata = pricing()
        metadata.json.return_value["data"]["pricingInfos"].append({
            "pricingModel": "FLAT_PRICE_PER_MONTH",
            "startedAt": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()})
        client, _, _ = self.client(metadata, response({"data": RUN}))
        self.assertEqual(client.start(detail_input([URL]), Limits()), RUN)

    def test_minimum_charge_above_user_cap_prevents_post(self):
        client, session, _ = self.client(pricing(minimum=5))
        with self.assertRaises(ProviderError) as caught:
            client.start(detail_input([URL]), Limits())
        self.assertEqual(caught.exception.code, "cap")
        self.assertEqual(session.request.call_count, 1)

    def test_mutated_or_expanded_actor_input_is_rejected_before_preflight(self):
        inputs = [dict(detail_input([URL]), enrichCompany=True),
                  dict(detail_input([URL]), maxRowsPerUrl=0),
                  dict(search_input("Engineer", "Berlin", Limits()), titles=["Engineer", "Architect"]),
                  dict(search_input("Engineer", "Berlin", Limits()), rows=0),
                  detail_input([URL, "https://linkedin.com/jobs/view/2222222222"])]
        for payload in inputs:
            client, session, _ = self.client()
            limits = Limits(max_results=1) if len(payload.get("startUrls", [])) > 1 else Limits()
            with self.subTest(payload=payload), self.assertRaises(ProviderError):
                client.start(payload, limits)
            session.request.assert_not_called()

    def test_post_transport_failure_is_ambiguous_and_never_retried(self):
        client, session, sleep = self.client(pricing(), TimeoutError("fixture-token"))
        with self.assertRaises(ProviderError) as caught:
            client.start(detail_input([URL]), Limits())
        self.assertTrue(caught.exception.ambiguous)
        self.assertNotIn("fixture-token", str(caught.exception))
        self.assertEqual(session.request.call_count, 2)
        sleep.assert_not_called()

    def test_post_server_error_or_invalid_success_is_ambiguous(self):
        for bad in (response({}, 500), response({"data": {}}), response({"data": dict(RUN, status="UNKNOWN")}),
                    response({"data": dict(RUN, status=["RUNNING"])})):
            client, session, _ = self.client(pricing(), bad)
            with self.subTest(body=bad.json.return_value), self.assertRaises(ProviderError) as caught:
                client.start(detail_input([URL]), Limits())
            self.assertTrue(caught.exception.ambiguous)
            self.assertEqual(session.request.call_count, 2)

    def test_redirect_does_not_forward_secret(self):
        redirect = response(None, 302)
        redirect.headers = {"Location": "https://untrusted.example"}
        client, session, _ = self.client(redirect)
        with self.assertRaises(ProviderError) as caught:
            client.get_run("Run123")
        self.assertEqual(caught.exception.code, "redirect")
        self.assertEqual(session.request.call_count, 1)

    def test_get_transient_failures_retry_with_bounded_backoff(self):
        client, session, sleep = self.client(TimeoutError(), response({}, 429), response({"data": RUN}))
        self.assertEqual(client.get_run("Run123"), RUN)
        self.assertEqual(session.request.call_count, 3)
        self.assertEqual([c.args for c in sleep.call_args_list], [(1,), (2,)])

    def test_get_exhausted_retries_are_not_ambiguous(self):
        client, session, _ = self.client(response({}, 503), response({}, 503), response({}, 503))
        with self.assertRaises(ProviderError) as caught:
            client.get_run("Run123")
        self.assertFalse(caught.exception.ambiguous)
        self.assertEqual(session.request.call_count, 3)

    def test_http_auth_credit_cap_and_schema_messages_are_safe(self):
        cases = [(401, "invalid-token", "auth"), (403, "insufficient-permissions", "auth"),
                 (402, "insufficient-credits", "credit"),
                 (400, "max-total-charge-usd-below-minimum", "cap"),
                 (400, "schema-validation", "schema")]
        for status, kind, expected in cases:
            client, _, _ = self.client(pricing(), response({"error": {"type": kind, "message": "fixture-token"}}, status))
            with self.subTest(kind=kind), self.assertRaises(ProviderError) as caught:
                client.start(detail_input([URL]), Limits())
            self.assertEqual(caught.exception.code, expected)
            self.assertNotIn("fixture-token", str(caught.exception))
            self.assertFalse(caught.exception.ambiguous)

    def test_resource_ids_cannot_change_request_paths(self):
        for invalid in ("../another", "Run123?token=secret", "https://other.example", None):
            client, session, _ = self.client()
            with self.subTest(invalid=invalid), self.assertRaises(ProviderError):
                client.get_run(invalid)
            session.request.assert_not_called()

    def test_run_schema_rejects_mismatched_id_and_missing_success_dataset(self):
        for bad in (dict(RUN, id="OtherRun"), dict(RUN, defaultDatasetId="../dataset"),
                    {"id": "Run123", "status": "SUCCEEDED"}):
            client, _, _ = self.client(response({"data": bad}))
            with self.subTest(bad=bad), self.assertRaises(ProviderError):
                client.get_run("Run123")

    def test_dataset_pagination_never_exceeds_requested_total(self):
        client, session, _ = self.client(response([{"id": str(i)} for i in range(100)]),
                                         response([{"id": str(i)} for i in range(100, 120)]))
        self.assertEqual(len(list(client.iter_items("Dataset123", 105))), 105)
        self.assertEqual(session.request.call_count, 2)
        self.assertEqual(session.request.call_args.kwargs["params"]["offset"], 100)
        self.assertEqual(session.request.call_args.kwargs["params"]["limit"], 5)

    def test_empty_dataset_is_successful_and_malformed_rows_fail(self):
        client, session, _ = self.client(response([]))
        self.assertEqual(list(client.iter_items("Dataset123", 25)), [])
        self.assertEqual(session.request.call_count, 1)
        for bad in ({"data": []}, ["invalid"]):
            client, _, _ = self.client(response(bad))
            with self.subTest(bad=bad), self.assertRaises(ProviderError):
                list(client.iter_items("Dataset123", 25))

    def test_abort_targets_only_requested_run_without_retry(self):
        client, session, _ = self.client(response({"data": dict(RUN, status="ABORTING")}))
        self.assertEqual(client.abort("Run123")["status"], "ABORTING")
        self.assertEqual(session.request.call_args.args,
                         ("POST", "https://api.apify.com/v2/actor-runs/Run123/abort"))
        self.assertEqual(session.request.call_count, 1)


if __name__ == "__main__":
    unittest.main()
