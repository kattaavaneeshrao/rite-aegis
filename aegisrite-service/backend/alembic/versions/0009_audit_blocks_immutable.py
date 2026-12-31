"""0009_audit_blocks_immutable

The audit ledger refuses edits and deletes in the database itself, for every role
(BR-AUD-03, TRD 16.6): a trigger rejects UPDATE, DELETE and TRUNCATE on audit_blocks.

The database owner can still disable the trigger, so separate least-privilege roles for the
application (TRD 14.4) are still required before staging.

Revision ID: 0009_audit_blocks_immutable
Revises: 0008_fix_history
Create Date: 2026-10-12 13:00:00.000000

"""
from collections.abc import Sequence

from alembic import op

revision: str = "0009_audit_blocks_immutable"
down_revision: str | None = "0008_fix_history"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION audit_blocks_reject_change() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'audit_blocks is append-only: % is not allowed', TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER audit_blocks_no_update_or_delete "
        "BEFORE UPDATE OR DELETE ON audit_blocks "
        "FOR EACH ROW EXECUTE FUNCTION audit_blocks_reject_change()"
    )
    op.execute(
        "CREATE TRIGGER audit_blocks_no_truncate "
        "BEFORE TRUNCATE ON audit_blocks "
        "FOR EACH STATEMENT EXECUTE FUNCTION audit_blocks_reject_change()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER audit_blocks_no_truncate ON audit_blocks")
    op.execute("DROP TRIGGER audit_blocks_no_update_or_delete ON audit_blocks")
    op.execute("DROP FUNCTION audit_blocks_reject_change()")
