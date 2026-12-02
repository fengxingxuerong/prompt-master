# PromptMaster

**[中文](README.md) · [Releases](https://github.com/fengxingxuerong/prompt-master/releases)**

> **Audit first, optimize second; the scoring loop is experimental.** Zero-call checks find
> deterministic defects before you spend anything. Scoring/iteration runs inside an experimental
> harness that plainly says whether its ruler can be trusted — it does not dress up an
> uncalibrated Δ as evidence of quality. Output: final prompt + delivery report (Markdown) +
> optional `SKILL.md` + machine-readable JSON.

**This is not a prompt polisher.** Ranked by cost, it does exactly three things:

![Zero-call prompt audit: the same prompt trips `suppressive_rule` before the fix (exit 1) and comes back clean after it (exit 0)](docs/assets/check-demo.png)

**Audit first, then optimize.** The image above is **real terminal output** from `prompt-master check`:
not a single character changed, not a single cent spent, no network access — it tells you whether this
prompt is going to misbehave before you pay for anything.

| What you want | Command | Cost |
|---|---|---|
| Audit an existing prompt | `run.py check --prompt-file x.md` | Zero calls, zero network. Exit 1 on findings |
| Block only *newly introduced* defects in CI | `run.py gate` | Zero calls. Compares against git baseline |
| Run the full loop: generate → cases → execute → judge → revise | `run.py --task "…"` | Costs money. Run `--preflight` first |

> ⚠️ **The scoring loop (`--task` full loop) is experimental.** On 23 owner anchors (2026-12-02),
> judge/human pass agreement had a negative κ — near random; reports say "Δ untrustworthy" outright.
> Use it to generate and revise prompts, **not** as evidence that Δ proves an improvement.
> The stable channel is zero-call `run.py check` / `gate` / `diff`; spot-check the final prompt by hand.

**Pick your entry** — one row is enough, no need to read the rest:

| Your situation | Use | Cost |
|---|---|---|
| You already have a draft, want obvious defects first | `run.py check --prompt-file x.md` | **zero calls, offline** |
| Block only *newly introduced* defects in **your own repo's** CI | `run.py diff --base-ref origin/main x.md` | **zero calls** |
| Know the call budget before spending | `run.py --dry-run --task "…"` | **zero calls** |
| Compare prompt drafts and target models on one fixed exam | `run.py experiment matrix.json --dry-run` | free estimate; billed execution with per-cell isolation, provenance, and Markdown/CSV summaries |
| First real run — check the endpoint is alive | `run.py --preflight` | a few calls |
| Run the full loop in a terminal | `run.py --task "…"` (interactive: quotes first, asks y/N) | billed |
| Long run without holding a terminal | `python run_server.py` + `run.py submit --task "…"`, then `run.py wait <run_id>` | billed |
| Let another agent drive it | MCP: `python -m pm.mcp_server` (stdio) | both |
| Use it as a skill inside a coding agent (Claude Code / Codex / Cursor…) | `npx skills add https://github.com/fengxingxuerong/prompt-master --skill prompt-master`, or `/plugin marketplace add fengxingxuerong/prompt-master` then `/plugin install prompt-master@prompt-master-tools` | read-only checks by default |
| Gate every PR on *newly introduced* defects only | GitHub Action: `uses: fengxingxuerong/prompt-master@main` + `with: paths: prompts/*.md` | **zero calls** |
| Not a command-line person | `run.py panel` (browser) / `run.py desktop` (native, optional extra) | generation billed |

## 30-second quickstart

```bash
pip install -r requirements.txt          # Python >= 3.11
python run.py --selftest                 # no API key: proves the code runs, not that it works
python run.py check --prompt-file my_prompt.md   # free, offline; decide later whether to spend
```

Real run (set `PM_API_KEY`, see `.env.example`):

```bash
python run.py --preflight                # smoke-test every role before burning budget
python run.py --task "analyze sales data" --fast      # first run: 12-22 calls / a few minutes
python run.py --task "analyze sales data" --target-model deepseek-v3   # full loop: 45-102 calls
python run.py --task "…" --prompt-file my_prompt.md   # improve your own draft; Δ = vs. your version
```

> ⚠️ `--task` has a **4-character minimum**: copying the placeholder `--task "..."` (3 chars)
> or `--task "…"` (1 char) exits with code 2 ("task length must be 4-8000 chars") —
> which looks like a config error but is an argument error.

**Beginners only need these 3 variables** (copy `.env.example` to `.env`, leave the rest at default):

| Variable | Set it to | Get it from |
|---|---|---|
| `PM_PROVIDER` | `openai` (default; DeepSeek / Qwen / vLLM compatible) or `anthropic` | depends on your provider |
| `PM_API_KEY` | your provider's API key (`sk-…`) | the provider's console: OpenAI / DeepSeek / Qwen / OpenRouter… |
| `PM_BASE_URL` | the provider's API base, e.g. `https://api.deepseek.com/v1`, `https://api.openai.com/v1` | the provider's Base URL docs |

> Read `.env.example` comments for model/role/per-cost tuning — each field explains *why*.
> If unsure, run `python run.py doctor` first; it checks every field and tells you what's missing.

- **See what the output looks like**: [`docs/sample-report.md`](docs/sample-report.md) — a *shape* sample
  produced by the fake backend (real section structure, stub numbers).
- **Run the whole pipeline for free**: `PM_FAKE_BACKEND=progress python run.py --task "…" --fast`.
- **Install as a command**: `pip install . && prompt-master --help`.
- Exit codes are a protocol for agents: `0` passed / `1` delivered but below bar / `2` bad config / `3` run failed.
  For the zero-call commands, `1` means "findings" (`check`) or "newly introduced defects" (`diff`/`gate`).
  With `--json`, stdout is exactly one JSON object; all progress goes to stderr.

## Honest limitation (read before trusting any score)

The measuring stick is not aligned yet, and the current ledger cannot prove that it is.

- **Live ledger** (1 round / 11 anchors): MAE **0.882**, bias **+0.291**, κ **0.814**, AUC **0.875**
  (95% CI 0.6–1.0). Those numbers look good, but **6 of the 11 anchors are repository examples
  whose "human" scores were fabricated**, and the thinnest cell of the pass/fail 2×2 has only
  4 anchors (<10) — so this paper cannot answer "pass/fail agreement" at all.
- **Historical 4-round snapshot**: MAE **3.13**, bias **+3.09** (systematic leniency), κ **0.074**;
  AUC **0.623** with 95% CI covering **0.5**. It cannot be recomputed from the live ledger
  (the input rounds were archived), so it is direction-only.

Neither layer is statistical evidence that a higher judge score means a better output.
The checklist scoring protocol was tested and **rejected** (it collapsed 10 of 17 anchors onto
9.35 and stayed lenient), so it ships disabled.

Three usage boundaries follow:

1. **Δ is only meaningful when the baseline is valid** (zero valid samples reports "not trustworthy").
2. **Passing the bar ≠ having an effect**: scores are directional, not an acceptance criterion.
3. **Injection defence is model-dependent**: the same prompt may resist on endpoint A and be
   hijacked by one sentence on endpoint B.

Full experiment log, including the self-audit that found the fabricated anchors:
[`docs/evaluation.md`](docs/evaluation.md) §三十四 (Chinese).

## When *not* to use it

1. **You just want a nicer-sounding prompt** → use [prompt-optimizer](https://github.com/linshenkx/prompt-optimizer).
2. **You need 100+ providers or red-team scanning** → use [promptfoo](https://github.com/promptfoo/promptfoo).
3. **You need a statistically defensible "it got better"** → not yet. The live ledger's AUC is nominally above chance (lower CI bound > 0.5), but it is measured against 11 anchors of which 6 carry fabricated labels — nominal significance is not evidence that the judge is trustworthy (see the 2026-10-23 adjudication in `docs/evaluation.md` §三十四).
4. **You need LangChain / LlamaIndex integration** → it only speaks `openai` / `anthropic`-compatible endpoints.

## What is actually different

- **Zero-call checks.** `check` / `diff` / `gate` render verdicts without a single API call. Most competitors
  require a paid round-trip before you learn anything. For your own repository, `diff --base-ref origin/main
  prompts/x.md` compares the working tree against a git revision, so a PR can block only *newly introduced* defects.
- **Zero-call configuration diagnosis.** `run.py doctor` checks Python, `.env` discovery, key coverage
  (global / multi-key pool / role-level / placeholders), role configs, log dir, ports, the local server and
  MCP in one pass — exit `0` healthy / `1` warnings / `2` errors.
- **GitHub-native output.** `check --sarif` emits SARIF 2.1.0, so zero-call findings land in
  GitHub Code Scanning / PR annotations instead of scrolling a CI log. `--json` stays the agent format;
  the two are mutually exclusive by design.
- **Local pre-commit hook.** `.pre-commit-hooks.yaml` exposes `prompt-master-check`; it audits
  `prompts/**/*.md|txt` before the commit and returns the worst exit code across files.
- **Judge calibration as a first-class feature.** `run.py calibrate` reports MAE, bias, rank correlation,
  pass/fail agreement (κ), and discrimination (AUC with confidence intervals) against human anchors.
  Promptfoo scores outputs; it does not tell you whether its scorer is any good.
- **Incremental gate, not absolute.** 16 of 17 built-in prompt templates trip at least one style rule,
  so an absolute gate is permanently red. `gate` compares to the git baseline and only blocks *new* failures.
- **Anti-cheat by construction.** Baseline arm for Δ, `expected`-leak detection in case files,
  `hijacked > 0` blocks `SKILL.md` emission, and zero-valid-sample runs report "not trustworthy".

## Engineering status (measured, not claimed)

| Item | Value |
|---|---|
| Tests | **2,292 collected**, no API key, no live network |
| Coverage | gated at floor 92 on `pm/` and floor 93 on `pm/modelhub/*`; measured values drift per round — the only maintained table lives in `docs/operations.md` (this README no longer copies snapshots) |
| CI | GitHub Actions: Linux matrix (3.11 / 3.12 / 3.13) + a Windows job; ruff + mypy + coverage ratchet |
| Interfaces | CLI (15 subcommands) · REST · MCP (13 tools) · zero-call local panel · optional Tkinter desktop (`extras/`, project-aware: read-only scan → one analysis call → prompt; free scan without a key) |

<details>
<summary><b>Known boundaries (ordered by how much they can fool you) — read these first</b></summary>

1. **The instrument has not converged** (see above): core numbers carry ±1–2 of their own jitter,
   and that magnitude itself moves round to round.
2. **Coverage is gated, but it is a floor, not a goal** (`pm/` floor 92, `pm/modelhub/*` floor 93).
   Measured values and round-by-round drift live in `docs/operations.md`; this README no longer copies them.
3. **Multi-process is an explicit precondition, not a default**: in-process task table, per-process cache,
   in-process rate limiter. See `docs/operations.md` for the cross-process ledger tests.
4. **One source of truth for versions**: product version in `pm/__init__.py`, gateway in `GATEWAY_VERSION`
   (independent); the git tag `v1.x` is the *suite* release line, not the product version.
5. **W7/W8 security exemptions are closed; W9 remains owner-only** (`releases/suite/security-waiver.html`): the three services now fail closed and mask free-text PII on intake. Before public exposure, decide whether to revoke the desktop plaintext key file.

</details>

## Where to read more

| What | Where |
|---|---|
| All CLI flags & subcommands, agent protocol, MCP tool list | [`docs/agent-cli-guide.md`](docs/agent-cli-guide.md) |
| HTTP API | [`docs/rest-api.md`](docs/rest-api.md) |
| **Engineering**: gates, coverage floors and measurements, release process, deployment | [`docs/operations.md`](docs/operations.md) |
| Evaluation methodology (scoring, anchors, discrimination, every experiment) | [`docs/evaluation.md`](docs/evaluation.md) (Chinese) |
| Iteration ledger | [`docs/iteration/iteration-ledger.md`](docs/iteration/iteration-ledger.md) |
| A sample delivery report | [`docs/sample-report.md`](docs/sample-report.md) |
| The second thing in this repo: the `releases/` three-service suite | [`docs/suite/README.md`](docs/suite/README.md) |

MIT License.
