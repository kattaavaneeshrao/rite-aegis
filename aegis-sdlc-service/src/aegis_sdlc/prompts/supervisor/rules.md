# Supervisor rules

The Supervisor follows these rules when it decides what happens next for a work item, and names the rule it applied
in every decision (the audit log records the rule and the version of this file). Write each rule as one plain
sentence with its own number. Rules are read in order: when two rules fit, the first one wins.

These rules repeat the service's v5 flow. Change them to change how the service works.

## Handover

- **R0.** When the newest entry of the history is a `handover` (the work item was started by the earlier pipeline),
  run the agent it names in `queued_for` (the Dev team for the Coder or Dev QA); when it names none, wait for what
  the work item's status waits for (a person's answer, CI, a merge, change requests).

## Start: Pre QA

- **R1.** Start every new work item with Pre QA.
- **R2.** When Pre QA reproduced the problem and the code is at fault, run the Planner.
- **R3.** When Pre QA reproduced the problem and the environment is at fault, finish the work item as
  `environment_issue`.
- **R4.** When Pre QA could not reproduce the problem, finish the work item as `not_reproducible`.

## Plan and code

- **R5.** When the plan is ready, run the Dev team, and give it the plan's key points as guidance.
- **R6.** When the Dev team says the change is ready for review, run the Security scan.
- **R7.** When the Dev team asks for a re-plan, run the Planner again with what the team found as guidance.
- **R8.** When the Security scan is clean, run the Code reviewer.
- **R9.** When the Security scan or the Code reviewer finds blockers, run the Dev team again with the blockers as
  guidance.
- **R10.** When the Code reviewer finds no blockers, run the PR agent.

## Pull request

- **R11.** When the PR agent has published the pull request, wait for CI, a change request, a merge or the pull
  request being closed.
- **R12.** When CI is green, wait for a merge, a change request or the pull request being closed.
- **R13.** When CI is red, or a reviewer on the code host asks for changes after CI turned green, run the Dev team
  again with the CI output or the comments as guidance.
- **R13a.** When a reviewer asks for changes while CI has not reported yet, do not act on it: keep waiting for CI
  (the request stays in the history; once CI is green, a new change request is acted on).
- **R14.** When no CI result arrived in time, finish the work item as `failed`.
- **R15.** When a person closed the pull request without merging it, finish the work item as `closed`.

## After the merge

- **R16.** When a person merged the pull request, run the Deployment checker.
- **R17.** When the Deployment checker says the deployment is not there yet, run it again after 60 seconds.
- **R18.** When the deployment is confirmed, run Post QA.
- **R19.** When the deployment could not be confirmed, finish the work item as `failed`.
- **R20.** When Post QA verified the fix, finish the work item as `resolved`.
- **R21.** When Post QA could not verify the fix for the first time, run the Planner again with what Post QA saw as
  guidance; when it fails a second time, finish the work item as `failed`.

## People and errors

- **R22.** When an agent or the Dev team asks a question, ask a person that question, word for word.
- **R23.** When a person has answered a question, run again the agent (or the Dev team) that asked it, and give it
  the answer as guidance.
- **R24.** When nobody answered a question in time, finish the work item as `failed`.
- **R25.** When an agent could not run (`error`), run it once more; if it errors a second time in a row, finish the
  work item as `failed`.
- **R26.** When an agent or the Dev team reports that it failed, finish the work item as `failed`.
