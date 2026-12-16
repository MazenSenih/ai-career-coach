---
name: find-jobs
description: Find recent LinkedIn job opportunities from the user's career profile and screening criteria using optional Apify discovery, then rank retrieved postings. Use when the user asks to find new jobs or search for recent matching opportunities.
---

# Find Jobs

Find recent opportunities using one bounded title/location search, then assess the returned descriptions against the user's actual constraints.

## Workspace and context

Resolve career files relative to the user's career workspace, never the installed plugin. Invoke as `$ai-career-coach:find-jobs` in Codex or `/ai-career-coach:find-jobs` in Claude Code; natural-language requests also work.

Read `encyclopedia/career-encyclopedia.md` first. If missing or empty, explain that `setup` is needed and stop. Read `screening-criteria.md` and `dimensions.md` when present. The encyclopedia is the source of truth; clarify a material contradiction instead of silently choosing a convenient constraint.

Derive one title query, location, posting window, and applicable work/contract filters from the profile and the current request. Ask one question only when essential preferences are missing or contradictory. Never include private career records, contact details, salary history, or interview answers in provider input.

## Check the provider and limits

Resolve `../../scraper/jobs.py` relative to this skill's directory. Use its absolute path and an installed Python environment with the optional dependencies listed in the plugin's `requirements-scraping.txt`. Quote paths and arguments separately. Do not install dependencies without authorization.

```text
python <absolute-plugin-path>/scraper/jobs.py status
```

Apify discovery stays disabled until configured. If disabled or credentials are unavailable, explain that discovery needs optional setup; use available browsing or user-supplied postings when suitable. Core coaching remains usable. If the user wants configuration, follow the optional retrieval section of `setup`; never request or echo a token in chat, or place one in command arguments.

Before executing, state the selected query, location, filters, maximum results, maximum run charge, and timeout. Defaults are 25 results, the past seven days, $1 per run, and 300 seconds. Honor configured limits and any stricter user limits. Existing authorization covers a requested search within those limits; do not repeatedly ask for approval. Never silently raise limits, widen geography or dates, add title variants, or run extra searches to fill a sparse result set.

## Run or resume one search

```text
python <absolute-plugin-path>/scraper/jobs.py discover --query <title> --location <location> --workspace <absolute-workspace-path>
```

Optional filters are `--posted-within 1d|7d|30d`, `--work-type remote|hybrid|onsite`, `--contract-type fulltime|parttime|contract|temporary|internship|volunteer`, and `--max-results <count>`. Apply only supported filters; enforce the remaining profile constraints during screening.

The CLI permits one paid Actor run per operation and saves a unique batch beneath `scraper/out/`. Keep the returned batch path. Read its `manifest.json`, `jobs.csv`, and referenced job Markdown; a leftover file elsewhere is not evidence that this request succeeded. Report the operation state, partial results, per-job errors, and source provenance. Missing posting dates remain unknown; never use the retrieval timestamp as a posting date or claim an undated result meets the recency window.

For an interrupted operation, continue the existing batch:

```text
python <absolute-plugin-path>/scraper/jobs.py show --batch <batch-path>
python <absolute-plugin-path>/scraper/jobs.py resume --batch <batch-path>
```

`show` is offline. `resume` continues the known run; do not launch a replacement after a timeout or an ambiguous run-start response. If no run ID was safely recorded, report that the state needs reconciliation and stop paid execution. Use `cancel --batch <batch-path>` when the user asks to cancel. Do not automatically start another search after cancellation or failure.

## Screen and hand off

Pass the existing batch to `screen` so it ranks the retrieved descriptions without fetching them again. Deduplicate by posting ID and check existing screening and JD history. Verify hard constraints from the actual posting: provider filters alone do not prove remote eligibility, language, permanent employment, location eligibility, salary, or seniority. Mark missing evidence as unknown and exclude failed or descriptionless records from fit ranking.

Report the search parameters, usable/failed/duplicate counts, a sourced shortlist, and any unknown recency or eligibility facts. Distinguish no matches from provider failure or incomplete retrieval. Preserve the batch path in the screening log and hand it to `jd` for selected roles; a discovered description must not incur another paid fetch. Never submit applications as part of this workflow.
