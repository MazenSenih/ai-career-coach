"""Workspace-local job acquisition, with at most one paid run per operation."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import time
import uuid

from .apify_provider import ApifyClient, ProviderError, detail_input, search_input
from .job_records import (
    RecordError, canonical_job, normalize_apify, normalize_free, write_records,
)
from .provider_config import ConfigError, Limits, get_token, load_settings


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TERMINAL = {"succeeded", "no_matches", "partial", "failed", "cancelled"}
CLOUD_TERMINAL = {"SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"}


class WorkflowError(ValueError):
    """A user-actionable workflow error, containing no request or credential data."""


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def workspace_path(value):
    workspace = Path(value).expanduser().resolve()
    if workspace == PLUGIN_ROOT or PLUGIN_ROOT in workspace.parents:
        raise WorkflowError("Choose a career workspace outside the plugin directory.")
    for parent in (workspace, *workspace.parents):
        if (parent / ".codex-plugin/plugin.json").is_file() or (parent / ".claude-plugin/plugin.json").is_file():
            raise WorkflowError("A plugin checkout or installation cannot be a career workspace.")
    return workspace


class Batch:
    def __init__(self, path, data):
        self.path, self.data = Path(path), data

    @classmethod
    def create(cls, workspace, kind, request, limits):
        workspace = workspace_path(workspace)
        operation_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex
        path = workspace / "scraper" / "out" / operation_id
        if not path.resolve().is_relative_to(workspace):
            raise WorkflowError("The output directory must stay inside the career workspace.")
        path.mkdir(parents=True, exist_ok=False)
        batch = cls(path, {
            "schema_version": 1, "operation_id": operation_id, "kind": kind,
            "created_at": utc_now(), "state": "created", "request": request,
            "limits": limits.to_dict(), "run_id": None, "dataset_id": None,
            "build_id": None, "build_number": None, "cloud_status": None,
            "jobs": [], "errors": [], "free_attempts": [], "paid_attempted": False,
        })
        batch.save()
        return batch

    @classmethod
    def load(cls, path):
        path = Path(path).expanduser().resolve()
        if path.name == "manifest.json":
            path = path.parent
        try:
            data = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("schema_version") != 1:
                raise ValueError()
            if data.get("kind") not in ("fetch", "discover") or not isinstance(data.get("jobs"), list):
                raise ValueError()
            if not isinstance(data.get("request"), dict) or not isinstance(data.get("errors"), list):
                raise ValueError()
            if data.get("state") not in TERMINAL | {"created", "fetching_free", "starting", "running", "interrupted", "unknown_start_outcome"}:
                raise ValueError()
            if type(data.get("paid_attempted")) is not bool:
                raise ValueError()
            for field in ("run_id", "dataset_id", "cloud_status"):
                if field not in data or (data[field] is not None and not isinstance(data[field], str)):
                    raise ValueError()
            if not isinstance(data.get("created_at"), str):
                raise ValueError()
            datetime.fromisoformat(data["created_at"])
            seen = set()
            for job in data["jobs"]:
                if not isinstance(job, dict) or type(job.get("complete")) is not bool:
                    raise ValueError()
                identity, canonical = canonical_job(job.get("url"))
                if job.get("job_id") != identity or job["url"] != canonical or identity in seen:
                    raise ValueError()
                if not isinstance(job.get("description"), str):
                    raise ValueError()
                if job["complete"] and (not job["description"].strip() or job.get("error")):
                    raise ValueError()
                seen.add(identity)
            Limits(**data["limits"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise WorkflowError("Cannot read a supported job batch manifest.") from None
        if path.parent.name != "out" or path.parent.parent.name != "scraper":
            raise WorkflowError("A batch must be in the career workspace's scraper/out directory.")
        workspace_path(path.parents[2])
        return cls(path, data)

    @property
    def workspace(self):
        return self.path.parents[2]

    def save(self):
        self.data["updated_at"] = utc_now()
        # The manifest is authoritative, including when a later export is interrupted.
        atomic_json(self.path / "manifest.json", self.data)
        write_records(self.path, self.data["jobs"])

    def error(self, code, message, **extra):
        entry = {"code": code, "message": message, **extra}
        if entry not in self.data["errors"]:
            self.data["errors"].append(entry)

    def summary(self):
        jobs = self.data["jobs"]
        return {
            "batch": str(self.path), "manifest": str(self.path / "manifest.json"),
            "state": self.data["state"], "run_id": self.data["run_id"],
            "complete_jobs": sum(bool(job.get("complete")) for job in jobs),
            "incomplete_jobs": sum(not job.get("complete") for job in jobs),
            "errors": self.data["errors"], "limits": self.data["limits"],
            "cloud_status": self.data["cloud_status"],
            "usage": self.data.get("usage", {}),
            "excluded_jobs": self.data.get("excluded_jobs", []),
        }


@contextmanager
def batch_lock(batch):
    """An advisory OS lock releases after process death, unlike a persistent lock flag."""
    with (batch.path / ".operation.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                if not handle.read(1):
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise WorkflowError("This batch is already being processed by another command.") from None
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def failed_job(url, code, provider="linkedin-free"):
    job_id, url = canonical_job(url)
    return {
        "job_id": job_id, "url": url, "title": "", "company": "", "location": "",
        "description": "", "posted": None, "retrieved_at": utc_now(),
        "provider": provider, "complete": False, "error": code,
    }


def free_fetch(url):
    """Use the legacy guest parser, while keeping its original CLI untouched."""
    if not all(importlib.util.find_spec(module) for module in ("requests", "bs4")):
        return failed_job(url, "free_scraper_dependencies_missing")
    from . import linkedin_jd_scraper as legacy
    job_id, url = canonical_job(url)
    try:
        # Route the legacy progress output away from the JSON stdout interface.
        from contextlib import redirect_stdout
        import sys
        with legacy.requests.Session() as session, redirect_stdout(sys.stderr):
            page = legacy.fetch(job_id, session, retries=2)
        soup = legacy.BeautifulSoup(page, "html.parser")
        identities = set()
        for element in soup.select('link[rel="canonical"], meta[property="og:url"], a.topcard__link[href]'):
            candidate = element.get("href") or element.get("content")
            try:
                identities.add(canonical_job(candidate)[0])
            except (RecordError, TypeError, ValueError):
                pass
        if not identities:
            for element in soup.select('.top-card-layout [data-semaphore-content-urn], .top-card-layout[data-semaphore-content-urn]'):
                identities.update(re.findall(r"urn:li:jobPosting:(\d+)", element.get("data-semaphore-content-urn", "")))
        if identities != {job_id}:
            return failed_job(url, "free_job_identity_unverified")
        record = legacy.parse_job(page)
        record.update(job_id=job_id, url=url)
        top_card = soup.select_one(".top-card-layout")
        if top_card and re.search(r"\b(?:no longer accepting applications|job (?:is |has been )?(?:closed|expired)|"
                                  r"job (?:posting|listing) (?:is )?no longer available)\b",
                                  top_card.get_text(" ", strip=True), re.IGNORECASE):
            record["isClosed"] = True
        return normalize_free(record, utc_now())
    except Exception:
        # Do not persist exception strings from network libraries or response bodies.
        return failed_job(url, "free_retrieval_failed")


class JobWorkflow:
    def __init__(self, settings=None, token_loader=get_token, client_factory=ApifyClient,
                 free_loader=free_fetch, sleep=time.sleep, monotonic=time.monotonic):
        self.settings = settings if settings is not None else load_settings()
        self.saved_limits = Limits(**self.settings["limits"])
        self.token_loader, self.client_factory = token_loader, client_factory
        self.free_loader, self.sleep, self.monotonic = free_loader, sleep, monotonic

    def limits(self, max_results=None, posted_within=None):
        if max_results is not None and max_results > self.saved_limits.max_results:
            raise WorkflowError("Requested results exceed the saved limit. Explicitly reconfigure limits first.")
        return replace(self.saved_limits,
                       max_results=self.saved_limits.max_results if max_results is None else max_results,
                       posted_within=posted_within or self.saved_limits.posted_within)

    def client(self, cleanup=False):
        if not self.settings["enabled"] and not cleanup:
            raise WorkflowError("Apify is disabled. Configure it before requesting discovery or paid retrieval.")
        token = self.token_loader()
        if not token:
            raise ConfigError("No Apify token is available. Use private configuration or APIFY_TOKEN.")
        return self.client_factory(token)

    def fetch(self, urls, workspace, reuse=None, max_results=None):
        limits = self.limits(max_results)
        canonical = list(dict.fromkeys(canonical_job(url)[1] for url in urls))
        if not canonical:
            raise WorkflowError("Supply at least one LinkedIn job URL.")
        if len(canonical) > limits.max_results:
            raise WorkflowError("This batch exceeds the saved result limit. Narrow it or explicitly reconfigure.")
        reused = {}
        if reuse:
            previous = Batch.load(reuse)
            if previous.data["state"] not in TERMINAL:
                raise WorkflowError("Resume or cancel the existing batch before fetching its jobs again.")
            reused = {job["url"]: job for job in previous.data["jobs"] if job.get("complete")}
        batch = Batch.create(workspace, "fetch", {"urls": canonical}, limits)
        with batch_lock(batch):
            batch.data["state"] = "fetching_free"
            batch.save()
            try:
                for index, url in enumerate(canonical):
                    if url in reused:
                        record = {**reused[url], "reused_from": str(previous.path)}
                    else:
                        if index:
                            self.sleep(4)
                        record = self.free_loader(url)
                        if record.get("job_id") != canonical_job(url)[0] or record.get("url") != url:
                            record = failed_job(url, "free_identity_mismatch")
                        batch.data["free_attempts"].append({
                            "url": url, "complete": bool(record.get("complete")),
                            "error": record.get("error"),
                        })
                    batch.data["jobs"].append(record)
                    batch.save()
                pending = [job["url"] for job in batch.data["jobs"] if not job.get("complete")]
                if pending and self.settings["enabled"]:
                    self._start(batch, detail_input(pending))
                else:
                    self._finish(batch)
            except KeyboardInterrupt:
                self._interrupt(batch)
        return batch

    def discover(self, query, location, workspace, max_results=None, posted_within=None,
                 work_types=None, contract_types=None):
        if not query.strip() or not location.strip():
            raise WorkflowError("Discovery needs one job-title query and one location.")
        if not self.settings["enabled"]:
            raise WorkflowError("Discovery requires optional Apify setup. Existing URL fetching remains available.")
        limits = self.limits(max_results, posted_within)
        request = {"query": query.strip(), "location": location.strip(),
                   "work_types": work_types or [], "contract_types": contract_types or []}
        actor_input = search_input(query.strip(), location.strip(), limits,
                                   work_types=work_types, contract_types=contract_types)
        batch = Batch.create(workspace, "discover", request, limits)
        with batch_lock(batch):
            try:
                self._start(batch, actor_input)
            except KeyboardInterrupt:
                self._interrupt(batch)
        return batch

    def _start(self, batch, actor_input):
        try:
            client = self.client()
        except (ConfigError, WorkflowError, ProviderError) as exc:
            batch.error(getattr(exc, "code", "configuration"), str(exc))
            self._finish(batch, failed=True)
            return
        if batch.data["paid_attempted"]:
            raise WorkflowError("This operation already attempted a paid run. Resume it instead.")
        batch.data.update(state="starting", paid_attempted=True)
        batch.save()  # Must reach disk BEFORE the non-idempotent POST.
        try:
            run = client.start(actor_input, Limits(**batch.data["limits"]))
            batch.data["run_id"] = run["id"]
            self._remember_run(batch, run)
            batch.data["state"] = "running"
            batch.save()
            self._poll(batch, client)
        except ProviderError as exc:
            batch.error(exc.code, str(exc))
            if exc.ambiguous:
                batch.data["state"] = "unknown_start_outcome"
                batch.save()
            else:
                self._finish(batch, failed=True)

    def _remember_run(self, batch, run):
        batch.data.update(cloud_status=run.get("status"),
                          dataset_id=run.get("defaultDatasetId") or batch.data.get("dataset_id"),
                          build_id=run.get("buildId") or batch.data.get("build_id"),
                          build_number=run.get("buildNumber") or batch.data.get("build_number"))
        # Preserve the provider's separate cost components without adding/double-counting them.
        batch.data["usage"] = {key: run[key] for key in
                               ("usageTotalUsd", "chargedEventCount", "eventUsage") if key in run}

    def _poll(self, batch, client):
        deadline = self.monotonic() + Limits(**batch.data["limits"]).timeout_seconds + 30
        try:
            while True:
                run = client.get_run(batch.data["run_id"])
                self._remember_run(batch, run)
                batch.save()
                if run.get("status") in CLOUD_TERMINAL:
                    self._collect(batch, client, run.get("status"))
                    return
                if self.monotonic() >= deadline:
                    batch.error("polling_timeout", "Stopped waiting locally; the cloud run may still be active. Resume or cancel this batch.")
                    batch.data["state"] = "interrupted"
                    batch.save()
                    return
                self.sleep(3)
        except ProviderError as exc:
            batch.error(exc.code, str(exc))
            batch.data["state"] = "interrupted"
            batch.save()

    def _collect(self, batch, client, cloud_status):
        limits = Limits(**batch.data["limits"])
        requested = set(batch.data["request"].get("urls", []))
        records = {job["job_id"]: job for job in batch.data["jobs"]}
        if batch.data["dataset_id"]:
            for item in client.iter_items(batch.data["dataset_id"], limits.max_results):
                try:
                    job = normalize_apify(item, utc_now(), batch.data["run_id"])
                except RecordError as exc:
                    batch.error(getattr(exc, "code", "actor_schema"), str(exc))
                    continue
                if requested and job["url"] not in requested:
                    batch.error("unexpected_job", "The provider returned a job outside the requested URLs.")
                    continue
                if batch.data["kind"] == "discover":
                    # Date-only source values cannot establish an exact posting hour.
                    # Missing dates stay unknown instead of becoming the fetch date.
                    job["posting_date_unverified"] = job["posted"] is None
                    if job["posted"]:
                        days = {"1d": 1, "7d": 7, "30d": 30}[limits.posted_within]
                        since = datetime.fromisoformat(batch.data["created_at"]).date() - timedelta(days=days)
                        if date.fromisoformat(job["posted"]) < since:
                            exclusion = {"job_id": job["job_id"], "url": job["url"], "reason": "outside_date_window"}
                            excluded = batch.data.setdefault("excluded_jobs", [])
                            if exclusion not in excluded:
                                excluded.append(exclusion)
                            continue
                existing = records.get(job["job_id"])
                if existing and existing.get("complete"):
                    continue
                if len(records) >= limits.max_results and not existing:
                    break
                records[job["job_id"]] = job
                batch.data["jobs"] = list(records.values())
                batch.save()  # Keep usable rows even when pagination is interrupted.
        elif cloud_status == "SUCCEEDED":
            batch.error("missing_dataset", "The completed run did not identify a result dataset.")
        if cloud_status != "SUCCEEDED":
            batch.error("cloud_" + str(cloud_status).lower(), "The cloud run ended before successful completion; available rows are partial results.")
        self._finish(batch, failed=cloud_status != "SUCCEEDED")

    def _finish(self, batch, failed=False):
        histories = {}
        for relative in ("jd-log.md", "scraper/screening-log.md"):
            path = batch.workspace / relative
            if path.is_file():
                histories[relative] = path.read_text(encoding="utf-8")
        for job in batch.data["jobs"]:
            job_id = re.escape(job["job_id"])
            job["history_sources"] = [name for name, content in histories.items()
                                      if re.search(r"(?<!\d)" + job_id + r"(?!\d)", content)]
            job["previously_seen"] = bool(job["history_sources"])
        complete = sum(bool(job.get("complete")) for job in batch.data["jobs"])
        incomplete = len(batch.data["jobs"]) - complete
        if complete:
            state = "partial" if failed or incomplete or batch.data["errors"] else "succeeded"
        elif failed or incomplete or batch.data["errors"]:
            state = "failed"
        else:
            state = "no_matches"
        batch.data["state"] = state
        batch.save()

    def _interrupt(self, batch):
        batch.data["state"] = ("interrupted" if batch.data.get("run_id")
                               else "unknown_start_outcome" if batch.data["paid_attempted"] else "interrupted")
        batch.save()

    def resume(self, path):
        batch = Batch.load(path)
        with batch_lock(batch):
            batch = Batch.load(path)  # A prior process may have just released the lock.
            if batch.data["state"] in TERMINAL:
                return batch
            if not batch.data.get("run_id"):
                if batch.data["paid_attempted"]:
                    raise WorkflowError("The paid start outcome is unknown. Inspect Apify Console; this command will not start another run.")
                raise WorkflowError("This batch stopped before any paid run. Its saved rows are available through show.")
            client = self.client(cleanup=True)
            batch.data["state"] = "running"
            # Resolved transient errors must not turn a subsequently complete run into a false failure.
            batch.data["previous_errors"] = batch.data.get("previous_errors", []) + batch.data["errors"]
            batch.data["errors"] = []
            batch.save()
            try:
                self._poll(batch, client)
            except KeyboardInterrupt:
                self._interrupt(batch)
        return batch

    def cancel(self, path):
        batch = Batch.load(path)
        with batch_lock(batch):
            batch = Batch.load(path)
            if batch.data["state"] in TERMINAL:
                return batch
            if not batch.data.get("run_id"):
                if batch.data["paid_attempted"]:
                    raise WorkflowError("Cannot confirm cancellation without a run ID. Inspect the unknown run in Apify Console.")
                batch.data["state"] = "cancelled"
                batch.save()
                return batch
            client = self.client(cleanup=True)
            try:
                run = client.get_run(batch.data["run_id"])
                if run.get("status") not in CLOUD_TERMINAL:
                    run = client.abort(batch.data["run_id"])
                self._remember_run(batch, run)
                batch.data["state"] = "running"
                batch.save()
                self._poll(batch, client)
                if batch.data["cloud_status"] == "ABORTED" and batch.data["state"] in TERMINAL:
                    batch.data["state"] = "cancelled"
                    batch.save()
            except ProviderError as exc:
                batch.error(exc.code, str(exc))
                batch.data["state"] = "interrupted"
                batch.save()
            except KeyboardInterrupt:
                self._interrupt(batch)
        return batch
