# Third-party notices

This file combines the per-area notices in `THIRD_PARTY_NOTICES.d/` (kept as the sources: edit those, then regenerate this
file by concatenating them in this order). One section per area of the service: the shared agent loop, Planner and QA, the Coder,
the Reviewer with the scanners and the merge-request text, and the GitHub App adapter. The Planner, QA, Coder and Reviewer all run on the one shared loop
(`src/aegis_sdlc/ai/loop.py`).

Standing rule for every section: no upstream source file is copied verbatim unless a row says so. Where text or code is ever
copied in, the upstream licence and copyright line must be kept with it. Commit hashes were not pinned when these were written
(no network access): verify the copyright line and pin the commit against each upstream LICENSE before release.

---

# Third-party notices: agent turn loop (story 09)

No upstream source file is copied verbatim. The items below are design or prompt ideas adapted into our own code; the licence
and copyright line of each upstream must be kept if text or code is ever copied in. Commit hashes were NOT pinned (no network
access when this was written): verify the copyright line and pin the commit against each upstream LICENSE before release.

| Source repo | Path / part | Used in | Licence | What was taken |
|---|---|---|---|---|
| SWE-agent/mini-swe-agent | agent loop (`src/minisweagent/agents/default.py`) | `ai/loop.py` | MIT | loop shape: one action per turn, step limit, format errors returned as observations |
| SWE-agent/SWE-agent | `tools/windowed`, `tools/search` | `ai/tools.py` | MIT | design only: numbered ~100-line windows, compact search output |
| affaan-m/ECC | `agents/code-reviewer.md` | `ai/scaffold.py` (`SCAFFOLD`) | MIT | idea of a prompt-defence preamble; wording is ours (full prompt adaptation belongs to story 10b) |
| open-gsd/gsd-core | `gsd-debug-session-manager` | `ai/loop.py` (`Checkpoint`, named end states) | to be confirmed (check LICENSE) | pattern only: explicit session state, resume from checkpoints; no text copied |
| garrytan/gstack | `/captain` | stage hand-off design | to be confirmed (check LICENSE) | pattern only: each stage in a fresh context; no text copied |

Aider (Apache-2.0) is not used by this story: the repo map and the edit-block matcher are story 10.

---

# Third-party notices: Planner and QA stages (stories 10a / 09b)

## Aider (Apache License 2.0)
- Source: https://github.com/Aider-AI/aider, `aider/repomap.py` and `aider/queries/*.scm` (design reference).
- Copyright: Aider AI contributors. Licence: Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0).
- Used in: `src/aegis_sdlc/agents/planner/repomap.py`.
- What was taken: the approach only (tree of definitions per file, ranking files with personalised PageRank over a
  "mentions a name defined elsewhere" graph, cutting to a token budget). No Aider source text is copied. The file
  carries an attribution header anyway. Changes: definitions from line patterns (no tree-sitter tags), reads through
  `WorkspaceTools`, hints from the incident, no cache.

## Prompt design sources (ideas only, no text copied)
The prompts in `src/aegis_sdlc/stages/prompts/` are written for Aegis in our own words. They follow these designs.
Licences were not re-verified for this change, so nothing was copied; if text is ever lifted, add the licence and
copyright line here first.
- ECC `skills/tdd-workflow/SKILL.md` (MIT): mandatory RED gate (qa.v1.md), plus our no-mocking rule.
- ECC `agents/code-reviewer.md` (MIT): the data-handling / prompt-defence preamble (preamble.v1.md).
- oh-my-openagent plan-consultant: classify the request first, pin testable acceptance criteria (planner.v1.md).
- gsd-core gsd-plan-checker: assume the plan is flawed, check coverage, dependencies and verification (planner.v1.md plan gate).
- oh-my-claudecode debugger and gsd-core debugger: reproduce before investigating, trace to the root cause, treat
  ticket text as data (qa.v1.md, preamble.v1.md).
- SWE-agent (MIT) windowed view/search tool design is used by the agent loop, not by these stages.

---

# Third-party material in the Coder stage

## Aider (Apache License 2.0)

