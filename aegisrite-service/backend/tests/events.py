"""Detection events for the intake tests, as a connector would post them."""

import uuid
from datetime import UTC, datetime, timedelta

from app.schemas.incident import DetectionEventIn, EvidenceIn


def generate_f01_event(
    table: str = "STG_O2C_ORDERS", environment: str = "LOCAL_STACK"
) -> DetectionEventIn:
    """A Rule F01 fault for RiteSync: Fusion BI Publisher answering 502 Bad Gateway for one
    table's extract (decision G5). Repeats on the same table join the open incident."""
    now = datetime.now(UTC)
    return DetectionEventIn(
        event_id=f"evt-f01-{uuid.uuid4().hex[:8]}",
        rule_id="F01",
        product="RITESYNC",
        environment=environment,
        entity=table,
        summary=f"Fusion BIP returned 502 Bad Gateway for table {table}",
        diagnostic_pack={
            "target_table": table,
            "http_status": 502,
            "bip_report": f"/Custom/RiteSync/{table}.xdo",
            "attempt": 1,
            "suggested_action": "A01",
        },
        evidence=[
            EvidenceIn(
                time=now - timedelta(seconds=2),
                level="info",
                component="ritesync-loader",
                request_id="5004",
                line=f"bip.extract started for table {table}",
            ),
            EvidenceIn(
                time=now,
                level="error",
                component="ritesync-loader",
                request_id="5004",
                line=f"Fusion returned 502 Bad Gateway for table {table}",
            ),
        ],
    )
