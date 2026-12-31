"""The solution step (Phase 3, stories 22 and 23; decisions G21, G24 to G27).

For an open incident it explains the cause and suggests the fix, with citations, so the person
approving the plan knows why. It runs as SolutionWorkflow on the product's `<product>.solutions`
queue, beside the remediation proposal, so a slow model never delays incidents or approvals.

- `context`: what the solution rests on, gathered by code;
- `graph`: one LangGraph graph with a branch (G21), run inside a Core activity;
- `validate`: the checks of G26, outside the graph, on what it returns;
- `activities`: the activity that runs it, stores the draft and falls back to the catalog (G27);
- `workflow`: SolutionWorkflow.
"""
