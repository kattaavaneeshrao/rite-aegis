from app.core.crypto import (
    GENESIS_PREV_HASH,
    compute_block_hash,
)
from app.models.audit import AuditBlock
from app.schemas.audit import AuditVerifyResponse


def verify_block_hash(block: AuditBlock) -> bool:
    """Verify that a single block's hash matches its contents, using its hash version."""
    expected_hash = compute_block_hash(
        prev_hash=block.prev_hash,
        sequence_number=block.sequence_number,
        timestamp=block.timestamp,
        event_type=block.event_type,
        payload=block.payload,
        hash_version=block.hash_version,
        actor=block.actor,
        actor_type=block.actor_type,
        target_type=block.target_type,
        target_id=block.target_id,
        reason=block.reason,
    )
    return block.block_hash == expected_hash


def verify_chain_integrity(
    blocks: list[AuditBlock], *, anchor: tuple[int, str] | None = None
) -> AuditVerifyResponse:
    """Traverse and cryptographically verify the audit block hash chain. With `anchor`, the
    sequence and hash of the last block a retention run removed (app.services.retention), the
    chain starts right after it instead of at the genesis block."""
    first = anchor[0] + 1 if anchor else 0
    since = f" since checkpoint #{anchor[0]}" if anchor else ""
    if not blocks:
        return AuditVerifyResponse(
            valid=True,
            total_blocks=0,
            tip_hash=None,
            verification_message="Ledger is empty",
        )

    for i, block in enumerate(blocks):
        # 1. Sequence number validation
        if block.sequence_number != first + i:
            return AuditVerifyResponse(
                valid=False,
                total_blocks=len(blocks),
                corrupted_sequence=block.sequence_number,
                verification_message=(
                    f"Sequence gap detected at index {i}: "
                    f"expected {first + i}, found {block.sequence_number}"
                ),
            )

        # 2. Genesis block previous hash validation
        if i == 0:
            expected = anchor[1] if anchor else GENESIS_PREV_HASH
            if block.prev_hash != expected:
                return AuditVerifyResponse(
                    valid=False,
                    total_blocks=len(blocks),
                    corrupted_sequence=block.sequence_number,
                    verification_message=(
                        f"Block {block.sequence_number} doesn't follow the retention checkpoint"
                        if anchor
                        else "Genesis block prev_hash is invalid"
                    ),
                )
        else:
            # 3. Hash continuity validation
            previous_block = blocks[i - 1]
            if block.prev_hash != previous_block.block_hash:
                return AuditVerifyResponse(
                    valid=False,
                    total_blocks=len(blocks),
                    corrupted_sequence=block.sequence_number,
                    verification_message=(
                        f"Hash link broken at sequence {block.sequence_number}: "
                        f"prev_hash does not match previous block hash"
                    ),
                )

        # 4. Content integrity validation
        if not verify_block_hash(block):
            return AuditVerifyResponse(
                valid=False,
                total_blocks=len(blocks),
                corrupted_sequence=block.sequence_number,
                verification_message=(
                    f"Tamper detected: Block {block.sequence_number} hash does not match content"
                ),
            )

    tip_block = blocks[-1]
    return AuditVerifyResponse(
        valid=True,
        total_blocks=len(blocks),
        tip_hash=tip_block.block_hash,
        verification_message=(
            f"Audit chain verified successfully across {len(blocks)} blocks{since}"
        ),
    )
