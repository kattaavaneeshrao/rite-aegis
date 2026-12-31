"""IncidentWorkflow: one per open incident, keyed by its grouping key (decision D6).

The workflow is the incident's only coordinator (Architecture 4.6). It creates the incident
from the first detection and asks the planning agent for a decision. Then it waits:
- a repeat detection joins the incident and restarts the quiet window;
- a release re-evaluates a held incident, as does a timed re-check;
- a user can close the incident;
- once the rule has been quiet for its grouping window, the incident closes (decision D4).

Phase 3 (story 11, G10): an incident opened as Suspected asks for nothing. It waits for a
person to confirm it (it becomes OPEN, then the planning agent is asked as usual) or dismiss
it (it closes as a false positive); the quiet window and a close request still apply.

Phase 3 (story 22, G25): when the incident opens as Open, or a Suspected one is confirmed,
it starts SolutionWorkflow beside the proposal, on the product's solutions queue, and doesn't
wait for it.

Aegis v2 B3 (patch "diagnose-first-v2"): Diagnose runs first on every incident and Planning waits
for it, up to the state's `diagnose_seconds` (DIAGNOSE_SECONDS). On timeout the timeline says
DIAGNOSE_TIMED_OUT and Planning goes ahead with what it has; the diagnosis still lands later.

Phase 2: when the decision leads to approval or execution, it starts an ActionWorkflow as its
child and waits for it. While an action is in flight the quiet window is suspended: the
incident ends with the action (resolved, or closed when rejected) or carries on (expired,
refused, failed). A close request cancels a pending approval; once the product has been
called, the close waits for the action to finish.

Aegis v2 B4 (workflow.patched "planning-v2"): Planning answers with an action plan, a code change
needed (the incident waits for people: AWAITING_CODE_FIX) or no plan. A person who rejects a plan
with an instruction sends Planning back: it plans again with the instruction, the new plan goes
through the gate and a person once more, and after MAX_PLANNING_ROUNDS rounds it stops and the
incident waits for people.

Aegis v2 B6 (workflow.patched "verify-v2"): a verified action no longer resolves the incident. It
goes to VERIFYING and Verify re-checks it over a quiet window (VERIFY_WINDOW_SECONDS): passed,
the incident is resolved and a fix record is drafted; failed the first time, Diagnose runs again
with the failed attempt and Planning, the gate and a person follow as normal; failed a second
time, the incident waits for people. A close or a person taking it over ends the window early.

Aegis v2 Phase 6 (workflow.patched "sdlc-v1"): a code fix a person approved is worked by the SDLC
Service, outside this workflow (the incident stays AWAITING_CODE_FIX, waiting for people). The
service's signed events reach the incident as one signal, `code_fix_outcome`, only when the work
ends: a merged pull request starts Verify's log check (the same quiet window, checks, retry
through Diagnose and Planning, and fix record as for an action; a pass resolves the incident with
close reason `code_fix_verified`), and a pull request closed without merging, or work that failed,
sends Planning back with the reason, within the same MAX_PLANNING_ROUNDS.

This code does no I/O; every change goes through an activity (TRD 6.1). Incidents live for
hours or days, so any change here after release must use workflow.patched().
"""

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ChildWorkflowError
from temporalio.workflow import ParentClosePolicy

with workflow.unsafe.imports_passed_through():
    from app.sdlc.types import OUTCOME_MERGED, CodeFixOutcome, ResolveCodeFixRequest
    from app.solution.types import SolutionOutcome, SolutionRequest
    from app.solution.workflow import SolutionWorkflow
    from app.verify.types import (
        NEXT_RETRY_DIAGNOSE,
        STATE_PAUSED,
        CancelVerifyRequest,
        DraftFixRequest,
        StartVerifyRequest,
        VerifyRequest,
        VerifyResult,
        VerifyStarted,
    )
    from app.workflows import lifecycle
    from app.workflows.action import ActionWorkflow
    from app.workflows.types import (
        ActionOutcome,
        ActionRequest,
        CloseIncidentRequest,
        CloseRequest,
        ConfirmIncidentRequest,
        ConfirmRequest,
        Detection,
        DiagnoseTimeoutRequest,
        IncidentRef,
        IncidentState,
        IncidentWorkflowInput,
        PlanningStopRequest,
        PlanRequest,
        ProposalRequest,
        ProposeRequest,
        ProposeResult,
        RepeatRequest,
        ReplanRequest,
        ResolveRequest,
        TakeManuallyRequest,
    )

