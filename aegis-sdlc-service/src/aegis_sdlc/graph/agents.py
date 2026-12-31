"""The agents of the graph: their names, their stages and the work-item status each one runs in."""

from __future__ import annotations

from aegis_sdlc.core.domain import Stage, WorkItemStatus

# the agents the graph runs, by the name the Supervisor and the Dev Lead use
AGENT_STAGES: dict[str, Stage] = {
    "pre_qa": Stage.PRE_QA,
    "planner": Stage.PLANNER,
    "coder": Stage.CODER,
    "dev_qa": Stage.TESTER,
    "security_scan": Stage.SCANNER,
    "reviewer": Stage.REVIEWER,
    "pr_agent": Stage.PUBLISHER,
    "deploy_checker": Stage.DEPLOY_CHECKER,
    "post_qa": Stage.POST_QA,
}
# every stage run is carried out through the graph (the retired QA stage has no agent in it)
GRAPH_STAGES = frozenset(AGENT_STAGES.values())
# the agents the Supervisor runs itself (the Coder and Dev QA run inside the Dev team)
SUPERVISOR_AGENTS = (
    "pre_qa",
    "planner",
    "security_scan",
    "reviewer",
    "pr_agent",
    "deploy_checker",
    "post_qa",
)
DEV_TEAM = "dev_team"
# the work-item status while each one works; the Dev team starts with the Coder
TARGET_STATUS: dict[str, WorkItemStatus] = {
    "pre_qa": WorkItemStatus.PRE_QA,
    "planner": WorkItemStatus.PLANNING,
    DEV_TEAM: WorkItemStatus.CODING,
    "coder": WorkItemStatus.CODING,
    "dev_qa": WorkItemStatus.TESTING,
    "security_scan": WorkItemStatus.SCANNING,
    "reviewer": WorkItemStatus.REVIEWING,
    "pr_agent": WorkItemStatus.PR_OPEN,
    "deploy_checker": WorkItemStatus.DEPLOYING,
    "post_qa": WorkItemStatus.POST_QA,
}
_NAMES = {stage: name for name, stage in AGENT_STAGES.items()}


def agent_for_stage(stage: Stage) -> str:
    """The graph's name for the agent of a stage.

    Raises:
        KeyError: The stage has no agent in the graph (the retired QA stage).
    """
    return _NAMES[stage]
