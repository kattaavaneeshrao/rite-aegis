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
