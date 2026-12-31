"""Verify (Aegis v2 B6): the check after a fix.

When the product reports that an incident's action worked, the incident is not resolved on its
word. It goes to `VERIFYING` and Verify, plain code with no model, re-checks it over a quiet
window (`verify_window_seconds`):

- `checks`: the three checks (the rule stayed quiet, the box's probe answers, a database's
  figures are back within their baseline) and how their results become a verdict;
- `activities`: the incident workflow's activities: start the verification, run the checks and
  apply what follows (resolve, back to Diagnose once, or wait for people), draft the fix record;
- `fix_record`: the one model call after a pass, which drafts the record people approve into the
  knowledge base, and the draft from the incident's own data when the model cannot;
- `service`: approving or rejecting a fix record, and pushing it to the knowledge base;
- `types`: the values the workflow and the activities pass.
"""
