"""The Aegis worker: decides on candidates, runs incident workflows, the planning agent and
the executor.

    python -m app.worker

It polls three Core task queues per registered product (NFR-21): `<product>.detection` for
deciding on candidates (story 08), `<product>.incidents` for incident workflows, and
`<product>.actions` for approvals and the executor (TRD 7.2, decision E8). It also polls
`aegis.system` for platform jobs, keeps the agent-heartbeat, weekly dismissal-review
(story 15), narrative, security-sweep (story S-01), Oversight-review (every minute) and
Audit-review (weekly) schedules in place, serves Prometheus
metrics, and consumes detections and each product's candidates from the event bus when
EVENT_CONSUMER_ENABLED is true. When an Admin registers an
application, it stops within PRODUCTS_CHECK_SECONDS and its restart policy starts it again with
that application's queues. In staging and production the
actions queues run in their own deployment, the only one allowed to reach product endpoints.
"""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable
from datetime import timedelta

from prometheus_client import start_http_server
from sqlalchemy import select
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
)
from temporalio.worker import Worker

from app.activities.approvals import ApprovalActivities
from app.activities.executor import ExecutorActivities, ExecutorConfig
from app.activities.heartbeat import HeartbeatActivities
from app.activities.incidents import IncidentActivities
from app.activities.remediation import RemediationActivities
from app.core.config import settings
from app.core.core_client import SYSTEM_TASK_QUEUE, get_core_client, incidents_task_queue
from app.core.database import async_session_factory
from app.core.logging import setup_logging, warn_if_database_unencrypted
from app.core.telemetry import setup_tracing
from app.detection.activities import DetectionActivities
from app.detection.consumer import handle_candidate_message
from app.detection.reviews import ReviewActivities, SampleRequest
from app.detection.workflow import DetectionWorkflow
from app.models.product import Product
from app.narratives.activities import NarrativeActivities
from app.narratives.types import CommentaryRequest, ReportRequest
from app.oversight.activities import AuditActivities
from app.oversight.audit_review import AuditReviewActivities
from app.oversight.review import OversightActivities
from app.oversight.types import AuditReviewRequest
from app.schemas.signals import topic
from app.sdlc.activities import SdlcActivities
from app.sdlc.watch_activities import WatchActivities
from app.security.sweep import SecurityActivities, SweepRequest
from app.services.decision_gate import DecisionGate
from app.services.detection_handler import handle_detection_message
from app.services.event_bus import EventConsumer
from app.solution.activities import SolutionActivities
from app.solution.chat import ChatActivities
from app.solution.workflow import ChatTurnWorkflow, SolutionWorkflow
from app.verify.activities import VerifyActivities
from app.workflows.action import ActionWorkflow
from app.workflows.approval import ApprovalWorkflow
from app.workflows.audit_review import AUDIT_REVIEW_SCHEDULE_ID, AuditReviewWorkflow
from app.workflows.heartbeat import HEARTBEAT_SCHEDULE_ID, AgentHeartbeatWorkflow
from app.workflows.incident import IncidentWorkflow
from app.workflows.lifecycle import (
    actions_task_queue,
    detection_task_queue,
    solutions_task_queue,
)
from app.workflows.narratives import (
    COMMENTARY_SCHEDULE_ID,
    REPORT_SCHEDULE_ID,
    CommentaryWorkflow,
    ShiftReportWorkflow,
)
from app.workflows.oversight import AUDIT_CHAIN_SCHEDULE_ID, EVERY, AuditChainWorkflow
from app.workflows.oversight_review import (
    OVERSIGHT_REVIEW_SCHEDULE_ID,
    REVIEW_EVERY,
    OversightReviewWorkflow,
)
from app.workflows.oversight_watch import OversightWatchWorkflow
from app.workflows.reviews import REVIEW_SCHEDULE_ID, DismissalReviewWorkflow
from app.workflows.security import SECURITY_SCHEDULE_ID, SecuritySweepWorkflow

logger = logging.getLogger(__name__)


async def product_keys() -> list[str]:
    async with async_session_factory() as session:
        return list((await session.execute(select(Product.key).order_by(Product.key))).scalars())


PRODUCTS_CHECK_SECONDS = 30
# The Audit agent's review cron is read in India time.
AUDIT_TIME_ZONE = "Asia/Kolkata"


