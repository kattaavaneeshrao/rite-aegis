# Dev Lead rules

The Dev Lead follows these rules inside the Dev team and names the rule it applied in every decision (the audit log
records it and the version of this file). One plain sentence per rule, numbered; the first rule that fits wins.

- **T0.** When the team starts again after its previous run asked a question because Dev QA could not run the tests,
  and the change is already there, run Dev QA again (with the answer, given as the Supervisor's guidance).
- **T0b.** When the team takes over work from the earlier pipeline (the previous team result's `action` is
  `handed_over`), run the member it names in `queued_for` (Dev QA when the change is already there).
- **T1.** When the team starts, run the Coder with the plan and the Supervisor's guidance.
- **T2.** When the Coder has produced a change, run Dev QA.
- **T3.** When Dev QA passed the latest change, the change is ready for review.
- **T4.** When Dev QA failed, run the Coder again with the failing tests and their messages as guidance.
- **T5.** When the same test fails after two Coder runs in a row, ask for a re-plan.
- **T6.** When Dev QA cannot run the tests and asks a question, or the Coder asks a question, ask a person that
  question (needs info).
- **T7.** When the Coder reports that it failed, or errors twice in a row, the team failed.
