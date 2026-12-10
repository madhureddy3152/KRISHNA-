"""reconcile_legacy_schema_parity

Revision ID: 0003_reconcile_legacy_schema
Revises: 0002_reconcile_legacy_indexes
Create Date: 2026-12-08 17:30:00.000000

Reconciles schema parity between pre-Alembic legacy databases (stamped at 0001 -> upgraded
through 0002), fresh 0001->0002 installations, and SQLAlchemy ORM metadata:
1. Drops confirmed unused legacy objects only after defensive empty/null checks
   (`integration_connectors`, `routing_rule_audit_log.created_by_id`, and the 6 legacy
   `integration_event_logs` columns + their obsolete FK/indexes).
2. Preserves `uq_event_source_external_tenant` on `integration_event_logs` and upgrades
   0001's standalone unique index into a `UNIQUE` constraint to match production & ORM.
3. Standardizes `integrations.hmac_config` to `JSONB NOT NULL DEFAULT '{}'::jsonb`
   after backfilling NULLs.
4. Enforces `NOT NULL` on `escalation_rules` (`trigger_type`, `trigger_value`, `priority`,
   `action_type`), `assignment_routing_rule.module_type`, `integration_event_logs.duration_ms`,
   `problem_tasks` (`task_type`, `rework_count`), `problems` lifecycle status columns, and
   `user.user_type`, along with defensive data backfills and server defaults (`ticket.category`,
   `assignment_routing_rule.problem_type`).
5. Validates and cleans orphaned references before adding missing foreign keys (`38` FKs
   across `11` tables) and aligning `ON DELETE SET NULL` on `admin_system_configs` and
   `ticket.previous_assignment_group_id`.
"""
from typing import Optional, Sequence, Union

from alembic import op
from sqlalchemy import inspect, text


revision: str = "0003_reconcile_legacy_schema"
down_revision: Union[str, None] = "0002_reconcile_legacy_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_LEGACY_EVENT_LOG_COLUMNS = (
    "is_active_alert",
    "severity",
    "tenant_identifier",
    "ticket_id",
    "ticket_number",
    "title",
)