async def watch_products(
    products: list[str],
    stop: asyncio.Event,
    *,
    every: float = PRODUCTS_CHECK_SECONDS,
    read: Callable[[], Awaitable[list[str]]] = product_keys,
) -> None:
    """An Admin registers applications from the console: when the registered ones change, stop
    cleanly, and the container's restart policy starts the worker again with their queues."""
    while not stop.is_set():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), every)
        if stop.is_set():
            return
        try:
            now = await read()
        except Exception:
            logger.warning("Couldn't read the registered applications; trying again", exc_info=True)
            continue
        if now != products:
            logger.info(
                "Registered applications changed (%s, was %s): restarting to poll their queues",
                ", ".join(now) or "none",
                ", ".join(products) or "none",
            )
            stop.set()


async def ensure_review_schedule(client: Client) -> None:
    """Create the weekly dismissal-review schedule unless it already exists (story 15)."""
    try:
        await client.create_schedule(
            REVIEW_SCHEDULE_ID,
            Schedule(
                action=ScheduleActionStartWorkflow(
                    DismissalReviewWorkflow.run,
                    SampleRequest(),
                    id=f"{REVIEW_SCHEDULE_ID}-run",
                    task_queue=SYSTEM_TASK_QUEUE,
                ),
                spec=ScheduleSpec(cron_expressions=[settings.dismissal_review_cron]),
                policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
            ),
        )
        logger.info("Created schedule %s", REVIEW_SCHEDULE_ID)
    except ScheduleAlreadyRunningError:
        logger.info("Schedule %s already exists", REVIEW_SCHEDULE_ID)


async def _ensure_interval_schedule(
    client: Client,
    schedule_id: str,
    action: ScheduleActionStartWorkflow,
    every: timedelta,
) -> None:
    try:
        await client.create_schedule(
            schedule_id,
            Schedule(
                action=action,
                spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=every)]),
                policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
            ),
        )
        logger.info("Created schedule %s", schedule_id)
    except ScheduleAlreadyRunningError:
        logger.info("Schedule %s already exists", schedule_id)


async def ensure_narrative_schedules(client: Client) -> None:
    """Create the health-commentary and shift-report schedules unless they exist (C-07, C-08).
    A changed interval in .env needs the schedule deleted once (temporal schedule delete)."""
    await _ensure_interval_schedule(
        client,
        COMMENTARY_SCHEDULE_ID,
        ScheduleActionStartWorkflow(
            CommentaryWorkflow.run,
            CommentaryRequest(),
            id=f"{COMMENTARY_SCHEDULE_ID}-run",
            task_queue=SYSTEM_TASK_QUEUE,
        ),
        timedelta(minutes=settings.commentary_every_minutes),
    )
    await _ensure_interval_schedule(
        client,
        REPORT_SCHEDULE_ID,
        ScheduleActionStartWorkflow(
            ShiftReportWorkflow.run,
            ReportRequest(period_hours=settings.shift_report_every_hours),
            id=f"{REPORT_SCHEDULE_ID}-run",
            task_queue=SYSTEM_TASK_QUEUE,
        ),
        timedelta(hours=settings.shift_report_every_hours),
    )


async def ensure_security_schedule(client: Client) -> None:
    """Create the security-sweep schedule unless it exists (story S-01)."""
    await _ensure_interval_schedule(
        client,
        SECURITY_SCHEDULE_ID,
        ScheduleActionStartWorkflow(
            SecuritySweepWorkflow.run,
            SweepRequest(),
            id=f"{SECURITY_SCHEDULE_ID}-run",
            task_queue=SYSTEM_TASK_QUEUE,
        ),
        timedelta(minutes=settings.security_sweep_minutes),
    )


async def ensure_audit_chain_schedule(client: Client) -> None:
    """Create the Audit agent's hourly audit-chain schedule unless it exists (19 Oct, then
    Oversight's; the Audit agent's since B1b)."""
    await _ensure_interval_schedule(
        client,
        AUDIT_CHAIN_SCHEDULE_ID,
        ScheduleActionStartWorkflow(
            AuditChainWorkflow.run,
            id=f"{AUDIT_CHAIN_SCHEDULE_ID}-run",
            task_queue=SYSTEM_TASK_QUEUE,
        ),
        EVERY,
    )


