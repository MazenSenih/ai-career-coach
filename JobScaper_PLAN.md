# Optional LinkedIn automation for AI Career Coach

## Summary

Build this **inside the existing plugin**, with **Codex/Claude chat as the interface** and a small Python CLI underneath.

This extends the existing profile, screening, and analysis workflows without creating another application users must manage. Keep retrieval in a separate module so a future standalone app can reuse it.

The current plugin already fetches LinkedIn URLs. This feature adds optional Apify fallback and discovery of recent jobs. The first release supports LinkedIn and on-demand requests; scheduling, other boards, and a separate graphical interface remain future work.

## User experience

- **One-time setup:** offer optional Apify configuration during setup and through a dedicated configuration command. Users supply their own account and API key.
- **Analyze a link:** try the existing free scraper first. If it cannot retrieve the requested description, use Apify when enabled. Preserve pasted text as a fallback.
- **Screen several links:** fetch and rank the supplied postings, reporting failures individually.
- **Find new opportunities:** add `find-jobs`, invoked naturally or as `$ai-career-coach:find-jobs` in Codex and `/ai-career-coach:find-jobs` in Claude.
- **Reuse results:** discovered descriptions feed directly into screening and subsequent full analysis without another paid fetch.

For example: “Find recent senior backend jobs matching my profile in Germany.”

Derive search terms from the career encyclopedia and screening criteria. Ask only when essential preferences are missing or contradictory. Show the search parameters and limits before execution without requiring repeated approval.

## Implementation

**Retrieval and interfaces**

- Add a shared Python retrieval module and CLI supporting configuration, provider status/disconnection, URL fetching, discovery, run resumption, and cancellation.
- Keep the existing scraper command compatible. Update `jd` and `screen` to use the shared retrieval path; let `screen` also consume an existing fetched batch.
- Use the Apify REST API initially. This gives both hosts the same normalization, limits, and recovery behavior without requiring separate MCP configuration.
- Support one Actor: `bebity/linkedin-jobs-scraper`, whose documented inputs cover individual URLs and filtered searches. Disable company-profile and contact enrichment. Use its latest build, record the returned build identifier, and report incompatible output changes explicitly. [Actor inputs](https://apify.com/bebity/linkedin-jobs-scraper/input-schema)
- Normalize results into job ID, canonical URL, title, company, location, full description, posting date when available, retrieval timestamp, provider, and completeness status.
- Save each operation in a unique workspace batch directory, retaining CSV and Markdown output plus a JSON manifest containing provenance, errors, and run state. Never save career data inside the installed plugin.

**Credentials and optional behavior**

- Provide a user-run terminal command with hidden key entry. Store the token through Python `keyring`, allowing native macOS Keychain, Windows Credential Locker, and Linux Secret Service/KWallet backends. [Keyring documentation](https://keyring.readthedocs.io/en/latest/)
- Support `APIFY_TOKEN` as an override. If native storage is unavailable, explain this alternative; never silently use plaintext storage.
- Store enabled status and limits in the operating system’s per-user application configuration directory, outside the repository.
- Never request the key in chat or include it in command arguments, logs, job files, or Actor input. Send authentication through the HTTP authorization header.
- Apify remains disabled until configured. Existing coaching and free retrieval continue working without its optional dependencies.
- Send Apify only job URLs and necessary search filters. Keep career documents and fit evaluation within the existing host workflow.

**Limits and recovery**

- Default to **25 results**, **the past seven days**, **a $1 maximum run charge**, and **a five-minute cloud timeout**. Setup lets users change these limits; the assistant cannot silently raise them.
- Allow one paid Actor run per operation. Discovery uses one title/location query; detail batches contain only individual job URLs, bounded by the configured count. Do not automatically expand searches to fill missing results.
- Enforce Actor result limits and the applicable platform spending limit; never leave Actor defaults unlimited. Verify the selected pricing model’s cap behavior before release. [Apify run options](https://docs.apify.com/api/v2/actors-runs-post)
- Checkpoint before starting a run, retain its ID, poll asynchronously, and retrieve paginated results. Resume known runs instead of launching replacements.
- Retry reads with bounded backoff. An ambiguous run-start response must not trigger another paid run automatically.
- Distinguish no matches, incomplete results, authentication failures, exhausted credits, and retrieval failures. Missing posting dates remain unknown.
- Deduplicate by LinkedIn job ID and compare against existing screening/analysis history. Rank from retrieved descriptions; provider filters alone do not establish job suitability.

## Verification and release

- Test free-first routing, disabled-provider behavior, credential precedence, unavailable credential stores, and secret redaction.
- Test Actor request mapping, total result limits, spending options, polling, cancellation, pagination, interrupted-run recovery, and ambiguous starts.
- Test duplicate postings, missing descriptions/dates, partial batches, malformed responses, and reuse of fetched descriptions without new charges.
- Run package validation and the existing suite; update the skill inventory, host metadata, setup guidance, README, privacy documentation, and roadmap.
- Before release, complete a small credentialed smoke test covering one URL, one recent-job search, actual charges, and resuming the same run in both host workflows.
- Release as **v1.2.0** after those checks pass.

Success means an enabled user can supply a LinkedIn link or request recent matching jobs, receive sourced descriptions and screening results, and stay within configured limits without copying job text manually.