- Source: https://github.com/Aider-AI/aider, `aider/coders/editblock_coder.py` and `aider/coders/editblock_prompts.py`.
- Copyright Aider-AI contributors. Licence: Apache License, Version 2.0 (http://www.apache.org/licenses/LICENSE-2.0).
- Used in: `src/aegis_sdlc/agents/coder/blocks.py` (adapted code) and the block format described in
  `src/aegis_sdlc/stages/coder/prompts/coder.system.v1.md` (the SEARCH/REPLACE format).
- Changes: parser and matcher rewritten as pure functions; the matcher returns the exact span instead of rewriting the
  file; ambiguous matches are refused instead of taking the first; the "..." elision and edit-distance fallback were
  not ported. The file keeps the Apache-2.0 header and a change notice. Check upstream for a NOTICE file to carry
  over when the file is next synced.

## Behaviour design sources (ideas only, no text copied)

The Coder prompt in `prompts/coder.system.v1.md` is written in our own words. Its habits follow these roles:

- oh-my-claudecode `executor` (Yeachan-Heo/oh-my-claudecode): smallest viable diff, no scope creep, fix the root
  cause not the test, escalate after three failed attempts, report verification evidence.
- obra/superpowers Implementer subagent: work from a brief, run the tests and report what was seen, stop and ask
  instead of guessing.
- ECC `build-error-resolver` (affaan-m/ECC): minimal fixes for build breaks, no refactoring.

The licences of these three repositories were not checked from this machine, so no text was copied. If text from any
of them is added later, check its LICENSE first (MIT or Apache-2.0 only) and add the copyright line here and in the
prompt file.

---

# Third-party notices: reviewer, scanners and merge-request text

The reviewer, scanner and publisher stages (`agents/reviewer/stage.py`, `agents/security_scan/stage.py`, `agents/pull_request/stage.py`,
`review/`, `scanners/`, `git/`) are written for this service. The projects below were design sources. No
source text or prompt text was copied verbatim. If text from one of them is imported later, the copyright
line of its licence file must be kept in the importing file and listed here.

| Project | Licence | What we took (ideas, rewritten) | Where |
| --- | --- | --- | --- |
| affaan-m/ECC `agents/code-reviewer.md` | MIT (checked 3 Nov 2026, blueprint appendix A) | Confidence filter (80), proof for HIGH and CRITICAL, zero findings is valid, defence preamble against instructions in reviewed text | `agents/reviewer/prompts.py`, `agents/reviewer/gate.py` |
| Yeachan-Heo/oh-my-claudecode `verifier`, `code-reviewer` | Licence not yet verified by us | Fresh evidence per acceptance criterion (VERIFIED / PARTIAL / MISSING), read-only reviewer, never approve from the author's context, severity times confidence gating, APPROVE / REQUEST CHANGES / COMMENT | `agents/reviewer/prompts.py`, `agents/reviewer/gate.py`, `agents/reviewer/stage.py` (separate conversation) |
| alirezarezvani/claude-skills `cs-commit-craft` | Licence not yet verified by us | Commit and merge-request message discipline: imperative short subject, why before what, secret gate on the message, open the request without merging | `agents/reviewer/prompts.py` (`merge_request_text`), `agents/pull_request/stage.py` |
| SWE-agent / mini-swe-agent | MIT (blueprint appendix A) | 100-line numbered view windows, one parsed action per turn with format errors returned to the model | `stages/_review_loop_adapter.py` |

Because the licences of the oh-my-claudecode and claude-skills repositories were not confirmed here, nothing
was copied from them. The secret rules in `agents/security_scan/payload.py` follow the public token formats of each
provider; no rule file of gitleaks or detect-secrets is included.

---

# Third-party notices: GitHub App adapter (story 08b)

`integrations/code_hosts/github_api.py`, `integrations/code_hosts/github.py`, `integrations/code_hosts/ci.py`, `integrations/code_hosts/sync.py`, `integrations/code_hosts/webhooks.py`, `integrations/code_hosts/token_sandbox.py`, `api/v1/github.py` and
the push in `sandbox/service.py` are written for this service. No source from another project was copied, so no licence header is
carried. They follow GitHub's public documentation (GitHub Apps authentication with a JWT and installation access tokens, the REST
API for pull requests, check runs and commit statuses, and webhook validation with `X-Hub-Signature-256`). The RS256 JWT is built with
the `cryptography` package, already a dependency; no JWT library was added.