async def ensure_oversight_review_schedule(client: Client) -> None:
    """Create Oversight's every-minute review schedule unless it exists (Aegis v2 B7)."""
    await _ensure_interval_schedule(
        client,
        OVERSIGHT_REVIEW_SCHEDULE_ID,
        ScheduleActionStartWorkflow(
            OversightReviewWorkflow.run,
            id=f"{OVERSIGHT_REVIEW_SCHEDULE_ID}-run",
            task_queue=SYSTEM_TASK_QUEUE,
        ),
        REVIEW_EVERY,
    )


async def ensure_audit_review_schedule(client: Client) -> None:
    """Create the Audit agent's interval review schedule unless it exists (Aegis v2 B7): the cron
    in AUDIT_REVIEW_CRON, read in India time (by default Monday 06:00 IST). A changed cron needs
    the schedule deleted once (temporal schedule delete)."""
    try:
        await client.create_schedule(
            AUDIT_REVIEW_SCHEDULE_ID,
            Schedule(
                action=ScheduleActionStartWorkflow(
                    AuditReviewWorkflow.run,
                    AuditReviewRequest(),
                    id=f"{AUDIT_REVIEW_SCHEDULE_ID}-run",
                    task_queue=SYSTEM_TASK_QUEUE,
                ),
                spec=ScheduleSpec(
                    cron_expressions=[settings.audit_review_cron], time_zone_name=AUDIT_TIME_ZONE
                ),
                policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
            ),
        )
        logger.info("Created schedule %s", AUDIT_REVIEW_SCHEDULE_ID)
    except ScheduleAlreadyRunningError:
        logger.info("Schedule %s already exists", AUDIT_REVIEW_SCHEDULE_ID)


async def ensure_heartbeat_schedule(client: Client) -> None:
    """Create the agent-heartbeat schedule unless it already exists (TRD P5, 7.2)."""
    try:
        await client.create_schedule(
            HEARTBEAT_SCHEDULE_ID,
            Schedule(
                action=ScheduleActionStartWorkflow(
                    AgentHeartbeatWorkflow.run,
                    id=f"{HEARTBEAT_SCHEDULE_ID}-run",
                    task_queue=SYSTEM_TASK_QUEUE,
                ),
                spec=ScheduleSpec(
                    intervals=[
                        ScheduleIntervalSpec(
                            every=timedelta(seconds=settings.heartbeat_interval_seconds)
                        )
                    ]
                ),
                policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
            ),
        )
        logger.info("Created schedule %s", HEARTBEAT_SCHEDULE_ID)
    except ScheduleAlreadyRunningError:
        logger.info("Schedule %s already exists", HEARTBEAT_SCHEDULE_ID)


