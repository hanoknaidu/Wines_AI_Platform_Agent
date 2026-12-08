"""harness: history summary + compliance flags on sessions, escalation reason codes, cancelled runs,
kb_chunks (pgvector)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-04 12:30:00
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import app.db.base

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_REASON_CODES = (
    "handoff_compliance_incident", "underage_risk", "legal_matter", "safety_crisis", "fraud_signal",
    "account_takeover", "refund_over_limit", "claim_review", "policy_exception_request", "price_match",
    "pricing_dispute", "fulfillment_delay", "bulk_order", "account_recovery", "privacy_request",
    "id_verification_failure", "pre_arrival_issue", "product_request", "conduct_complaint", "kb_gap",
    "customer_requested_human", "tool_failure", "refund_trace",
)
NEW_REASON_CODES = (
    "age_data_anomaly", "compliance_order_review", "marketing_consent_issue", "claim_dispute", "product_quality",
    "security_incident", "order_review", "chargeback_open", "promo_config_error", "business_sales",
    "delivered_not_received", "policy_violation", "collectible_dispute", "authenticity_concern", "vendor_inquiry",
    "media_inquiry",
)
EMBEDDING_DIM = 768  # nomic-embed-text


def _reason_check(codes: tuple[str, ...]) -> str:
    return "reason_code IS NULL OR reason_code IN (" + ",".join(f"'{c}'" for c in codes) + ")"


def upgrade() -> None:
    with op.batch_alter_table("agent_sessions") as batch:
        batch.add_column(sa.Column("history_summary", sa.Text(), nullable=True))
        batch.add_column(sa.Column("summary_through_message_id", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("compliance_flags", app.db.base.JSONType, nullable=True))

    with op.batch_alter_table("support_tickets") as batch:
        batch.drop_constraint(op.f("ck_support_tickets_reason_code"), type_="check")
        batch.create_check_constraint(op.f("ck_support_tickets_reason_code"),
                                     _reason_check(OLD_REASON_CODES + NEW_REASON_CODES))

    with op.batch_alter_table("agent_runs") as batch:
        batch.drop_constraint(op.f("ck_agent_runs_status"), type_="check")
        batch.create_check_constraint(op.f("ck_agent_runs_status"),
                                      "status IN ('running','completed','failed','cancelled')")

    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
        op.execute(f"""
            CREATE TABLE kb_chunks (
                chunk_id        varchar(80) PRIMARY KEY,
                doc_id          varchar(40) NOT NULL,
                title           text NOT NULL,
                section         text NOT NULL,
                content         text NOT NULL,
                category        varchar(40) NOT NULL,
                priority        varchar(20) NOT NULL,
                last_reviewed   varchar(20),
                content_hash    char(64) NOT NULL,
                embedding_model varchar(80) NOT NULL,
                embedding       vector({EMBEDDING_DIM}) NOT NULL,
                updated_at      timestamptz NOT NULL DEFAULT now()
            )""")
        op.execute("CREATE INDEX ix_kb_chunks_category ON kb_chunks (category)")


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TABLE IF EXISTS kb_chunks")
    op.execute("UPDATE agent_runs SET status = 'failed' WHERE status = 'cancelled'")
    with op.batch_alter_table("agent_runs") as batch:
        batch.drop_constraint(op.f("ck_agent_runs_status"), type_="check")
        batch.create_check_constraint(op.f("ck_agent_runs_status"), "status IN ('running','completed','failed')")
    with op.batch_alter_table("support_tickets") as batch:
        batch.drop_constraint(op.f("ck_support_tickets_reason_code"), type_="check")
        batch.create_check_constraint(op.f("ck_support_tickets_reason_code"), _reason_check(OLD_REASON_CODES))
    with op.batch_alter_table("agent_sessions") as batch:
        batch.drop_column("compliance_flags")
        batch.drop_column("summary_through_message_id")
        batch.drop_column("history_summary")