# All 38 foreign keys missing on pre-Alembic databases where columns were added via raw ALTER TABLE:
# (table_name, fk_name, column_name, ref_table, ref_column, on_delete)
_RECONCILE_FOREIGN_KEYS: tuple[tuple[str, str, str, str, str, Optional[str]], ...] = (
    ("assignment_routing_rule", "assignment_routing_rule_category_id_fkey", "category_id", "categories", "id", "SET NULL"),
    ("assignment_routing_rule", "assignment_routing_rule_subcategory_id_fkey", "subcategory_id", "subcategories", "id", "SET NULL"),
    ("incident_workaround_executions", "incident_workaround_executions_kedb_id_fkey", "kedb_id", "known_errors", "id", "SET NULL"),
    ("incident_workaround_executions", "incident_workaround_executions_workaround_id_fkey", "workaround_id", "problem_workarounds", "id", "SET NULL"),
    ("integration_correlations", "integration_correlations_inbound_event_id_fkey", "inbound_event_id", "integration_event_logs", "id", "SET NULL"),
    ("integration_event_logs", "integration_event_logs_credential_id_fkey", "credential_id", "integration_credentials", "id", "SET NULL"),
    ("integration_event_logs", "integration_event_logs_incident_id_fkey", "incident_id", "ticket", "id", "SET NULL"),
    ("integration_event_logs", "integration_event_logs_integration_id_fkey", "integration_id", "integrations", "id", "SET NULL"),
    ("integrations", "integrations_default_category_id_fkey", "default_category_id", "categories", "id", "SET NULL"),
    ("integrations", "integrations_default_subcategory_id_fkey", "default_subcategory_id", "subcategories", "id", "SET NULL"),
    ("problem_investigation_requests", "problem_investigation_requests_assigned_reviewer_id_fkey", "assigned_reviewer_id", "user", "id", "SET NULL"),
    ("problem_investigation_requests", "problem_investigation_requests_target_assignment_group_id_fkey", "target_assignment_group_id", "assignment_groups", "id", "SET NULL"),
    ("problem_tasks", "problem_tasks_assigned_by_id_fkey", "assigned_by_id", "user", "id", "SET NULL"),
    ("problem_tasks", "problem_tasks_reviewed_by_id_fkey", "reviewed_by_id", "user", "id", "SET NULL"),
    ("problems", "problems_duplicate_of_id_fkey", "duplicate_of_id", "problems", "id", "SET NULL"),
    ("problems", "problems_fix_owner_id_fkey", "fix_owner_id", "user", "id", "SET NULL"),
    ("problems", "problems_investigation_approved_by_fkey", "investigation_approved_by", "user", "id", "SET NULL"),
    ("problems", "problems_investigation_owner_id_fkey", "investigation_owner_id", "user", "id", "SET NULL"),
    ("problems", "problems_investigation_submitted_by_fkey", "investigation_submitted_by", "user", "id", "SET NULL"),
    ("problems", "problems_kb_article_id_fkey", "kb_article_id", "knowledge_articles", "id", "SET NULL"),
    ("problems", "problems_known_error_approved_by_fkey", "known_error_approved_by", "user", "id", "SET NULL"),
    ("problems", "problems_merged_by_id_fkey", "merged_by_id", "user", "id", "SET NULL"),
    ("problems", "problems_parent_id_fkey", "parent_id", "problems", "id", "SET NULL"),
    ("problems", "problems_primary_technical_owner_id_fkey", "primary_technical_owner_id", "user", "id", "SET NULL"),
    ("problems", "problems_problem_manager_id_fkey", "problem_manager_id", "user", "id", "SET NULL"),
    ("problems", "problems_rca_approved_by_fkey", "rca_approved_by", "user", "id", "SET NULL"),
    ("problems", "problems_rca_submitted_by_fkey", "rca_submitted_by", "user", "id", "SET NULL"),
    ("problems", "problems_sla_id_fkey", "sla_id", "sla", "id", "SET NULL"),
    ("problems", "problems_verified_by_id_fkey", "verified_by_id", "user", "id", "SET NULL"),
    ("problems", "problems_workaround_published_by_fkey", "workaround_published_by", "user", "id", "SET NULL"),
    ("problems", "problems_workaround_reviewed_by_id_fkey", "workaround_reviewed_by_id", "user", "id", "SET NULL"),
    ("problems", "problems_workaround_submitted_by_fkey", "workaround_submitted_by", "user", "id", "SET NULL"),
    ("ticket", "ticket_category_id_fkey", "category_id", "categories", "id", "SET NULL"),
    ("ticket", "ticket_integration_id_fkey", "integration_id", "integrations", "id", "SET NULL"),
    ("ticket", "ticket_subcategory_id_fkey", "subcategory_id", "subcategories", "id", "SET NULL"),
    ("user", "user_problem_assignment_group_id_fkey", "problem_assignment_group_id", "assignment_groups", "id", None),
    ("webhook_delivery_logs", "webhook_delivery_logs_incident_id_fkey", "incident_id", "ticket", "id", "SET NULL"),
    ("webhook_delivery_logs", "webhook_delivery_logs_integration_id_fkey", "integration_id", "integrations", "id", "SET NULL"),
)

_SET_NULL_ALIGN_FKS: tuple[tuple[str, str, str, str, str], ...] = (
    ("admin_system_configs", "admin_system_configs_default_intake_group_id_fkey", "default_intake_group_id", "assignment_groups", "id"),
    ("ticket", "ticket_previous_assignment_group_id_fkey", "previous_assignment_group_id", "assignment_groups", "id"),
)


def _fk_info(conn, table_name: str, column_name: str, ref_table: str) -> Optional[tuple[str, str]]:
    """Return `(conname, confdeltype)` for an existing single-column FK, if any."""
    row = conn.execute(
        text(
            """
            SELECT con.conname, con.confdeltype::text
            FROM pg_constraint con
            JOIN pg_class rel ON rel.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = rel.relnamespace
            JOIN pg_class refrel ON refrel.oid = con.confrelid
            JOIN pg_attribute att ON att.attrelid = rel.oid AND att.attnum = con.conkey[1]
            WHERE n.nspname = 'public'
              AND con.contype = 'f'
              AND array_length(con.conkey, 1) = 1
              AND rel.relname = :tbl
              AND att.attname = :col
              AND refrel.relname = :reftbl
            LIMIT 1
            """
        ),
        {"tbl": table_name, "col": column_name, "reftbl": ref_table},
    ).fetchone()
    return (row[0], row[1]) if row else None


def _clean_orphans(conn, table_name: str, column_name: str, ref_table: str, ref_col: str) -> None:
    conn.execute(
        text(
            f'UPDATE public."{table_name}" t SET "{column_name}" = NULL '
            f'WHERE t."{column_name}" IS NOT NULL '
            f'AND NOT EXISTS (SELECT 1 FROM public."{ref_table}" r WHERE r."{ref_col}" = t."{column_name}");'
        )
    )