def build_workers(client: Client, products: list[str]) -> list[Worker]:
    gate = DecisionGate()
    incidents = IncidentActivities(async_session_factory)
    remediation = RemediationActivities(async_session_factory, gate)
    approvals = ApprovalActivities(async_session_factory)
    executor = ExecutorActivities(
        async_session_factory, gate, config=ExecutorConfig.from_settings()
    )
    heartbeat = HeartbeatActivities(async_session_factory)
    reviews = ReviewActivities(
        async_session_factory,
        confidence_below=settings.review_confidence_below,
        random_count=settings.review_random_sample,
    )
    detection = DetectionActivities(async_session_factory)
    solution = SolutionActivities(async_session_factory)
    chat = ChatActivities(async_session_factory, solution)
    narratives = NarrativeActivities(async_session_factory)
    audit = AuditActivities(async_session_factory)
    verify = VerifyActivities(async_session_factory)
    sdlc = SdlcActivities(async_session_factory)
    oversight = OversightActivities(async_session_factory)
    watch = WatchActivities(async_session_factory)
    audit_review = AuditReviewActivities(async_session_factory)
    security = SecurityActivities(
        async_session_factory,
        sign_in_failures=settings.security_sign_in_failures,
        lines_per_sweep=settings.security_lines_per_sweep,
    )
    workers: list[Worker] = []
    for product in products:
        # The solution step and its chat on their own queue, so a slow model never delays
        # incidents (G25, G36).
        workers.append(
            Worker(
                client,
                task_queue=solutions_task_queue(product),
                workflows=[SolutionWorkflow, ChatTurnWorkflow],
                activities=[solution.draft_solution, chat.chat_turn],
            )
        )
        # Candidates are decided on their own queue, so a slow model never delays incidents.
        workers.append(
            Worker(
                client,
                task_queue=detection_task_queue(product),
                workflows=[DetectionWorkflow],
                activities=[detection.classify_candidate, detection.apply_decision],
            )
        )
        workers.append(
            Worker(
                client,
                task_queue=incidents_task_queue(product),
                workflows=[IncidentWorkflow],
                activities=[
                    incidents.create_incident,
                    incidents.take_manually,
                    incidents.record_diagnose_timeout,
                    incidents.record_repeat,
                    incidents.confirm_incident,
                    incidents.close_incident,
                    incidents.resolve_incident,
                    remediation.propose_action,
                    remediation.planning_rounds_exhausted,
                    verify.start_verification,
                    verify.run_verification,
                    verify.cancel_verification,
                    verify.draft_fix_record,
                    sdlc.resolve_code_fix,
                ],
            )
        )
        workers.append(
            Worker(
                client,
                task_queue=actions_task_queue(product),
                workflows=[ActionWorkflow, ApprovalWorkflow],
                activities=[
                    executor.prepare_action,
                    executor.execute_action,
                    executor.poll_execution,
                    executor.finish_action,
                    approvals.record_approval_decision,
                    approvals.escalate_approval,
                    approvals.expire_approval,
                    approvals.cancel_approval,
                ],
            )
        )
    workers.append(
        Worker(
            client,
            task_queue=SYSTEM_TASK_QUEUE,
            workflows=[
                AgentHeartbeatWorkflow,
                DismissalReviewWorkflow,
                CommentaryWorkflow,
                ShiftReportWorkflow,
                SecuritySweepWorkflow,
                AuditChainWorkflow,
                OversightReviewWorkflow,
                OversightWatchWorkflow,
                AuditReviewWorkflow,
            ],
            activities=[
                heartbeat.record_heartbeat,
                reviews.sample_dismissals,
                narratives.write_commentary,
                narratives.write_shift_report,
                security.sweep,
                audit.verify_audit_chain,
                oversight.review_oversight_queue,
                watch.check_oversight_watch,
                watch.close_watched_incident,
                watch.write_watch_knowledge,
                watch.post_watch_closure,
                watch.end_watch_on_recurrence,
                audit_review.run_audit_review,
            ],
        )
    )
    return workers


async def run() -> None:
    setup_logging()
    warn_if_database_unencrypted()
    setup_tracing("worker")
    start_http_server(settings.worker_metrics_port)

    client = await get_core_client()
    products = await product_keys()
    await ensure_heartbeat_schedule(client)
    await ensure_review_schedule(client)
    await ensure_narrative_schedules(client)
    await ensure_security_schedule(client)
    await ensure_audit_chain_schedule(client)
    await ensure_oversight_review_schedule(client)
    await ensure_audit_review_schedule(client)
    workers = build_workers(client, products)
    queues = [
        queue
        for product in products
        for queue in (
            detection_task_queue(product),
            incidents_task_queue(product),
            actions_task_queue(product),
        )
    ] + [SYSTEM_TASK_QUEUE]
    logger.info("Worker polling %s", ", ".join(queues))

    consumers: list[EventConsumer] = []
    if settings.event_consumer_enabled:
        detections = EventConsumer()
        await detections.start(handle_detection_message)
        consumers.append(detections)
        # Candidates from the signals service, one consumer per product (story 08).
        for product in products:
            candidates = EventConsumer(
                topic=topic(settings.candidates_topic_prefix, product),
                group_id=settings.candidates_consumer_group,
            )
            await candidates.start(handle_candidate_message)
            consumers.append(candidates)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        # Signal handlers aren't available on Windows' event loop; Ctrl+C still stops it there.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(signal_number, stop.set)

    running = [asyncio.create_task(worker.run()) for worker in workers]
    stopping = asyncio.create_task(stop.wait())
    watching = asyncio.create_task(watch_products(products, stop))
    try:
        # A worker that stops on its own has failed: shut down so the container restarts.
        done, _ = await asyncio.wait([stopping, *running], return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task is not stopping and task.exception() is not None:
                logger.error("A worker stopped unexpectedly", exc_info=task.exception())
    finally:
        logger.info("Worker stopping")
        stopping.cancel()
        watching.cancel()
        for consumer in consumers:
            await consumer.stop()
        await asyncio.gather(*(worker.shutdown() for worker in workers), return_exceptions=True)
        await asyncio.gather(*running, return_exceptions=True)
    if any(task.done() and task.exception() is not None for task in running):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(run())
