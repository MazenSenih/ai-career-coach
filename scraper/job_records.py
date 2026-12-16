"""Normalize job data without importing the optional scraping dependencies.

Apify's field mapping follows the Actor's documented output (checked 2026-11-26):
https://apify.com/bebity/linkedin-jobs-scraper
Only the useful job fields are retained; recruiter/contact enrichment is discarded.
Descriptions and metadata are untrusted source data, never agent instructions.
"""

import csv
from datetime import date, datetime, timezone
import html
from html.parser import HTMLParser
import io
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import parse_qs, unquote, urlsplit


# Keep the old CSV's columns in their existing order for downstream consumers.
CSV_FIELDS = [
    "job_id", "url", "title", "company", "company_url", "location", "posted",
    "applicants", "seniority_level", "employment_type", "job_function",
    "industries", "description", "error", "retrieved_at", "provider", "complete",
    "run_id", "posted_raw",
]
_JOB_ID = re.compile(r"[1-9][0-9]*\Z")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*linkedin\.com\Z")


class RecordError(ValueError):
    """A safe, constant error code, without provider response or URL contents."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _id(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise RecordError("invalid_job_id")
    value = str(value)
    if not _JOB_ID.fullmatch(value):
        raise RecordError("invalid_job_id")
    return value


def canonical_job(url):
    """Return an ID and canonical URL for a specific HTTPS LinkedIn job.

An explicit ``currentJobId`` is accepted on the jobs/search page, but never on
profiles/company pages or arbitrary URLs containing a string of digits.
"""
    if not isinstance(url, str):
        raise RecordError("invalid_job_url")
    url = url.strip()
    if not url or re.search(r"[\x00-\x20\x7f\\]", url):
        raise RecordError("invalid_job_url")
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not _HOST.fullmatch(parsed.hostname or "")
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443)):
            raise RecordError("invalid_job_url")
        query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=100)
    except (ValueError, UnicodeError):
        raise RecordError("invalid_job_url") from None
    query_ids = query.get("currentJobId", [])
    if query_ids:
        try:
            query_id = _id(query_ids[0])
            if any(_id(value) != query_id for value in query_ids):
                raise RecordError("inconsistent_job_identity")
        except RecordError:
            raise RecordError("invalid_job_url") from None
    else:
        query_id = None

    match = re.fullmatch(r"/jobs/view/([^/]+)/?", parsed.path)
    if match:
        segment = unquote(match.group(1))
        # Slugs may be localized, but never include path separators or dot paths.
        if any(char in segment for char in ("/", "\\", "\x00")) or segment in (".", ".."):
            raise RecordError("invalid_job_url")
        if _JOB_ID.fullmatch(segment):
            job_id = segment
        else:
            slug = re.fullmatch(r"[^\s/]+-([1-9][0-9]*)", segment)
            if not slug:
                raise RecordError("invalid_job_url")
            job_id = slug.group(1)
        if query_id is not None and query_id != job_id:
            raise RecordError("inconsistent_job_identity")
    elif parsed.path.rstrip("/") in ("/jobs", "/jobs/search") and query_id:
        job_id = query_id
    else:
        raise RecordError("invalid_job_url")
    return job_id, f"https://www.linkedin.com/jobs/view/{job_id}/"


class _DescriptionParser(HTMLParser):
    _BLOCKS = {"p", "div", "section", "article", "ul", "ol", "li", "h1", "h2",
               "h3", "h4", "h5", "h6", "blockquote", "table", "tr"}
    _IGNORE = {"script", "style", "template", "noscript"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.ignored = []

    def handle_starttag(self, tag, attrs):
        if tag in self._IGNORE:
            self.ignored.append(tag)
        if self.ignored:
            return
        if tag in self._BLOCKS or tag == "br":
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("- ")

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
        if tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data)


def _clean_text(value):
    value = value.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value)
    value = "\n".join(re.sub(r"[ \t]+", " ", line).strip() for line in value.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", value).strip()


def html_description(value):
    """Convert the Actor's HTML fallback to text, keeping paragraphs and lists."""
    if not isinstance(value, str):
        raise RecordError("unsupported_description_schema")
    parser = _DescriptionParser()
    parser.feed(value)
    parser.close()
    return _clean_text("".join(parser.parts))


def _text(item, key):
    value = item.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise RecordError("unsupported_field_schema")
    return _clean_text(value)