def upgrade() -> None:
    conn = op.get_bind()
    insp = inspect(conn)
    existing_tables = set(insp.get_table_names())

    # 1. Drop unused legacy `integration_connectors` table if empty & unreferenced
    if "integration_connectors" in existing_tables:
        cnt = conn.execute(text('SELECT COUNT(*) FROM public."integration_connectors"')).scalar() or 0
        if cnt > 0:
            raise RuntimeError(
                f"Refusing to drop non-empty legacy table 'integration_connectors' ({cnt} rows)."
            )
        op.execute('DROP TABLE public."integration_connectors";')

    # 2. Drop unused `routing_rule_audit_log.created_by_id` (replaced by changed_by_id)
    rral_cols = {c["name"] for c in insp.get_columns("routing_rule_audit_log")}
    if "created_by_id" in rral_cols:
        non_null = conn.execute(
            text('SELECT COUNT(*) FROM public."routing_rule_audit_log" WHERE created_by_id IS NOT NULL')
        ).scalar() or 0
        if non_null > 0:
            raise RuntimeError(
                f"Refusing to drop 'routing_rule_audit_log.created_by_id' with {non_null} non-null values."
            )
        op.execute('ALTER TABLE public."routing_rule_audit_log" DROP COLUMN created_by_id;')

    # 3. Drop the 6 unused legacy `integration_event_logs` columns + obsolete indexes/FK (preserving uq_event_source_external_tenant)
    iel_cols = {c["name"] for c in insp.get_columns("integration_event_logs")}
    present_legacy_cols = [col for col in _LEGACY_EVENT_LOG_COLUMNS if col in iel_cols]
    if present_legacy_cols:
        for col in present_legacy_cols:
            non_null = conn.execute(
                text(f'SELECT COUNT(*) FROM public."integration_event_logs" WHERE "{col}" IS NOT NULL')
            ).scalar() or 0
            if non_null > 0:
                raise RuntimeError(
                    f"Refusing to drop 'integration_event_logs.{col}' with {non_null} non-null values."
                )
        op.execute('ALTER TABLE public."integration_event_logs" DROP CONSTRAINT IF EXISTS "integration_event_logs_ticket_id_fkey";')
        op.execute('DROP INDEX IF EXISTS public."ix_integration_event_logs_ticket_id";')
        op.execute('DROP INDEX IF EXISTS public."ix_integration_event_logs_ticket_number";')
        for col in present_legacy_cols:
            op.execute(f'ALTER TABLE public."integration_event_logs" DROP COLUMN "{col}";')

    # Preserve uq_event_source_external_tenant as an explicit UNIQUE constraint matching ORM
    has_uq_constraint = conn.execute(
        text(
            """
            SELECT 1 FROM pg_constraint con
            JOIN pg_class rel ON rel.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = rel.relnamespace
            WHERE n.nspname = 'public' AND rel.relname = 'integration_event_logs'
              AND con.contype = 'u' AND con.conname = 'uq_event_source_external_tenant'
            """
        )
    ).fetchone()
    if not has_uq_constraint:
        has_uq_index = conn.execute(
            text(
                """
                SELECT 1 FROM pg_indexes
                WHERE schemaname = 'public' AND tablename = 'integration_event_logs'
                  AND indexname = 'uq_event_source_external_tenant'
                """
            )
        ).fetchone()
        if has_uq_index:
            op.execute(
                'ALTER TABLE public."integration_event_logs" '
                'ADD CONSTRAINT uq_event_source_external_tenant UNIQUE USING INDEX uq_event_source_external_tenant;'
            )
        else:
            op.execute(
                'ALTER TABLE public."integration_event_logs" '
                'ADD CONSTRAINT uq_event_source_external_tenant UNIQUE (source_system, external_id, msp_id, customer_id);'
            )

    # 4. Standardize integrations.hmac_config to JSONB NOT NULL DEFAULT '{}'::jsonb
    op.execute(
        """
        UPDATE public."integrations"
        SET hmac_config = '{}'::jsonb
        WHERE hmac_config IS NULL;
        """
    )
    op.execute(
        """
        ALTER TABLE public."integrations"
            ALTER COLUMN hmac_config TYPE JSONB USING hmac_config::jsonb,
            ALTER COLUMN hmac_config SET DEFAULT '{}'::jsonb,
            ALTER COLUMN hmac_config SET NOT NULL;
        """
    )

    # 5. Escalation rules NOT NULL alignment (preserving production constraints)
    op.execute("""UPDATE public."escalation_rules" SET trigger_type = 'time_based' WHERE trigger_type IS NULL OR trigger_type = '';""")
    op.execute("""UPDATE public."escalation_rules" SET trigger_value = 60 WHERE trigger_value IS NULL;""")
    op.execute("""UPDATE public."escalation_rules" SET priority = 'P3 - Moderate' WHERE priority IS NULL OR priority = '';""")
    op.execute("""UPDATE public."escalation_rules" SET action_type = 'reassign_group' WHERE action_type IS NULL OR action_type = '';""")
    op.execute(
        """
        ALTER TABLE public."escalation_rules"
            ALTER COLUMN trigger_type SET NOT NULL,
            ALTER COLUMN trigger_value SET NOT NULL,
            ALTER COLUMN priority SET NOT NULL,
            ALTER COLUMN action_type SET NOT NULL;
        """
    )

    # 6. Defensive backfills + nullability/type/default reconciliation for remaining ORM tables
    op.execute("""UPDATE public."assignment_routing_rule" SET module_type = 'incident' WHERE module_type IS NULL OR module_type = '';""")
    op.execute(
        """
        ALTER TABLE public."assignment_routing_rule"
            ALTER COLUMN module_type SET DEFAULT 'incident',
            ALTER COLUMN module_type SET NOT NULL,
            ALTER COLUMN problem_type SET DEFAULT '*';
        """
    )

    op.execute("""UPDATE public."integration_event_logs" SET duration_ms = 0.0 WHERE duration_ms IS NULL;""")
    op.execute(
        """
        ALTER TABLE public."integration_event_logs"
            ALTER COLUMN duration_ms SET NOT NULL,
            ALTER COLUMN event_type TYPE VARCHAR(100),
            ALTER COLUMN source_system TYPE VARCHAR(100),
            ALTER COLUMN external_id TYPE VARCHAR(255),
            ALTER COLUMN status TYPE VARCHAR(50);
        """
    )

    op.execute("""UPDATE public."problem_tasks" SET task_type = 'application_investigation' WHERE task_type IS NULL OR task_type = '';""")
    op.execute("""UPDATE public."problem_tasks" SET rework_count = 0 WHERE rework_count IS NULL;""")
    op.execute(
        """
        ALTER TABLE public."problem_tasks"
            ALTER COLUMN task_type SET NOT NULL,
            ALTER COLUMN rework_count SET NOT NULL;
        """
    )

    op.execute("""UPDATE public."problems" SET problem_type = 'Reactive' WHERE problem_type IS NULL OR problem_type = '';""")
    op.execute("""UPDATE public."problems" SET work_mode = 'Individual Resolution' WHERE work_mode IS NULL OR work_mode = '';""")
    op.execute("""UPDATE public."problems" SET rca_status = 'Not Started' WHERE rca_status IS NULL OR rca_status = '';""")
    op.execute("""UPDATE public."problems" SET investigation_approval_status = 'Draft' WHERE investigation_approval_status IS NULL OR investigation_approval_status = '';""")
    op.execute("""UPDATE public."problems" SET rca_approval_status = 'Draft' WHERE rca_approval_status IS NULL OR rca_approval_status = '';""")
    op.execute("""UPDATE public."problems" SET fix_status = 'Pending' WHERE fix_status IS NULL OR fix_status = '';""")
    op.execute(
        """
        ALTER TABLE public."problems"
            ALTER COLUMN problem_type SET NOT NULL,
            ALTER COLUMN work_mode SET NOT NULL,
            ALTER COLUMN rca_status SET NOT NULL,
            ALTER COLUMN investigation_approval_status SET NOT NULL,
            ALTER COLUMN rca_approval_status SET NOT NULL,
            ALTER COLUMN fix_status SET NOT NULL;
        """
    )

    op.execute("""UPDATE public."ticket" SET category = 'General IT' WHERE category IS NULL;""")
    op.execute("""ALTER TABLE public."ticket" ALTER COLUMN category SET DEFAULT 'General IT';""")

    op.execute(
        """
        UPDATE public."user"
        SET user_type = CASE
            WHEN customer_id IS NOT NULL OR role = 'customer_admin' THEN 'customer'
            ELSE 'msp'
        END
        WHERE user_type IS NULL OR user_type = '';
        """
    )
    op.execute("""ALTER TABLE public."user" ALTER COLUMN user_type SET NOT NULL;""")

    # 7. Align ON DELETE SET NULL on existing FKs where fresh 0001 used NO ACTION
    for tbl, expected_name, col, ref_tbl, ref_col in _SET_NULL_ALIGN_FKS:
        _clean_orphans(conn, tbl, col, ref_tbl, ref_col)
        info = _fk_info(conn, tbl, col, ref_tbl)
        if info is None:
            op.execute(
                f'ALTER TABLE public."{tbl}" ADD CONSTRAINT "{expected_name}" '
                f'FOREIGN KEY ("{col}") REFERENCES public."{ref_tbl}" ("{ref_col}") ON DELETE SET NULL;'
            )
        elif info[1] != "n":
            existing_name = info[0]
            op.execute(f'ALTER TABLE public."{tbl}" DROP CONSTRAINT "{existing_name}";')
            op.execute(
                f'ALTER TABLE public."{tbl}" ADD CONSTRAINT "{expected_name}" '
                f'FOREIGN KEY ("{col}") REFERENCES public."{ref_tbl}" ("{ref_col}") ON DELETE SET NULL;'
            )

    # 8. Validate orphans and add all missing foreign key constraints safely
    for tbl, fk_name, col, ref_tbl, ref_col, on_delete in _RECONCILE_FOREIGN_KEYS:
        _clean_orphans(conn, tbl, col, ref_tbl, ref_col)
        if _fk_info(conn, tbl, col, ref_tbl) is None:
            on_del_clause = f" ON DELETE {on_delete}" if on_delete else ""
            op.execute(
                f'ALTER TABLE public."{tbl}" ADD CONSTRAINT "{fk_name}" '
                f'FOREIGN KEY ("{col}") REFERENCES public."{ref_tbl}" ("{ref_col}"){on_del_clause};'
            )


