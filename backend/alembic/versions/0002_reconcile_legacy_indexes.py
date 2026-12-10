"""reconcile_legacy_indexes

Revision ID: 0002_reconcile_legacy_indexes
Revises: 0001_baseline_schema
Create Date: 2026-12-08 16:20:00.000000

Safely creates ORM-defined indexes that `sync_db.py`'s runtime `ALTER TABLE ADD COLUMN`
and `init_db.py`'s raw DDL never added on legacy/existing databases.
Idempotent (IF NOT EXISTS) so fresh databases upgraded from 0001 succeed cleanly as no-ops.
"""
from typing import Sequence, Union

from alembic import op


revision: str = "0002_reconcile_legacy_indexes"
down_revision: Union[str, None] = "0001_baseline_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_MISSING_ORM_INDEXES = [
    ("ix_assignment_groups_module_type", "assignment_groups", "module_type"),
    ("ix_support_levels_level_code", "support_levels", "level_code"),
    ("ix_ticket_category_id", "ticket", "category_id"),
    ("ix_ticket_correlation_id", "ticket", "correlation_id"),
    ("ix_ticket_subcategory_id", "ticket", "subcategory_id"),
    ("ix_assignment_routing_rule_category_id", "assignment_routing_rule", "category_id"),
    ("ix_assignment_routing_rule_subcategory_id", "assignment_routing_rule", "subcategory_id"),
    ("ix_problems_investigation_approval_status", "problems", "investigation_approval_status"),
    ("ix_problems_is_parent", "problems", "is_parent"),
    ("ix_problems_parent_id", "problems", "parent_id"),
    ("ix_problems_primary_technical_owner_id", "problems", "primary_technical_owner_id"),
    ("ix_problems_problem_manager_id", "problems", "problem_manager_id"),
    ("ix_problems_problem_type", "problems", "problem_type"),
    ("ix_problems_rca_approval_status", "problems", "rca_approval_status"),
    ("ix_problems_verification_status", "problems", "verification_status"),
    ("ix_problems_work_mode", "problems", "work_mode"),
    ("ix_problem_task_type", "problem_tasks", "task_type"),
    ("ix_problem_tasks_task_type", "problem_tasks", "task_type"),
    ("ix_problem_inv_req_reviewer", "problem_investigation_requests", "assigned_reviewer_id"),
    ("ix_problem_investigation_requests_assigned_reviewer_id", "problem_investigation_requests", "assigned_reviewer_id"),
    ("ix_problem_investigation_requests_target_assignment_group_id", "problem_investigation_requests", "target_assignment_group_id"),
    ("ix_incident_workaround_executions_workaround_id", "incident_workaround_executions", "workaround_id"),
    ("ix_integrations_default_category_id", "integrations", "default_category_id"),
    ("ix_integrations_default_subcategory_id", "integrations", "default_subcategory_id"),
    ("ix_integration_event_logs_correlation_id", "integration_event_logs", "correlation_id"),
    ("ix_integration_event_logs_credential_id", "integration_event_logs", "credential_id"),
    ("ix_integration_event_logs_external_event_id", "integration_event_logs", "external_event_id"),
    ("ix_integration_event_logs_idempotency_key", "integration_event_logs", "idempotency_key"),
    ("ix_integration_event_logs_incident_id", "integration_event_logs", "incident_id"),
    ("ix_integration_event_logs_incident_number", "integration_event_logs", "incident_number"),
    ("ix_integration_event_logs_integration_id", "integration_event_logs", "integration_id"),
    ("ix_integration_event_logs_status", "integration_event_logs", "status"),
    ("ix_webhook_delivery_logs_correlation_id", "webhook_delivery_logs", "correlation_id"),
    ("ix_webhook_delivery_logs_external_event_id", "webhook_delivery_logs", "external_event_id"),
    ("ix_webhook_delivery_logs_incident_id", "webhook_delivery_logs", "incident_id"),
    ("ix_webhook_delivery_logs_integration_id", "webhook_delivery_logs", "integration_id"),
    ("ix_integration_correlations_external_app_id", "integration_correlations", "external_app_id"),
    ("ix_integration_correlations_inbound_event_id", "integration_correlations", "inbound_event_id"),
]


def upgrade() -> None:
    for idx_name, table_name, column_name in _MISSING_ORM_INDEXES:
        op.execute(f'CREATE INDEX IF NOT EXISTS "{idx_name}" ON "{table_name}" ("{column_name}");')


def downgrade() -> None:
    # Indexes are part of 0001_baseline_schema on fresh installations;
    # keep downgrade as a non-destructive no-op so 0002 -> 0001 succeeds cleanly.
    pass
