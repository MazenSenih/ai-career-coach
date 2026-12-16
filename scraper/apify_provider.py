"""A deliberately narrow, bounded adapter for one LinkedIn Apify Actor.

No request starts on import. POSTs are never retried: the caller owns operation
checkpoints and must reconcile an ambiguous start before considering another run.
"""

from datetime import datetime, timezone
import math
import re
import time
from urllib.parse import urlsplit

from .provider_config import Limits


ACTOR = "bebity/linkedin-jobs-scraper"
_ACTOR_PATH = ACTOR.replace("/", "~")
_BASE = "https://api.apify.com/v2"
_RESOURCE_ID = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
_RUN_STATUSES = {"READY", "RUNNING", "SUCCEEDED", "FAILED", "TIMING-OUT", "TIMED-OUT",
                 "ABORTING", "ABORTED"}
_POSTED = {"1d": "r86400", "7d": "r604800", "30d": "r2592000"}
_WORK_TYPES = {"on-site": "1", "onsite": "1", "remote": "2", "hybrid": "3",
               "1": "1", "2": "2", "3": "3"}
_CONTRACT_TYPES = {"full-time": "F", "part-time": "P", "contract": "C", "temporary": "T",
                   "internship": "I", "volunteer": "V", **{v.lower(): v for v in "FPCTIV"}}