def downgrade() -> None:
    """
    Reverts 0003 parity changes back toward 0002/0001-compatible schema.
    Note: Does not recreate unused legacy table `integration_connectors` or unused
    legacy columns (`created_by_id`, 6 obsolete `integration_event_logs` columns).
    """
    conn = op.get_bind()

    # Detach uq_event_source_external_tenant constraint and keep standalone unique index (matching 0001/0002)
    has_uq_constraint = conn.execute(
        text(
            """
            SELECT 1 FROM pg_constraint con
            JOIN pg_class rel ON rel.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = rel.relnamespace
            WHERE n.nspname = 'public' AND rel.relname = 'integration_event_logs'
              AND con.contype = 'u' AND con.conname = 'uq_event_source_external_tenant'
            """
        )
    ).fetchone()
    if has_uq_constraint:
        op.execute('ALTER TABLE public."integration_event_logs" DROP CONSTRAINT "uq_event_source_external_tenant";')
        op.execute(
            'CREATE UNIQUE INDEX IF NOT EXISTS "uq_event_source_external_tenant" '
            'ON public."integration_event_logs" (source_system, external_id, msp_id, customer_id);'
        )

    op.execute(
        """
        ALTER TABLE public."integrations"
            ALTER COLUMN hmac_config DROP DEFAULT,
            ALTER COLUMN hmac_config TYPE JSON USING hmac_config::json,
            ALTER COLUMN hmac_config SET NOT NULL;
        """
    )

    op.execute(
        """
        ALTER TABLE public."escalation_rules"
            ALTER COLUMN trigger_type DROP NOT NULL,
            ALTER COLUMN trigger_value DROP NOT NULL,
            ALTER COLUMN priority DROP NOT NULL,
            ALTER COLUMN action_type DROP NOT NULL;
        """
    )

    op.execute("""ALTER TABLE public."ticket" ALTER COLUMN category DROP DEFAULT;""")

    for tbl, expected_name, col, ref_tbl, ref_col in _SET_NULL_ALIGN_FKS:
        info = _fk_info(conn, tbl, col, ref_tbl)
        if info is not None and info[1] == "n":
            op.execute(f'ALTER TABLE public."{tbl}" DROP CONSTRAINT "{info[0]}";')
            op.execute(
                f'ALTER TABLE public."{tbl}" ADD CONSTRAINT "{expected_name}" '
                f'FOREIGN KEY ("{col}") REFERENCES public."{ref_tbl}" ("{ref_col}");'
            )
