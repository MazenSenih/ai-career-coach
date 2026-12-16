# Contributing

AI Career Coach keeps one set of workflows for Claude Code and Codex. Edit `skills/<name>/SKILL.md` once for both hosts. Codex presentation metadata lives in each skill's `agents/openai.yaml`; plugin metadata lives in `.claude-plugin/plugin.json` and `.codex-plugin/plugin.json`. Keep the plugin name and release version aligned.

The existing `.claude-plugin/marketplace.json` is the shared installation catalog. Codex supports this legacy marketplace format, so a second catalog or duplicated skill tree is unnecessary.

## Automated checks

Use Python 3.10 or newer in a development virtual environment:

```bash
python3 -m venv .venv
. .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
python scripts/validate_plugin.py
python -m unittest discover -s tests
```

CI runs the same checks on pushes and pull requests. They validate package structure, metadata, references, and offline retrieval behavior. They do not prove the quality of coaching responses, browser access, PDF rendering, live Actor compatibility or charges, or host interaction behavior. Install `requirements-scraping.txt` in the development environment when running retrieval integration checks; core coaching does not require these optional dependencies.

When Claude Code is installed, also run:

```bash
claude plugin validate .claude-plugin/plugin.json
claude plugin validate .claude-plugin/marketplace.json
```

Install from the checkout using the README's development instructions and start a new session. Use a temporary workspace and synthetic career details for smoke tests; never add real career information or authenticated scraper output to a fixture or pull request.

## Manual smoke tests

Run these in both hosts. Use the skill picker or Codex `$ai-career-coach:skill-name` syntax; Claude plugin commands use `/ai-career-coach:skill-name`.

| Scenario | Expected result |
|---|---|
| Discover the plugin | All eight skills appear: setup, dimensions, find-jobs, screen, jd, cv, cover-letter, add-to-encyclopedia |
| Fresh setup with a sample CV | Workspace folders, an encyclopedia, and the current host's instruction file are created outside the plugin cache |
| Setup twice with existing custom instructions | Existing instructions, encyclopedia entries, dimensions, and log rows survive; one managed Career Coach section remains |
| Switch hosts in the same workspace | Each host can use the same encyclopedia and analyses; setup preserves the other host's instruction file |
| Add conflicting career details | Existing facts survive; contradictions are flagged for clarification rather than silently replaced |
| Create/refine dimensions | Weights and scoring anchors are saved, then used by JD analysis |
| JD without an encyclopedia | Explain the missing prerequisite and request setup; do not fabricate a profile |
| JD with an unknown qualification | Show qualification evidence; ask one question at a time; distinguish personal work from team oversight |
| JD with browsing unavailable | Analyze supplied text, disclose missing research, and avoid invented company facts |
| Batch-screen from a separate workspace | Locate the installed retrieval CLI; write a unique batch to the workspace; report failures and repeats |
| A failed scrape with an older Markdown result present | Inspect the current manifest and CSV error; never analyze stale output as a successful fetch |
| Apify disabled or native credential store unavailable | Core coaching and free retrieval still work; token setup stays private; no plaintext fallback |
| Optional provider setup | User runs hidden token entry in their own terminal; status reports nonsecret settings; no token appears in chat or artifacts |
| Find recent jobs from an existing profile | Derive one title/location query, show limits, and verify hard constraints from returned descriptions |
| Discovery to screen to JD | Reuse the same batch and descriptions without a new provider run |
| Partial results or unknown posting dates | Report completeness and failures; never replace a posting date with retrieval time |
| Interrupted run or ambiguous start | Resume a known run; do not automatically create a replacement paid run |
| User cancels a known run | Use its saved run ID; retain provenance and explain any partial results |
| CV / cover letter without an analysis | Request or complete a JD analysis before drafting |
| CV / cover letter for a selected role | Use the selected analysis and confirmed profile details; preserve prior files and application statuses |
| PDF tool unavailable | Deliver Markdown and styled HTML with print instructions; do not claim a PDF exists |

Run real LinkedIn retrieval only when needed to check the integration; respect default pacing and stop on access restrictions. The scraper's network behavior is separate from the metadata checks. Check PDF output on each supported operating system before claiming that platform has been tested.

## v1.2.0 release gate

Keep both manifests at v1.1.0 until offline checks and a small credentialed smoke test pass. Configure a test token privately in the user's own terminal or secret manager; never request it in a host conversation or include it in fixtures, command arguments, logs, or captured output.

In both host workflows, use a temporary workspace with synthetic career details. Verify one URL retrieval with an Apify fallback, one recent-job search, the current Actor input/output contract, actual charges and cap behavior, and resuming the same known run. Check that screening and analysis reuse saved descriptions without an additional paid fetch. Record nonsecret results and distinguish verified behavior from checks still pending. Missing credentials leave this gate pending; mocked tests are not a substitute for live charge verification.

## Pull requests

Describe the user-visible change, how both hosts were checked, and any untested behavior. Keep new host support additive, preserve Max's authorship and existing contributors' history, and avoid changing unrelated coaching features in a packaging change.