class ProviderError(RuntimeError):
    def __init__(self, code, message, ambiguous=False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.ambiguous = ambiguous


class _BearerAuth:
    """Explicit auth bypasses requests' .netrc lookup without disabling proxy/CA settings."""

    def __init__(self, token):
        self._value = "Bearer " + token

    def __call__(self, request):
        request.headers["Authorization"] = self._value
        return request


def _resource_id(value):
    if not isinstance(value, str) or not _RESOURCE_ID.fullmatch(value):
        raise ProviderError("schema", "Apify returned an invalid resource identifier.")
    return value


def _job_url(value):
    if not isinstance(value, str):
        raise ProviderError("input", "Provide individual LinkedIn job URLs.")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        match = re.fullmatch(r"/jobs/view/(?:[^/]*-)?([0-9]+)/?", parsed.path)
        valid = (parsed.scheme == "https" and (host == "linkedin.com" or host.endswith(".linkedin.com"))
                 and parsed.username is None and parsed.password is None
                 and parsed.port in (None, 443) and match is not None)
    except ValueError:
        valid = False
    if not valid:
        raise ProviderError("input", "Provide individual HTTPS LinkedIn /jobs/view/ URLs; search and company URLs are unsupported.")
    return "https://www.linkedin.com/jobs/view/" + match.group(1)


def detail_input(urls):
    if not isinstance(urls, (list, tuple)) or not urls:
        raise ProviderError("input", "At least one individual LinkedIn job URL is required.")
    canonical = list(dict.fromkeys(_job_url(url) for url in urls))
    return {"startUrls": [{"url": url} for url in canonical], "maxRowsPerUrl": 1,
            "companyProfile": False, "enrichCompany": False}


def _filters(values, mapping):
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise ProviderError("input", "Job filters must be lists of supported values.")
    result = []
    for value in values:
        if not isinstance(value, str) or value.lower() not in mapping:
            raise ProviderError("input", "A job filter has an unsupported value.")
        mapped = mapping[value.lower()]
        if mapped not in result:
            result.append(mapped)
    return result


def search_input(query, location, limits, work_types=None, contract_types=None):
    if any(not isinstance(v, str) or not v.strip() or len(v) > 500 for v in (query, location)):
        raise ProviderError("input", "One nonempty search query and one location are required.")
    return {"titles": [query.strip()], "locations": [location.strip()],
            "rows": limits.max_results, "publishedAt": _POSTED[limits.posted_within],
            "workTypes": _filters(work_types, _WORK_TYPES),
            "contractTypes": _filters(contract_types, _CONTRACT_TYPES),
            "companyProfile": False, "enrichCompany": False}


def _validate_input(actor_input, limits):
    """Do not allow arbitrary Actor inputs to remove limits or expand the search."""
    if not isinstance(actor_input, dict):
        raise ProviderError("input", "Actor input must be an object.")
    if "startUrls" in actor_input:
        sources = actor_input["startUrls"]
        if (not isinstance(sources, list) or not sources or len(sources) > limits.max_results
                or any(not isinstance(item, dict) or set(item) != {"url"} for item in sources)):
            raise ProviderError("input", "The URL batch must fit the saved result limit.")
        expected = detail_input([item["url"] for item in sources])
    else:
        titles, locations = actor_input.get("titles"), actor_input.get("locations")
        if (not isinstance(titles, list) or len(titles) != 1
                or not isinstance(locations, list) or len(locations) != 1):
            raise ProviderError("input", "Only one title and location search is supported per operation.")
        expected = search_input(titles[0], locations[0], limits,
                                actor_input.get("workTypes"), actor_input.get("contractTypes"))
    if expected != actor_input:
        raise ProviderError("input", "Actor input must use the bounded detail or search helper without additional settings.")


class ApifyClient:
    def __init__(self, token, session=None, sleep=time.sleep):
        if (not isinstance(token, str) or not token or not token.isascii()
                or any(char.isspace() for char in token)):
            raise ProviderError("auth", "Configure a valid Apify token locally.")
        if session is None:
            try:
                import requests
            except ImportError:
                raise ProviderError("dependency", "Install the optional scraping requirements to use Apify.") from None
            session = requests.Session()
        self._session = session
        self._headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
        self._auth = _BearerAuth(token)
        self._sleep = sleep

    def _request(self, method, path, params=None, payload=None):
        attempts = 3 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                response = self._session.request(method, _BASE + path, params=params,
                    json=payload, headers=self._headers, auth=self._auth,
                    timeout=(10, 30), allow_redirects=False)
            except Exception:
                if method == "GET" and attempt + 1 < attempts:
                    self._sleep(2 ** attempt)
                    continue
                raise ProviderError("network", "Apify could not be reached. Retry reading the existing operation; do not start a duplicate run.",
                                    ambiguous=method == "POST") from None
            status = response.status_code
            if method == "GET" and (status == 429 or status >= 500) and attempt + 1 < attempts:
                self._sleep(2 ** attempt)
                continue
            if 300 <= status < 400:
                raise ProviderError("redirect", "Apify returned a redirect; credentials were not forwarded.",
                                    ambiguous=method == "POST")
            if not 200 <= status < 300:
                self._raise_http(response, method)
            try:
                return response.json()
            except (ValueError, TypeError):
                raise ProviderError("schema", "Apify returned an invalid JSON response.",
                                    ambiguous=method == "POST") from None

    @staticmethod
    def _raise_http(response, method):
        status = response.status_code
        try:
            error = response.json().get("error", {})
            kind = error.get("type", "") if isinstance(error, dict) else ""
        except (ValueError, TypeError, AttributeError):
            kind = ""
        if not isinstance(kind, str):
            kind = ""
        # Provider messages and response bodies may echo request data or secrets.
        if status == 401 or kind in {"invalid-token", "invalid-credentials", "token-not-provided", "missing-api-token"}:
            raise ProviderError("auth", "Apify rejected the token. Replace it in your local credential store or environment.")
        if status == 402 or kind in {"not-enough-usage-to-run-paid-actor", "insufficient-credits", "payment-required", "apify-plan-required-to-use-paid-actor"}:
            raise ProviderError("credit", "The Apify account has insufficient credit or its plan cannot run this Actor.")
        if kind in {"max-total-charge-usd-below-minimum", "max-total-charge-usd-must-be-greater-than-zero", "limit-reached", "monthly-usage-limit-too-low"}:
            raise ProviderError("cap", "Apify rejected the saved spending limit. Review the limit and account usage settings.")
        if status == 403:
            raise ProviderError("auth", "The Apify token lacks access to the Actor, run, or dataset. Check its scoped permissions.")
        if status == 429:
            raise ProviderError("rate_limit", "Apify is rate limiting requests. Resume the existing operation later.")
        if status == 404:
            raise ProviderError("not_found", "The requested Apify Actor, run, or dataset is unavailable.")
        if status >= 500 or status == 408:
            raise ProviderError("network", "Apify did not confirm the request. Check the existing operation before starting another run.",
                                ambiguous=method == "POST")
        raise ProviderError("schema", "Apify rejected the request. The supported Actor contract may have changed.")

    @staticmethod
    def _data(body):
        if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
            raise ProviderError("schema", "Apify returned an unexpected response structure.")
        return body["data"]

    def _check_pricing(self, limits):
        data = self._data(self._request("GET", "/acts/" + _ACTOR_PATH))
        if data.get("actorPermissionLevel") != "LIMITED_PERMISSIONS":
            raise ProviderError("permissions", "The Actor no longer declares the supported limited permissions. No paid run was started.")
        entries = data.get("pricingInfos")
        if not isinstance(entries, list) or not entries:
            raise ProviderError("pricing", "Cannot verify this Actor's pricing. No paid run was started.")
        effective = []
        now = datetime.now(timezone.utc)
        for entry in entries:
            try:
                started = datetime.fromisoformat(entry["startedAt"].replace("Z", "+00:00"))
                if started.tzinfo is None:
                    raise ValueError
            except (TypeError, KeyError, ValueError, AttributeError):
                raise ProviderError("pricing", "Cannot verify the Actor's pricing history. No paid run was started.") from None
            if started <= now:
                effective.append((started, entry))
        if not effective:
            raise ProviderError("pricing", "No active Actor pricing was found. No paid run was started.")
        pricing = max(effective, key=lambda item: item[0])[1]
        if pricing.get("pricingModel") != "PAY_PER_EVENT":
            raise ProviderError("pricing", "The Actor no longer has the supported capped pay-per-event pricing. No paid run was started.")
        minimum = pricing.get("minimalMaxTotalChargeUsd")
        if minimum is not None:
            if type(minimum) not in (int, float) or not math.isfinite(minimum) or minimum < 0:
                raise ProviderError("pricing", "The Actor's minimum charge setting is invalid. No paid run was started.")
            if limits.max_charge_usd < minimum:
                raise ProviderError("cap", "The saved spending limit is below the Actor's minimum. No paid run was started.")

    @staticmethod
    def _run(body, expected_id=None):
        data = ApifyClient._data(body)
        _resource_id(data.get("id"))
        if expected_id is not None and data["id"] != expected_id:
            raise ProviderError("schema", "Apify returned a different run than requested.")
        if not isinstance(data.get("status"), str) or data["status"] not in _RUN_STATUSES:
            raise ProviderError("schema", "Apify returned an unknown run status.")
        if data.get("defaultDatasetId") is not None:
            _resource_id(data["defaultDatasetId"])
        if data["status"] == "SUCCEEDED" and not data.get("defaultDatasetId"):
            raise ProviderError("schema", "The completed Apify run has no dataset.")
        return data

    def start(self, actor_input, limits):
        if not isinstance(limits, Limits):
            raise ProviderError("input", "Validated run limits are required.")
        _validate_input(actor_input, limits)
        self._check_pricing(limits)
        body = self._request("POST", "/acts/" + _ACTOR_PATH + "/runs",
            params={"timeout": limits.timeout_seconds, "maxTotalChargeUsd": limits.max_charge_usd,
                    "build": "latest", "waitForFinish": 0, "restartOnError": "false",
                    "forcePermissionLevel": "LIMITED_PERMISSIONS"},
            payload=actor_input)
        try:
            return self._run(body)
        except ProviderError as exc:
            exc.ambiguous = True
            raise

    def get_run(self, run_id):
        run_id = _resource_id(run_id)
        return self._run(self._request("GET", "/actor-runs/" + run_id), expected_id=run_id)

    def iter_items(self, dataset_id, limit):
        dataset_id = _resource_id(dataset_id)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ProviderError("input", "Dataset reads require a result limit from 1 to 1000.")
        offset = 0
        while offset < limit:
            page_size = min(100, limit - offset)
            items = self._request("GET", "/datasets/" + dataset_id + "/items",
                                  params={"format": "json", "offset": offset, "limit": page_size})
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise ProviderError("schema", "Apify returned an unexpected dataset structure.")
            for item in items[:page_size]:
                yield item
            if len(items) < page_size:
                break
            offset += page_size

    def abort(self, run_id):
        run_id = _resource_id(run_id)
        body = self._request("POST", "/actor-runs/" + run_id + "/abort")
        try:
            return self._run(body, expected_id=run_id)
        except ProviderError as exc:
            exc.ambiguous = True
            raise