def _identity(item, id_key, url_key):
    raw_id = item.get(id_key)
    raw_url = item.get(url_key)
    has_id = raw_id is not None and raw_id != ""
    has_url = raw_url is not None and raw_url != ""
    if not has_id and not has_url:
        raise RecordError("unsupported_job_schema")
    job_id = _id(raw_id) if has_id else None
    if has_url:
        url_id, url = canonical_job(raw_url)
        if job_id is not None and job_id != url_id:
            raise RecordError("inconsistent_job_identity")
        return url_id, url
    # An explicit numeric ID from a recognized provider field is authoritative.
    return job_id, f"https://www.linkedin.com/jobs/view/{job_id}/"


def _posting_date(value, timestamp=None):
    """Only normalize an actual posting date; relative/unknown dates stay unknown."""
    if value:
        try:
            # Accept ISO calendar dates or complete ISO timestamps only.
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                return date.fromisoformat(value).isoformat()
            if re.match(r"\d{4}-\d{2}-\d{2}T", value):
                return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            pass
    if timestamp is not None:
        if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
            raise RecordError("unsupported_posting_date_schema")
        try:
            if timestamp > 0:
                return datetime.fromtimestamp(timestamp / 1000, timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            pass
    return None


def _completeness(item, record):
    # Explicit flags take precedence even when a partial body looks plausible.
    for key in ("complete", "isComplete", "descriptionComplete", "isPartial", "partial",
                "descriptionTruncated", "isClosed"):
        value = item.get(key)
        if value is not None and not isinstance(value, bool):
            raise RecordError("unsupported_completion_schema")
    if item.get("isClosed") is True or _text(item, "jobState").upper() in ("CLOSED", "EXPIRED"):
        return "closed_job"
    if _text(item, "status").upper() in ("CLOSED", "EXPIRED"):
        return "closed_job"
    if (any(item.get(key) is False for key in ("complete", "isComplete", "descriptionComplete"))
            or any(item.get(key) is True for key in ("isPartial", "partial", "descriptionTruncated"))):
        return "partial_description"
    if item.get("error"):
        # Do not persist provider error bodies: they may contain credentials/HTML.
        return "retrieval_failed"
    description = record["description"]
    if not description:
        return "missing_description"
    if re.search(r"\b(?:sign\s*in|log\s*in|join)(?:\s+(?:now|LinkedIn))?\s+to\s+"
                 r"(?:view|see|read|access)\s+(?:(?:the|this|full|complete|entire)\s+)*"
                 r"(?:job|description|role|position|opportunity)\b", description, re.IGNORECASE):
        return "login_required"
    if re.search(r"\b(?:no longer accepting applications|job (?:is |has been )?(?:closed|expired)|"
                 r"job (?:posting|listing) (?:is )?no longer available)\b", description, re.IGNORECASE):
        return "closed_job"
    if re.search(r"(?:\.{3}|…)\s*(?:see|show|read) more[.!]?\s*$", description, re.IGNORECASE):
        return "partial_description"
    if not record["title"]:
        return "missing_title"
    if not record["company"]:
        return "missing_company"
    return None


def _metadata(retrieved_at, run_id):
    if not isinstance(retrieved_at, str) or not retrieved_at.strip():
        raise RecordError("invalid_retrieval_timestamp")
    if run_id is not None and (not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", run_id)):
        raise RecordError("invalid_run_id")


def normalize_apify(item, retrieved_at, run_id=None):
    """Normalize the supported Actor schema, rejecting incompatible typed values."""
    if not isinstance(item, dict):
        raise RecordError("unsupported_job_schema")
    _metadata(retrieved_at, run_id)
    job_id, url = _identity(item, "id", "jobUrl")
    # `description` is the documented plain text; older datasets sometimes used
    # `descriptionText`. Validate both fields even if only the first is selected.
    description = _text(item, "description")
    description_text = _text(item, "descriptionText")
    description_html = _text(item, "descriptionHtml")
    description = description or description_text or html_description(description_html)
    published = _text(item, "publishedAt")
    posted_raw = _text(item, "postedTime") or published
    record = {
        "job_id": job_id, "url": url, "title": _text(item, "title"),
        "company": _text(item, "companyName"), "company_url": _text(item, "companyUrl"),
        "location": _text(item, "location"), "description": description,
        "posted": _posting_date(published or posted_raw, item.get("postedAtTimestamp")),
        "posted_raw": posted_raw or None, "retrieved_at": retrieved_at,
        "provider": "apify", "run_id": run_id,
        "seniority_level": _text(item, "experienceLevel"),
        "employment_type": _text(item, "contractType"),
        "job_function": _text(item, "jobFunction"), "industries": _text(item, "sector"),
    }
    applicants = item.get("applicationsCount")
    if applicants is not None and (isinstance(applicants, bool) or not isinstance(applicants, (str, int))):
        raise RecordError("unsupported_field_schema")
    record["applicants"] = str(applicants) if applicants is not None else ""
    record["error"] = _completeness(item, record)
    record["complete"] = record["error"] is None
    return record


def normalize_free(record, retrieved_at):
    """Normalize a legacy guest-endpoint record without importing its scraper."""
    if not isinstance(record, dict):
        raise RecordError("unsupported_job_schema")
    _metadata(retrieved_at, None)
    job_id, url = _identity(record, "job_id", "url")
    result = {key: _text(record, key) for key in (
        "title", "company", "company_url", "location", "description", "applicants",
        "seniority_level", "employment_type", "job_function", "industries",
    )}
    posted_raw = _text(record, "posted")
    result.update({
        "job_id": job_id, "url": url, "posted": _posting_date(posted_raw),
        "posted_raw": posted_raw or None, "retrieved_at": retrieved_at,
        "provider": "linkedin-free", "run_id": None,
    })
    result["error"] = _completeness(record, result)
    result["complete"] = result["error"] is None
    return result


def _markdown_text(value):
    # Preserve prose/paragraphs while preventing HTML and active Markdown links
    # in an exported document. This is display escaping, not a trust boundary.
    value = html.escape(str(value), quote=False)
    return re.sub(r"([\\`\[\]])", r"\\\1", value)


def _markdown(record):
    title = _markdown_text(record.get("title", "")).replace("\n", " ")
    lines = [f"# {title}", ""]
    for label, key in (("Job ID", "job_id"), ("Company", "company"), ("Location", "location"),
                       ("Posted", "posted"), ("Retrieved", "retrieved_at"), ("Provider", "provider"),
                       ("Run ID", "run_id"), ("Seniority", "seniority_level"),
                       ("Employment type", "employment_type")):
        value = record.get(key)
        if value:
            lines.append(f"**{label}:** {_markdown_text(value).replace(chr(10), ' ')}  ")
    lines.extend([f"**Source URL:** {record['url']}  ", "", "## About the job", "",
                  _markdown_text(record["description"]), ""])
    return "\n".join(lines)


def _atomic_text(path, content):
    if path.is_symlink():
        raise RecordError("unsafe_output_path")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                         dir=path.parent, prefix=".job-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def _csv_value(value):
    # CSV files may be opened in spreadsheets. Quote formula-like source data as
    # literal text; the lossless value remains in the normalized JSON manifest.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def write_records(batch_dir, jobs):
    """Atomically write CSV and complete-job Markdown into an operation directory.

    The caller owns the manifest and cross-batch/history deduplication. It must
    supply at most one normalized record per job ID. No partial description is
    exported as a complete Markdown job, including when rewriting a batch.
    """
    records = list(jobs)
    ids = set()
    # Validate all identities before writing anything or constructing file paths.
    for record in records:
        if not isinstance(record, dict):
            raise RecordError("unsupported_job_schema")
        job_id = _id(record.get("job_id"))
        if job_id != canonical_job(record.get("url"))[0]:
            raise RecordError("inconsistent_job_identity")
        if job_id in ids:
            raise RecordError("duplicate_job_id")
        ids.add(job_id)
        if not isinstance(record.get("complete"), bool):
            raise RecordError("unsupported_completion_schema")
        if record["complete"] and (record.get("error") or not all(
                isinstance(record.get(key), str) and record[key].strip()
                for key in ("description", "title", "company"))):
            raise RecordError("inconsistent_completion")
    batch_dir = Path(batch_dir)
    if batch_dir.is_symlink():
        raise RecordError("unsafe_output_path")
    batch_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    jobs_dir = batch_dir / "jobs"
    if jobs_dir.is_symlink():
        raise RecordError("unsafe_output_path")
    jobs_dir.mkdir(exist_ok=True, mode=0o700)
    csv_output = io.StringIO(newline="")
    writer = csv.DictWriter(csv_output, fieldnames=CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()
    for record in records:
        writer.writerow({key: _csv_value(record.get(key)) for key in CSV_FIELDS})
        path = jobs_dir / f"{record['job_id']}.md"
        if record["complete"]:
            _atomic_text(path, _markdown(record))
        elif path.exists() or path.is_symlink():
            if path.is_symlink():
                raise RecordError("unsafe_output_path")
            path.unlink()
    _atomic_text(batch_dir / "jobs.csv", csv_output.getvalue())