ACTIVITY_TIMEOUT = timedelta(seconds=30)
# TRD 7.2, for the gate decision. After its last attempt the incident holds and is evaluated
# again later, rather than the workflow failing.
DECISION_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=10,
)
# Recording the incident itself retries until the database is back. These steps are
# idempotent, and giving up would leave an incident nobody looks after.
RECORD_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,
    non_retryable_error_types=["IncidentNotRecordable"],
)
# Used when the state carries no budget (an incident that began before B3 and continues as new).
DIAGNOSE_WAIT_SECONDS = 90
NOTE_RETRY = RetryPolicy(initial_interval=timedelta(seconds=1), maximum_attempts=3)
WORKFLOW_ACTOR = "system:incident-workflow"
# Aegis v2 B4: Planning plans at most this many times (the first plan and two re-plans a
# person's rejection with an instruction asks for); then it waits for people.
MAX_PLANNING_ROUNDS = 3
# Aegis v2 Phase 6: who asks Planning again when a code fix ends without a merge.
SDLC_ACTOR = "sdlc"
# Planning quotes the instruction at most this long (planning.MAX_INSTRUCTION).
CODE_FIX_INSTRUCTION_CHARS = 1000
# Aegis v2 B6: while Verify's pause switch is on its checks wait, asking again this often.
VERIFY_PAUSED_RECHECK_SECONDS = 60
# Verify's model has VERIFY_MODEL_SECONDS (at most 120); the rest is gathering and recording.
FIX_RECORD_TIMEOUT = timedelta(seconds=150)


