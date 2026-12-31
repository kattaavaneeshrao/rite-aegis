"""0031_system_maps

Console APIs, story M-01 (system-map-design.md): each environment's System Map, built by an
Admin, holding every third-party integration Aegis uses.

- `map_versions`: saved maps, numbered per environment, never changed after saving;
- `map_drafts`: at most one draft per environment, with its Test connection results;
- `map_secrets` / `map_draft_secrets`: components' secret settings, encrypted (Fernet, key in
  INTEGRATION_KEYS_FILE); the draft's are applied on Save.

Revision ID: 0031_system_maps
Revises: 0030_health_state
Create Date: 2026-10-18 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0031_system_maps"
down_revision: str | None = "0030_health_state"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _environment() -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(
        "environment_id",
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("environments.id", ondelete="CASCADE"),
        nullable=False,
    )


def _secret_columns() -> list[sa.Column]:  # type: ignore[type-arg]
    return [
        sa.Column("component_id", sa.String(length=40), nullable=False),
        sa.Column("field", sa.String(length=64), nullable=False),
        sa.Column("hint", sa.String(length=8), nullable=False, server_default=""),
        sa.Column("set_by", sa.String(length=120), nullable=False),
        sa.Column(
            "set_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "map_versions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _environment(),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("body", postgresql.JSONB(), nullable=False),
        sa.Column(
            "tests", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("saved_by", sa.String(length=120), nullable=False),
        sa.Column(
            "saved_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("reason", sa.String(length=500), nullable=False),
    )
    op.create_index(
        "uq_map_versions_number", "map_versions", ["environment_id", "number"], unique=True
    )
    op.create_table(
        "map_drafts",
        sa.Column(
            "environment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("environments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("base_version", sa.Integer(), nullable=False),
        sa.Column("body", postgresql.JSONB(), nullable=False),
        sa.Column(
            "tests", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_by", sa.String(length=120), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_table(
        "map_secrets",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _environment(),
        *_secret_columns(),
        sa.Column("sealed", sa.Text(), nullable=False),
    )
    op.create_index(
        "uq_map_secrets_field",
        "map_secrets",
        ["environment_id", "component_id", "field"],
        unique=True,
    )
    op.create_table(
        "map_draft_secrets",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _environment(),
        *_secret_columns(),
        sa.Column("sealed", sa.Text(), nullable=True),
    )
    op.create_index(
        "uq_map_draft_secrets_field",
        "map_draft_secrets",
        ["environment_id", "component_id", "field"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_map_draft_secrets_field", table_name="map_draft_secrets")
    op.drop_table("map_draft_secrets")
    op.drop_index("uq_map_secrets_field", table_name="map_secrets")
    op.drop_table("map_secrets")
    op.drop_table("map_drafts")
    op.drop_index("uq_map_versions_number", table_name="map_versions")
    op.drop_table("map_versions")
