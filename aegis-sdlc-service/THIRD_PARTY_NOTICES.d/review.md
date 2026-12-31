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