@workflow.defn(name="IncidentWorkflow")
class IncidentWorkflow:
    def __init__(self) -> None:
        self._pending: list[Detection] = []
        self._close: CloseRequest | None = None
        self._confirm: ConfirmRequest | None = None
        self._dismiss: CloseRequest | None = None
        self._plan: PlanRequest | None = None
        self._repropose: ProposalRequest | None = None
        # Story 29 (G31): a person takes it on to do by hand, then says it's done.
        self._take: CloseRequest | None = None
        self._done: CloseRequest | None = None
        self._released: set[str] = set()
        self._action: workflow.ChildWorkflowHandle[ActionWorkflow, ActionOutcome] | None = None
        self._stop_sent = False
        self._result = "closed"
        # Phase 6: how code fixes ended, oldest first, and which the workflow has seen already
        # (a delivery the service repeats must not ask Planning twice).
        self._code_fix: list[CodeFixOutcome] = []
        self._code_fix_seen: set[str] = set()

    @workflow.signal(name="detection")
    def detection(self, detection: Detection) -> None:
        self._pending.append(detection)

    @workflow.signal(name="close_requested")
    def close_requested(self, request: CloseRequest) -> None:
        if self._close is None:
            self._close = request

    @workflow.signal(name="code_fix_outcome")
    def code_fix_outcome(self, outcome: CodeFixOutcome) -> None:
        key = f"{outcome.work_item_id}:{outcome.kind}"
        if key not in self._code_fix_seen:
            self._code_fix_seen.add(key)
            self._code_fix.append(outcome)

    @workflow.signal(name="confirm")
    def confirm(self, request: ConfirmRequest) -> None:
        if self._confirm is None and self._dismiss is None:
            self._confirm = request

    @workflow.signal(name="dismiss")
    def dismiss(self, request: CloseRequest) -> None:
        if self._confirm is None and self._dismiss is None:
            self._dismiss = request

    @workflow.signal(name="propose_solution_plan")
    def propose_solution_plan(self, request: PlanRequest) -> None:
        if self._plan is None:
            self._plan = request

    @workflow.signal(name="do_it_myself")
    def do_it_myself(self, request: CloseRequest) -> None:
        if self._take is None:
            self._take = request

    @workflow.signal(name="manual_done")
    def manual_done(self, request: CloseRequest) -> None:
        if self._done is None:
            self._done = request

    @workflow.signal(name="repropose")
    def repropose(self, request: ProposalRequest) -> None:
        if self._repropose is None:
            self._repropose = request

    @workflow.signal(name=lifecycle.WAIT_KILLSWITCH)
    def killswitch_released(self) -> None:
        self._released.add(lifecycle.WAIT_KILLSWITCH)

    @workflow.signal(name=lifecycle.WAIT_AGENT)
    def agent_resumed(self) -> None:
        self._released.add(lifecycle.WAIT_AGENT)

    @workflow.signal(name=lifecycle.WAIT_SECURITY_HOLD)
    def hold_released(self) -> None:
        self._released.add(lifecycle.WAIT_SECURITY_HOLD)

    @workflow.run
    async def run(self, start: IncidentWorkflowInput) -> str:
        self._pending = [*start.pending, *self._pending]
        state = start.resume
        if state is None:
            await workflow.wait_condition(lambda: bool(self._pending))
            first = self._pending.pop(0)
            ref = await workflow.execute_activity(
                "create_incident",
                first,
                result_type=IncidentRef,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                retry_policy=RECORD_RETRY,
            )
            if ref.incident_id is None:
                return await self._finish("already_recorded")
            state = IncidentState(
                incident_id=ref.incident_id,
                grouping_window_seconds=ref.grouping_window_seconds,
                decision_seq=0,
                wait=None,
                retry_attempt=0,
                quiet_until=self._quiet_until(ref.grouping_window_seconds),
                product=first.product,
                diagnose_seconds=ref.diagnose_seconds,
            )
            # Only new incidents can be Suspected, so no run in flight takes this branch.
            if ref.suspected and workflow.patched("suspected-v1"):
                state = replace(state, suspected=True)
            else:
                await self._start_solution(state, "opened")
                state = await self._evaluate(state)
        self._code_fix_seen.update(state.code_fix_seen)
        await self._watch(state)
        return await self._finish(self._result)

    async def _start_solution(
        self,
        state: IncidentState,
        trigger: str,
        failed_attempt: dict[str, Any] | None = None,
    ) -> None:
        """Draft the incident's solution beside the proposal (G25). Abandoned, not waited for:
        the incident's lifecycle never depends on the model. After a failed verification
        (`verify_retry`, B6) it is told the attempt that did not work."""
        if not state.product or not workflow.patched("solution-v1"):
            return
        diagnosing = await workflow.start_child_workflow(
            SolutionWorkflow.run,
            SolutionRequest(
                incident_id=state.incident_id,
                trigger=trigger,
                failed_attempt=dict(failed_attempt or {}),
            ),
            id=lifecycle.solution_workflow_id(state.incident_id, trigger),
            task_queue=lifecycle.solutions_task_queue(state.product),
            parent_close_policy=ParentClosePolicy.ABANDON,
        )
        if workflow.patched("diagnose-first-v2"):
            await self._wait_for_diagnose(state, trigger, diagnosing)

    async def _wait_for_diagnose(
        self,
        state: IncidentState,
        trigger: str,
        diagnosing: workflow.ChildWorkflowHandle[SolutionWorkflow, SolutionOutcome],
    ) -> None:
        """Planning waits for Diagnose (B3). Stops waiting early for a close request. On timeout
        the timeline says so and Planning goes ahead; Diagnose keeps going (it is abandoned, not
        cancelled) and lands its diagnosis when ready."""
        seconds = state.diagnose_seconds or DIAGNOSE_WAIT_SECONDS
        try:
            await workflow.wait_condition(
                lambda: diagnosing.done() or self._close is not None, timeout=seconds
            )
        except TimeoutError:
            try:
                await workflow.execute_activity(
                    "record_diagnose_timeout",
                    DiagnoseTimeoutRequest(
                        incident_id=state.incident_id, trigger=trigger, waited_seconds=seconds
                    ),
                    result_type=bool,
                    start_to_close_timeout=ACTIVITY_TIMEOUT,
                    retry_policy=NOTE_RETRY,
                )
            except ActivityError:
                workflow.logger.warning(
                    "Could not note the diagnose timeout for incident %s", state.incident_id
                )

    async def _evaluate(
        self,
        state: IncidentState,
        plan: PlanRequest | None = None,
        *,
        asked: ConfirmRequest | ProposalRequest | ReplanRequest | None = None,
        caused_by: str = "",
    ) -> IncidentState:
        """Ask the planning agent for a decision and note what the incident now waits for.
        A decision that leads to approval or execution starts the action. With `plan`, the
        decision is on the plan a person asked for from the incident's solution. With a
        `ReplanRequest` (`asked`), Planning plans again with a rejecting person's instruction."""
        seq = state.decision_seq + 1
        # Whoever caused this proposal, if a person did (G30).
        who: PlanRequest | ConfirmRequest | ProposalRequest | ReplanRequest | None = plan or asked
        planning_v2 = workflow.patched("planning-v2")
        replan = asked if isinstance(asked, ReplanRequest) and planning_v2 else None
        if replan is not None:
            state = replace(state, plan_round=replan.round)
        try:
            result = await workflow.execute_activity(
                "propose_action",
                ProposeRequest(
                    incident_id=state.incident_id,
                    decision_seq=seq,
                    solution_version=plan.version if plan else None,
                    requested_by=who.actor if who else None,
                    requested_by_type=who.actor_type if who else "user",
                    reason=who.reason if who else None,
                    caused_by="solution" if plan else caused_by,
                    planning_v2=planning_v2,
                    round=state.plan_round,
                    instruction=replan.instruction if replan else None,
                ),
                result_type=ProposeResult,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                retry_policy=DECISION_RETRY,
            )
        except ActivityError:
            workflow.logger.warning(
                "Decision for incident %s failed; it holds and is retried", state.incident_id
            )
            return replace(
                state,
                decision_seq=seq,
                wait=lifecycle.WAIT_RETRY,
                retry_attempt=state.retry_attempt + 1,
            )
        if not result.recorded:
            return replace(state, decision_seq=seq, wait=None, retry_attempt=0)
        if (
            result.next_step in (lifecycle.NEXT_REQUEST_APPROVAL, lifecycle.NEXT_RUN)
            and state.product
        ):
            attempt = state.action_attempt + 1
            self._action = await workflow.start_child_workflow(
                ActionWorkflow.run,
                ActionRequest(
                    incident_id=state.incident_id,
                    attempt=attempt,
                    decision_seq=seq,
                    needs_approval=result.next_step == lifecycle.NEXT_REQUEST_APPROVAL,
                ),
                id=lifecycle.action_workflow_id(state.incident_id, attempt),
                task_queue=lifecycle.actions_task_queue(state.product),
            )
            self._stop_sent = False
            return replace(state, decision_seq=seq, wait=None, action_attempt=attempt)
        attempt = state.retry_attempt + 1 if result.wait == lifecycle.WAIT_RETRY else 0
        return replace(state, decision_seq=seq, wait=result.wait, retry_attempt=attempt)

    async def _watch(self, state: IncidentState) -> None:
        """Wait for detections, releases, a close request, an action or the quiet window,
        until the incident is closed or resolved."""
        while True:
            if (
                self._action is None
                and not self._code_fix
                and workflow.info().is_continue_as_new_suggested()
            ):
                await workflow.wait_condition(workflow.all_handlers_finished)
                workflow.continue_as_new(
                    IncidentWorkflowInput(
                        pending=self._pending,
                        resume=replace(state, code_fix_seen=sorted(self._code_fix_seen)),
                    )
                )

            wait = state.wait
            if not self._has_news(wait):

                def has_news(waiting_for: str | None = wait) -> bool:
                    return self._has_news(waiting_for)

                if self._action is not None or wait == lifecycle.WAIT_PEOPLE:
                    # An action in flight, or a failed one people must look at: no timers.
                    await workflow.wait_condition(has_news)
                else:
                    quiet_until = datetime.fromisoformat(state.quiet_until)
                    deadline = quiet_until
                    if wait is not None:
                        recheck = lifecycle.recheck_delay_seconds(wait, state.retry_attempt)
                        deadline = min(deadline, workflow.now() + timedelta(seconds=recheck))
                    timeout = max((deadline - workflow.now()).total_seconds(), 0.001)
                    try:
                        await workflow.wait_condition(has_news, timeout=timeout)
                    except TimeoutError:
                        if workflow.now() >= quiet_until:
                            await self._close_incident(
                                state,
                                close_reason="fault_cleared",
                                actor=WORKFLOW_ACTOR,
                                actor_type="system",
                                reason="The rule was quiet for its grouping window",
                            )
                            return
                        state = await self._evaluate(state)
                        continue

            if self._action is not None and self._action.done():
                state, finished = await self._after_action(state)
                if finished:
                    return
                continue

            if self._code_fix and self._action is None and workflow.patched("sdlc-v1"):
                outcome = self._code_fix.pop(0)
                state, finished = await self._after_code_fix(state, outcome)
                if finished:
                    return
                continue

            if state.suspected and self._dismiss is not None:
                request = self._dismiss
                await self._close_incident(
                    state,
                    close_reason="dismissed",
                    actor=request.actor,
                    actor_type=request.actor_type,
                    reason=request.reason,
                )
                return

            if state.suspected and self._confirm is not None:
                confirm, self._confirm = self._confirm, None
                await workflow.execute_activity(
                    "confirm_incident",
                    ConfirmIncidentRequest(
                        incident_id=state.incident_id,
                        actor=confirm.actor,
                        actor_type=confirm.actor_type,
                        reason=confirm.reason,
                    ),
                    result_type=bool,
                    start_to_close_timeout=ACTIVITY_TIMEOUT,
                    retry_policy=RECORD_RETRY,
                )
                await self._start_solution(state, "confirmed")
                # Whoever confirmed it caused its proposal, so they can't approve it (G30).
                state = await self._evaluate(
                    replace(state, suspected=False), asked=confirm, caused_by="confirmed"
                )
                continue

            if self._confirm is not None or self._dismiss is not None:
                # Not Suspected (any more): there is nothing to confirm or dismiss.
                self._confirm = self._dismiss = None
                continue

            if (self._take is not None or self._done is not None) and self._action is not None:
                # Done by hand (G31): cancel a pending approval so nothing runs meanwhile. Once
                # the product has been called, the action is followed to its end first.
                if not self._stop_sent:
                    self._stop_sent = True
                    await self._action.signal(ActionWorkflow.stop, "Being done by hand")
                continue

            if self._done is not None:
                done = self._done
                await self._close_incident(
                    state,
                    close_reason="manual_fix",
                    actor=done.actor,
                    actor_type=done.actor_type,
                    reason=done.reason,
                )
                return

            if self._take is not None:
                take, self._take = self._take, None
                if not state.suspected:
                    await workflow.execute_activity(
                        "take_manually",
                        TakeManuallyRequest(
                            incident_id=state.incident_id,
                            actor=take.actor,
                            actor_type=take.actor_type,
                            reason=take.reason,
                        ),
                        result_type=bool,
                        start_to_close_timeout=ACTIVITY_TIMEOUT,
                        retry_policy=RECORD_RETRY,
                    )
                    # It waits for them: the quiet window doesn't close it, nothing is proposed.
                    state = replace(state, wait=lifecycle.WAIT_PEOPLE, in_hand=True)
                continue

            if self._close is not None:
                if self._action is not None:
                    # Cancel a pending approval; an action already called runs to its end.
                    if not self._stop_sent:
                        self._stop_sent = True
                        await self._action.signal(ActionWorkflow.stop, self._close.reason)
                    continue
                request = self._close
                await self._close_incident(
                    state,
                    close_reason="fault_cleared" if request.recovered else "closed_by_user",
                    actor=request.actor,
                    actor_type=request.actor_type,
                    reason=request.reason,
                    recovered=request.recovered,
                    down_seconds=request.down_seconds,
                )
                return

            if self._pending:
                grouped = await self._record_pending(state)
                if grouped:
                    state = replace(
                        state, quiet_until=self._quiet_until(state.grouping_window_seconds)
                    )
                continue

            if self._repropose is not None and self._action is None:
                # A person asks for another proposal, as after a rejection (G28); checked by
                # the API: open, nothing awaiting approval or running.
                asked, self._repropose = self._repropose, None
                if not state.suspected:
                    state = await self._evaluate(state, asked=asked, caused_by="asked")
                continue

            if self._plan is not None and self._action is None:
                # A person asked for the solution's plan (checked by the API: open, nothing
                # awaiting approval or running). Asked while an action ran, it waits for it.
                plan, self._plan = self._plan, None
                if not state.suspected:
                    state = await self._evaluate(state, plan)
                continue

            if wait is not None and wait in self._released:
                self._released.discard(wait)
                state = await self._evaluate(state)

    async def _after_action(self, state: IncidentState) -> tuple[IncidentState, bool]:
        """Act on how the action ended. Returns the new state and whether the incident ended."""
        if self._action is None:
            raise RuntimeError("no action is running for this incident")
        try:
            outcome = self._action.result()
        except ChildWorkflowError:
            # The action workflow never fails on purpose; if it does, people look.
            workflow.logger.exception("Action for incident %s failed", state.incident_id)
            outcome = ActionOutcome(result=lifecycle.ACTION_FAILED, reason="action_workflow_failed")
        self._action = None

        # A plan's step was verified and more follow (story 21, G22): start the next one, under
        # the same approval. A close asked for meanwhile stops the plan instead.
        more = outcome.result == lifecycle.ACTION_VERIFIED and outcome.step + 1 < outcome.steps
        if more and self._close is None:
            attempt = state.action_attempt + 1
            self._action = await workflow.start_child_workflow(
                ActionWorkflow.run,
                ActionRequest(
                    incident_id=state.incident_id,
                    attempt=attempt,
                    decision_seq=state.decision_seq,
                    needs_approval=False,
                    step=outcome.step + 1,
                    approval_id=outcome.approval_id,
                ),
                id=lifecycle.action_workflow_id(state.incident_id, attempt),
                task_queue=lifecycle.actions_task_queue(state.product),
            )
            self._stop_sent = False
            return replace(state, action_attempt=attempt), False

        if (
            outcome.result == lifecycle.ACTION_VERIFIED
            and not more
            and outcome.action_run_id is not None
        ):
            if workflow.patched("verify-v2"):
                return await self._verify(state, outcome)
            try:
                await workflow.execute_activity(
                    "resolve_incident",
                    ResolveRequest(
                        incident_id=state.incident_id, action_run_id=outcome.action_run_id
                    ),
                    start_to_close_timeout=ACTIVITY_TIMEOUT,
                    retry_policy=RECORD_RETRY,
                )
            except ActivityError:
                workflow.logger.exception("Incident %s could not be resolved", state.incident_id)
                return replace(state, wait=lifecycle.WAIT_PEOPLE), False
            self._result = "resolved"
            return state, True

        if (
            outcome.result == lifecycle.ACTION_REJECTED
            and outcome.instruction
            and self._close is None
            and workflow.patched("planning-v2")
        ):
            # Aegis v2 B4: the person told Planning what to do instead. It plans again, and the
            # new plan goes through the gate and a person once more, up to three rounds.
            return (
                await self._replan(
                    state,
                    by=outcome.decided_by or WORKFLOW_ACTOR,
                    actor_type="user" if outcome.decided_by else "system",
                    reason=outcome.reason,
                    instruction=outcome.instruction,
                ),
                False,
            )

        if outcome.result == lifecycle.ACTION_REJECTED and workflow.patched(
            "rejection-keeps-open-v1"
        ):
            # G28: the incident stays open with the reason, for people: talk it through with
            # the agent, ask for another proposal, do it themselves, or close it. The quiet
            # window doesn't close it.
            restarted = self._quiet_until(state.grouping_window_seconds)
            return replace(state, wait=lifecycle.WAIT_PEOPLE, quiet_until=restarted), False

        if outcome.result == lifecycle.ACTION_REJECTED:
            await self._close_incident(
                state,
                close_reason="approval_rejected",
                actor=outcome.decided_by or WORKFLOW_ACTOR,
                actor_type="user" if outcome.decided_by else "system",
                reason=outcome.reason,
            )
            return state, True

        if self._close is not None:
            # A close was asked for while the action ran; the action is over, so close now.
            request = self._close
            await self._close_incident(
                state,
                close_reason="closed_by_user",
                actor=request.actor,
                actor_type=request.actor_type,
                reason=request.reason,
            )
            return state, True

        restarted = self._quiet_until(state.grouping_window_seconds)
        if outcome.step > 0:
            # Part of the plan has run and the rest can't: the plan stops and people look,
            # rather than proposing it again from the first step (G22).
            return replace(state, wait=lifecycle.WAIT_PEOPLE, quiet_until=restarted), False
        if outcome.result == lifecycle.ACTION_REFUSED:
            wait = outcome.wait or lifecycle.WAIT_RETRY
            attempt = state.retry_attempt + 1 if wait == lifecycle.WAIT_RETRY else 0
            return replace(state, wait=wait, retry_attempt=attempt, quiet_until=restarted), False
        if outcome.result in (
            lifecycle.ACTION_PRECONDITION_FAILED,
            lifecycle.ACTION_ENTITY_BUSY,
        ):
            return (
                replace(
                    state,
                    wait=lifecycle.WAIT_RETRY,
                    retry_attempt=state.retry_attempt + 1,
                    quiet_until=restarted,
                ),
                False,
            )
        if outcome.result == lifecycle.ACTION_FAILED:
            return replace(state, wait=lifecycle.WAIT_PEOPLE, quiet_until=restarted), False
        # Expired, cancelled or not executable: watched again until quiet or the next detection.
        return replace(state, wait=None, retry_attempt=0, quiet_until=restarted), False

    def _interrupted(self) -> bool:
        """A person closed the incident or took it over: no point verifying it any further."""
        return self._close is not None or self._take is not None or self._done is not None

    async def _verify(
        self,
        state: IncidentState,
        outcome: ActionOutcome | None = None,
        *,
        merged: CodeFixOutcome | None = None,
    ) -> tuple[IncidentState, bool]:
        """Aegis v2 B6. The product said the action worked (`outcome`), or (Phase 6) a person
        merged the code fix's pull request (`merged`); Verify checks before the incident is
        resolved. Returns the new state and whether the incident ended."""
        action_run_id = (outcome.action_run_id if outcome is not None else None) or ""
        if merged is None and not action_run_id:
            raise RuntimeError("a verified fix needs an action run or a merged code fix")
        # Repeats that arrived while the action ran belong to the time before the fix: they are
        # grouped now, ahead of the window, so only what fires afterwards counts against it.
        if self._pending:
            await self._record_pending(state)
        started = await workflow.execute_activity(
            "start_verification",
            StartVerifyRequest(
                incident_id=state.incident_id,
                action_run_id=action_run_id,
                work_item_id=merged.work_item_id if merged is not None else "",
            ),
            result_type=VerifyStarted,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )
        if not started.started:
            return state, True  # the incident ended meanwhile
        ends = workflow.now() + timedelta(seconds=started.window_seconds)

        # The quiet window. A repeat of the rule ends it early (the check will fail); a close or
        # a person taking the incident over ends it, and the normal loop then handles them.
        while True:
            remaining = (ends - workflow.now()).total_seconds()
            if remaining <= 0:
                break
            try:
                await workflow.wait_condition(
                    lambda: bool(self._pending) or self._interrupted(), timeout=remaining
                )
            except TimeoutError:
                break
            if self._interrupted():
                return await self._stop_verifying(state, started, "closed or taken over"), False
            if await self._record_pending(state):
                break

        while True:
            result = await workflow.execute_activity(
                "run_verification",
                VerifyRequest(
                    incident_id=state.incident_id, verification_id=started.verification_id
                ),
                result_type=VerifyResult,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                retry_policy=RECORD_RETRY,
            )
            if result.state != STATE_PAUSED:
                break
            # Verify's pause switch is on: nothing is judged until it is resumed.
            try:
                await workflow.wait_condition(
                    self._interrupted, timeout=VERIFY_PAUSED_RECHECK_SECONDS
                )
            except TimeoutError:
                continue
            return await self._stop_verifying(state, started, "closed or taken over"), False

        if result.state == "closed":
            return state, True
        restarted = self._quiet_until(state.grouping_window_seconds)
        if result.state == "verified":
            try:
                if merged is not None:
                    await workflow.execute_activity(
                        "resolve_code_fix",
                        ResolveCodeFixRequest(
                            incident_id=state.incident_id, work_item_id=merged.work_item_id
                        ),
                        start_to_close_timeout=ACTIVITY_TIMEOUT,
                        retry_policy=RECORD_RETRY,
                    )
                else:
                    await workflow.execute_activity(
                        "resolve_incident",
                        ResolveRequest(incident_id=state.incident_id, action_run_id=action_run_id),
                        start_to_close_timeout=ACTIVITY_TIMEOUT,
                        retry_policy=RECORD_RETRY,
                    )
            except ActivityError:
                workflow.logger.exception("Incident %s could not be resolved", state.incident_id)
                return replace(state, wait=lifecycle.WAIT_PEOPLE), False
            self._result = "resolved"
            await self._draft_fix_record(state, started)
            return state, True
        if result.next == NEXT_RETRY_DIAGNOSE:
            # First failure: back to Diagnose with the attempt that did not work, then Planning,
            # the gate and a person as normal.
            state = replace(state, wait=None, retry_attempt=0, quiet_until=restarted, plan_round=1)
            await self._start_solution(state, "verify_retry", result.failed_attempt)
            return await self._evaluate(state), False
        # The second failure: people take over.
        return replace(state, wait=lifecycle.WAIT_PEOPLE, quiet_until=restarted), False

    async def _stop_verifying(
        self, state: IncidentState, started: VerifyStarted, reason: str
    ) -> IncidentState:
        await workflow.execute_activity(
            "cancel_verification",
            CancelVerifyRequest(
                incident_id=state.incident_id,
                verification_id=started.verification_id,
                reason=reason,
            ),
            result_type=bool,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )
        return replace(state, wait=None)

    async def _draft_fix_record(self, state: IncidentState, started: VerifyStarted) -> None:
        """The incident is resolved; Verify's model drafts its fix record. Never fails it."""
        try:
            await workflow.execute_activity(
                "draft_fix_record",
                DraftFixRequest(
                    incident_id=state.incident_id, verification_id=started.verification_id
                ),
                result_type=bool,
                start_to_close_timeout=FIX_RECORD_TIMEOUT,
                retry_policy=NOTE_RETRY,
            )
        except ActivityError:
            workflow.logger.warning(
                "The fix record of incident %s could not be drafted", state.incident_id
            )

    async def _replan(
        self, state: IncidentState, *, by: str, actor_type: str, reason: str, instruction: str
    ) -> IncidentState:
        """Plan again with an instruction (a rejection's, or why a code fix ended), or stop after
        the last round."""
        restarted = self._quiet_until(state.grouping_window_seconds)
        if state.plan_round >= MAX_PLANNING_ROUNDS:
            await workflow.execute_activity(
                "planning_rounds_exhausted",
                PlanningStopRequest(
                    incident_id=state.incident_id,
                    round=state.plan_round,
                    actor=by,
                    instruction=instruction,
                ),
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                retry_policy=RECORD_RETRY,
            )
            return replace(state, wait=lifecycle.WAIT_PEOPLE, quiet_until=restarted)
        return await self._evaluate(
            replace(state, quiet_until=restarted),
            asked=ReplanRequest(
                actor=by,
                actor_type=actor_type,
                reason=reason,
                instruction=instruction,
                round=state.plan_round + 1,
            ),
            caused_by="replan",
        )

    async def _after_code_fix(
        self, state: IncidentState, outcome: CodeFixOutcome
    ) -> tuple[IncidentState, bool]:
        """Aegis v2 Phase 6. The SDLC Service's work ended. A merge starts Verify's log check; a
        close without merging, or a failure, sends Planning back with the reason. Returns the
        new state and whether the incident ended."""
        if outcome.kind == OUTCOME_MERGED:
            return await self._verify(state, merged=outcome)
        link = f" ({outcome.pr_url})" if outcome.pr_url else ""
        if outcome.reason == "closed":
            why = f"The pull request for the code fix was closed without merging{link}."
        else:
            why = f"The code fix did not complete: {outcome.reason}. {outcome.detail}".strip()
        return (
            await self._replan(
                state,
                by=SDLC_ACTOR,
                actor_type="system",
                reason=why[:500],
                instruction=why[:CODE_FIX_INSTRUCTION_CHARS],
            ),
            False,
        )

    async def _record_pending(self, state: IncidentState) -> bool:
        """Group the repeat detections that arrived into the incident. True when any was new."""
        detections, self._pending = self._pending, []
        grouped = False
        for detection in detections:
            recorded = await workflow.execute_activity(
                "record_repeat",
                RepeatRequest(incident_id=state.incident_id, detection=detection),
                result_type=bool,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                retry_policy=RECORD_RETRY,
            )
            grouped = grouped or recorded
        return grouped

    def _has_news(self, wait: str | None) -> bool:
        if self._action is not None:
            stopping = self._close or self._take or self._done
            stop_needed = stopping is not None and not self._stop_sent
            return self._action.done() or bool(self._pending) or stop_needed
        released = wait is not None and wait in self._released
        decided = self._confirm is not None or self._dismiss is not None
        asked = self._plan is not None or self._repropose is not None
        by_hand = self._take is not None or self._done is not None
        return (
            bool(self._pending)
            or bool(self._code_fix)
            or self._close is not None
            or released
            or decided
            or asked
            or by_hand
        )

    def _quiet_until(self, window_seconds: int) -> str:
        return (workflow.now() + timedelta(seconds=window_seconds)).isoformat()

    async def _close_incident(
        self,
        state: IncidentState,
        *,
        close_reason: str,
        actor: str,
        actor_type: str,
        reason: str,
        recovered: bool = False,
        down_seconds: int = 0,
    ) -> None:
        await workflow.execute_activity(
            "close_incident",
            CloseIncidentRequest(
                incident_id=state.incident_id,
                close_reason=close_reason,
                actor=actor,
                actor_type=actor_type,
                reason=reason,
                recovered=recovered,
                down_seconds=down_seconds,
            ),
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )

    async def _finish(self, result: str) -> str:
        """Detections that arrived while the incident closed start the next incident."""
        await workflow.wait_condition(workflow.all_handlers_finished)
        if self._pending:
            workflow.continue_as_new(IncidentWorkflowInput(pending=self._pending))
        return result
