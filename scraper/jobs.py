#!/usr/bin/env python3
"""Optional LinkedIn fetching/discovery; JSON on stdout, progress on stderr."""

import argparse
import getpass
import json
import os
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scraper.apify_provider import ProviderError
from scraper.job_records import RecordError
from scraper.job_workflow import Batch, JobWorkflow, WorkflowError
from scraper.provider_config import (
    ConfigError, Limits, config_path, delete_token, get_token,
    load_settings, save_settings, set_token,
)


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    configure = commands.add_parser("configure", help="Enable Apify with explicit saved limits; run privately in your terminal")
    configure.add_argument("--env-token", action="store_true", help="Use APIFY_TOKEN instead of prompting for OS credential storage")
    configure.add_argument("--max-results", type=int)
    configure.add_argument("--max-charge-usd", type=float)
    configure.add_argument("--timeout-seconds", type=int)
    configure.add_argument("--posted-within", choices=("1d", "7d", "30d"))
    commands.add_parser("status", help="Show nonsecret configuration without accessing credentials")
    commands.add_parser("disconnect", help="Disable Apify and remove its saved OS credential")
    fetch = commands.add_parser("fetch", help="Fetch supplied LinkedIn job links, free first")
    fetch.add_argument("--url", action="append", default=[])
    fetch.add_argument("--input", type=Path, help="Text file with one job URL per line")
    fetch.add_argument("--workspace", type=Path, required=True)
    fetch.add_argument("--batch", type=Path, help="Reuse complete jobs from this existing batch before networking")
    fetch.add_argument("--max-results", type=int, help="May lower, but not raise, the saved limit")
    discover = commands.add_parser("discover", help="Find recent LinkedIn jobs for one title/location search")
    discover.add_argument("--query", required=True)
    discover.add_argument("--location", required=True)
    discover.add_argument("--workspace", type=Path, required=True)
    discover.add_argument("--max-results", type=int, help="May lower, but not raise, the saved limit")
    discover.add_argument("--posted-within", choices=("1d", "7d", "30d"))
    discover.add_argument("--work-type", action="append", choices=("remote", "hybrid", "onsite"))
    discover.add_argument("--contract-type", action="append",
                          choices=("fulltime", "parttime", "contract", "temporary", "internship", "volunteer"))
    for command, help_text in (
            ("resume", "Read/poll the existing paid run; never start another run"),
            ("cancel", "Request cancellation and verify the cloud run's status"),
            ("show", "Read saved jobs and state offline, with no network or credentials")):
        commands.add_parser(command, help=help_text).add_argument("--batch", type=Path, required=True)
    return result


def emit(value):
    print(json.dumps(value, ensure_ascii=False, allow_nan=False))


def configure(args):
    settings = load_settings()
    values = dict(settings["limits"])
    for name in ("max_results", "max_charge_usd", "timeout_seconds", "posted_within"):
        if getattr(args, name) is not None:
            values[name] = getattr(args, name)
    limits = Limits(**values)
    if args.env_token:
        if "APIFY_TOKEN" not in os.environ:
            raise ConfigError("Set APIFY_TOKEN in your private local environment before using --env-token.")
        get_token()  # Validate the environment override; never echo it.
    else:
        if not sys.stdin.isatty():
            raise ConfigError("Run configure yourself in an interactive terminal for hidden key entry, or use --env-token. Never paste the key into chat.")
        set_token(getpass.getpass("Apify API token (hidden; stored in your OS credential store): "))
    save_settings(True, limits)
    return {"enabled": True, "limits": limits.to_dict(), "config": str(config_path()),
            "credential_source": "environment" if args.env_token else "os_credential_store",
            "environment_override_present": bool(os.environ.get("APIFY_TOKEN")),
            "note": "Configuration saved. No paid run or credentialed smoke test was performed."}


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "configure":
            emit(configure(args))
            return 0
        if args.command == "status":
            emit({**load_settings(), "config": str(config_path()),
                  "environment_override_present": bool(os.environ.get("APIFY_TOKEN")),
                  "note": "Credential storage and account access were not probed."})
            return 0
        if args.command == "disconnect":
            settings = load_settings()
            save_settings(False, Limits(**settings["limits"]))
            warning = None
            try:
                delete_token()
            except ConfigError as exc:
                warning = str(exc)
            emit({"enabled": False, "stored_credential_removed": warning is None,
                  "warning": warning, "environment_override_present": bool(os.environ.get("APIFY_TOKEN")),
                  "note": "Apify is disabled. Environment variables are not removed; unset APIFY_TOKEN yourself if needed."})
            return 1 if warning else 0
        if args.command == "show":
            batch = Batch.load(args.batch)
            emit({**batch.summary(), "jobs": batch.data["jobs"]})
            return 0
        workflow = JobWorkflow()
        if args.command == "fetch":
            urls = list(args.url)
            if args.input:
                for line in args.input.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        urls.append(line)
            batch = workflow.fetch(urls, args.workspace, reuse=args.batch, max_results=args.max_results)
        elif args.command == "discover":
            contracts = [{"fulltime": "full-time", "parttime": "part-time"}.get(value, value)
                         for value in args.contract_type or []]
            batch = workflow.discover(args.query, args.location, args.workspace,
                max_results=args.max_results, posted_within=args.posted_within,
                work_types=args.work_type, contract_types=contracts)
        elif args.command == "resume":
            batch = workflow.resume(args.batch)
        else:
            batch = workflow.cancel(args.batch)
        emit(batch.summary())
        return 0 if batch.data["state"] in ("succeeded", "no_matches", "cancelled") else 1
    except (ConfigError, WorkflowError, RecordError, ProviderError) as exc:
        emit({"error": getattr(exc, "code", "configuration_or_input"), "message": str(exc)})
        return 2
    except (OSError, UnicodeError):
        emit({"error": "filesystem", "message": "Cannot read or write the selected local files. Check the workspace path and permissions."})
        return 2
    except (KeyboardInterrupt, EOFError):
        emit({"error": "interrupted", "message": "Interrupted. Inspect the existing batch before starting another request."})
        return 130


if __name__ == "__main__":
    sys.exit(main())
