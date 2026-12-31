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
