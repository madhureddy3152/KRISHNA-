import logging
import math
from typing import List, Optional, Callable, Dict, Any
from sqlalchemy.orm import Session
from app.modules.incident.repository import incident_repo
from app.modules.incident.schemas import (
    IncidentCreate, IncidentUpdate, WorkNoteCreate, TicketAssignRequest, TicketEscalateRequest,
    TicketTransferRequest, TicketRequestInfoRequest, TicketHoldRequest, TicketResolveRequest, TicketCloseRequest,
    TicketCommentCreate, BulkTicketAssignRequest, TicketReopenRequest, RoutingConfirmationRequest
)
from app.modules.assignment_group.repository import assignment_group_repo
from app.services.email_service import email_service
from app.services.notification_engine import notification_engine, NotificationEvent
from uuid import UUID
from fastapi import HTTPException, status, UploadFile
from sqlalchemy import func, text, desc
from datetime import datetime, timedelta, timezone
import os
import uuid
import json
from app.models.ticket import Ticket, CustomerComment
from app.models.user import User
from app.models.attachment import TicketAttachment
from app.models.assignment_group import AssignmentGroup, GroupMember, GroupManager
from app.models.incident_counter import IncidentCounter
from app.models.sla import SLA
from app.models.msp import MSP

logger = logging.getLogger(__name__)

UPLOAD_DIR = os.path.join(os.getcwd(), "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

def _to_naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize a datetime to naive UTC for consistent SLA arithmetic."""
    if dt is None:
        return None
    if getattr(dt, "tzinfo", None) is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _extract_priority_code(priority: Optional[str]) -> str:
    """Extract canonical priority code (P1..P4) from any priority string."""
    if not priority:
        return "P3"
    p_upper = str(priority).strip().upper()
    if "P1" in p_upper or "CRITICAL" in p_upper:
        return "P1"
    if "P2" in p_upper or "HIGH" in p_upper or "MAJOR" in p_upper:
        return "P2"
    if "P3" in p_upper or "MODERATE" in p_upper or "MEDIUM" in p_upper or "WARN" in p_upper:
        return "P3"
    if "P4" in p_upper or "LOW" in p_upper or "MINOR" in p_upper or "INFO" in p_upper:
        return "P4"
    return p_upper.split("-")[0].strip() if "-" in p_upper else p_upper


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    dt_naive = _to_naive_utc(dt)
    return f"{dt_naive.isoformat()}Z" if dt_naive else None


def recalculate_ticket_sla_on_priority_change(
    db: Session,
    ticket: Ticket,
    old_priority: Optional[str],
    new_priority: Optional[str],
    actor: Optional[User] = None,
    now_utc: Optional[datetime] = None,
    source_label: str = "Incident Update",
    recalculate_deadlines: bool = True,
    commit: bool = False,
) -> Dict[str, Any]:
    """
    Recalculate Response and Resolution SLA deadlines from the incident's original
    created_at timestamp when priority changes, preserve completed timestamps and
    historical breaches, evaluate newly elapsed deadlines, and record timeline + audit
    history in the caller's transaction.
    """
    now_naive = _to_naive_utc(now_utc) or datetime.utcnow()
    old_prio_str = (old_priority or "").strip()
    new_prio_str = (new_priority or "").strip()
    old_code = _extract_priority_code(old_prio_str)
    new_code = _extract_priority_code(new_prio_str)

    if old_code == new_code and old_prio_str.lower() == new_prio_str.lower():
        return {"changed": False}
    if old_code == new_code and old_prio_str and new_prio_str:
        return {"changed": False}

    prev_resp_due = ticket.response_sla_due
    prev_res_due = ticket.resolution_sla_due
    prev_sla_id = ticket.sla_id

    is_escalated_to_msp = bool(
        ticket.customer_id is not None and (
            getattr(ticket, "waiting_for_msp", False)
            or getattr(ticket, "is_escalated", False)
            or getattr(ticket, "status", None) in ["Pending MSP", "Escalated to MSP", "Escalated"]
            or str(getattr(ticket, "current_owner", "") or "").startswith("MSP")
            or not getattr(ticket, "support_team_available", True)
        )
    )

    sla_policy = None
    if recalculate_deadlines:
        sla_policy = _get_sla_policy(
            db,
            new_prio_str or new_code,
            ticket.customer_id,
            ticket.msp_id,
            is_escalated_to_msp=is_escalated_to_msp,
        )

        if sla_policy:
            from app.services.sla_calculator import calculate_sla_due_date

            created_anchor = _to_naive_utc(ticket.created_at) or now_naive
            if is_escalated_to_msp and getattr(ticket, "escalated_at", None):
                resp_anchor = _to_naive_utc(ticket.response_sla_start or ticket.escalated_at) or created_anchor
                res_anchor = _to_naive_utc(ticket.resolution_sla_start or ticket.escalated_at) or created_anchor
            else:
                # Always anchor SLA recalculation to original created_at; never restart SLA timers
                resp_anchor = created_anchor
                res_anchor = created_anchor
                if ticket.response_sla_start is None:
                    ticket.response_sla_start = created_anchor
                if ticket.resolution_sla_start is None:
                    ticket.resolution_sla_start = created_anchor

            bh_kwargs = {
                "business_hours_mode": getattr(sla_policy, "business_hours_mode", "24x7"),
                "business_hours_text": getattr(sla_policy, "business_hours_text", None),
                "business_days": getattr(sla_policy, "business_days", None),
                "business_hours_start": getattr(sla_policy, "business_hours_start", None),
                "business_hours_end": getattr(sla_policy, "business_hours_end", None),
                "timezone_str": getattr(sla_policy, "timezone", None),
            }

            new_resp_due = calculate_sla_due_date(resp_anchor, sla_policy.response_time_minutes, **bh_kwargs)
            new_res_due = calculate_sla_due_date(res_anchor, sla_policy.resolution_time_minutes, **bh_kwargs)

            if new_resp_due is not None:
                ticket.response_sla_due = new_resp_due
            if new_res_due is not None:
                ticket.resolution_sla_due = new_res_due
            ticket.sla_due_at = ticket.resolution_sla_due or ticket.response_sla_due
            ticket.sla_id = sla_policy.id

            # Compute accumulated pause seconds (historical + active hold if currently paused)
            paused_seconds = ticket.total_paused_seconds or 0
            if getattr(ticket, "sla_paused", False) and getattr(ticket, "sla_paused_at", None):
                paused_at_naive = _to_naive_utc(ticket.sla_paused_at)
                if paused_at_naive and now_naive > paused_at_naive:
                    paused_seconds += int((now_naive - paused_at_naive).total_seconds())

            is_sla_paused = bool(
                getattr(ticket, "sla_paused", False)
                or ticket.status in ["On Hold", "Waiting for Customer", "Pending Customer", "Pending Vendor"]
            )
            is_resolved_or_closed = bool(
                getattr(ticket, "resolved_at", None)
                or getattr(ticket, "closed_at", None)
                or ticket.status in ["Resolved", "Closed"]
            )
            is_response_completed = bool(
                getattr(ticket, "accepted_at", None)
                or getattr(ticket, "acknowledged_at", None)
                or getattr(ticket, "assigned_to_id", None)
                or is_resolved_or_closed
                or ticket.status in [
                    "Assigned", "In Progress", "Work In Progress",
                    "Waiting for Customer", "Pending Customer", "Pending Vendor",
                    "On Hold", "Reopened",
                ]
            )

            # Never clear historical breaches; mark newly elapsed applicable SLAs as breached
            if not ticket.response_breached and not is_response_completed and not is_sla_paused and ticket.response_sla_due:
                effective_resp_due = _to_naive_utc(ticket.response_sla_due) + timedelta(seconds=paused_seconds)
                if now_naive > effective_resp_due:
                    ticket.response_breached = True
                    ticket.sla_breached_at = ticket.sla_breached_at or now_naive

            if not ticket.resolution_breached and not is_resolved_or_closed and not is_sla_paused and ticket.resolution_sla_due:
                effective_res_due = _to_naive_utc(ticket.resolution_sla_due) + timedelta(seconds=paused_seconds)
                if now_naive > effective_res_due:
                    ticket.resolution_breached = True
                    ticket.sla_breached_at = ticket.sla_breached_at or now_naive

            db.add(ticket)

    changed_at_iso = _iso_utc(now_naive)
    prev_resp_iso = _iso_utc(prev_resp_due)
    new_resp_iso = _iso_utc(ticket.response_sla_due)
    prev_res_iso = _iso_utc(prev_res_due)
    new_res_iso = _iso_utc(ticket.resolution_sla_due)

    actor_name = (
        getattr(actor, "full_name", None)
        or getattr(actor, "email", None)
        or source_label
    )
    actor_id_str = str(actor.id) if actor and getattr(actor, "id", None) else "system"

    timeline_desc = (
        f"Priority changed from {old_prio_str or 'Unset'} to {new_prio_str} "
        f"by {actor_name} (Agent ID: {actor_id_str}) at {changed_at_iso}. "
        f"Response SLA: {prev_resp_iso or 'None'} -> {new_resp_iso or 'None'}. "
        f"Resolution SLA: {prev_res_iso or 'None'} -> {new_res_iso or 'None'}."
    )
    incident_repo.log_timeline(
        db,
        ticket.id,
        "PRIORITY_CHANGED",
        timeline_desc,
        actor_id=actor.id if actor else None,
        commit=False,
        msp_id=ticket.msp_id,
        customer_id=ticket.customer_id,
    )

    audit_payload = {
        "event": "priority_changed",
        "source": source_label,
        "ticket_id": str(ticket.id),
        "ticket_number": ticket.ticket_number,
        "old_priority": old_prio_str or None,
        "new_priority": new_prio_str,
        "agent_id": actor_id_str,
        "changed_at": changed_at_iso,
        "sla_anchor_created_at": _iso_utc(ticket.created_at),
        "previous_response_sla_due": prev_resp_iso,
        "new_response_sla_due": new_resp_iso,
        "previous_resolution_sla_due": prev_res_iso,
        "new_resolution_sla_due": new_res_iso,
        "previous_sla_id": str(prev_sla_id) if prev_sla_id else None,
        "new_sla_id": str(ticket.sla_id) if ticket.sla_id else None,
        "response_breached": bool(ticket.response_breached),
        "resolution_breached": bool(ticket.resolution_breached),
        "customer_id": str(ticket.customer_id) if ticket.customer_id else None,
        "msp_id": str(ticket.msp_id) if ticket.msp_id else None,
    }
    incident_repo.log_audit(
        db,
        "INCIDENT_PRIORITY_CHANGED",
        "Ticket",
        ticket.id,
        actor=actor,
        details=json.dumps(audit_payload),
        commit=False,
    )

    if commit:
        db.commit()
        db.refresh(ticket)
    else:
        db.flush()

    return {
        "changed": True,
        "old_priority": old_prio_str,
        "new_priority": new_prio_str,
        "sla_id": str(sla_policy.id) if sla_policy else None,
        "previous_response_sla_due": prev_resp_iso,
        "new_response_sla_due": new_resp_iso,
        "previous_resolution_sla_due": prev_res_iso,
        "new_resolution_sla_due": new_res_iso,
    }


def _is_ticket_msp_scoped(ticket: Ticket) -> bool:
    """Determine whether routing should run in MSP scope vs CUSTOMER scope."""
    if not getattr(ticket, "customer_id", None):
        return True
    if getattr(ticket, "waiting_for_msp", False) or getattr(ticket, "is_escalated", False):
        return True
    if getattr(ticket, "status", None) in ("Pending MSP", "Escalated", "Escalated to MSP"):
        return True
    if str(getattr(ticket, "current_owner", "") or "").startswith("MSP"):
        return True
    if getattr(ticket, "support_team_available", True) is False:
        return True
    return False


def _validate_target_group_for_ticket(
    db: Session,
    ticket: Ticket,
    target_group_id: UUID,
) -> AssignmentGroup:
    """Fetch target group and enforce strict MSP tenant & customer boundary."""
    target_group = assignment_group_repo.get_by_id(db, target_group_id)
    if not target_group or not getattr(target_group, "is_active", True):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Target assignment group not found or inactive.")

    target_mod = (getattr(target_group, "module_type", None) or "incident").lower().strip()
    target_gt = (getattr(target_group, "group_type", None) or "").lower().strip()
    if target_mod == "problem" or "problem" in target_gt:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Incidents cannot be routed to Problem Management groups."
        )

    if ticket.msp_id and target_group.msp_id and str(target_group.msp_id) != str(ticket.msp_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Cannot route incident to an assignment group in a different MSP tenant."
        )

    is_msp_owned = _is_ticket_msp_scoped(ticket)
    if not is_msp_owned and ticket.customer_id:
        if getattr(target_group, "owner_type", None) == "MSP" or not target_group.customer_id or str(target_group.customer_id) != str(ticket.customer_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Customer incidents can only be routed to assignment groups belonging to the same customer."
            )
    else:
        if ticket.customer_id and target_group.customer_id and str(target_group.customer_id) != str(ticket.customer_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Cannot route incident to a different customer's assignment group."
            )
        if not ticket.customer_id and (target_group.customer_id is not None or getattr(target_group, "owner_type", None) == "CUSTOMER"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: MSP-internal incidents cannot be routed to a customer assignment group."
            )
    return target_group


def _execute_confirmed_group_reassignment(
    db: Session,
    ticket: Ticket,
    target_group: AssignmentGroup,
    matched_rule_name: Optional[str] = None,
    actor: Optional[User] = None,
    now_utc: Optional[datetime] = None,
    notes: Optional[str] = None,
    source_label: str = "Category Routing Confirmation",
    action_type: str = "INCIDENT_ROUTING_REASSIGNMENT_CONFIRMED",
) -> Dict[str, Any]:
    """
    Reassign ticket to target_group, clear any previous assignee, place in the new group's
    Available Queue (status='New'), preserve SLA deadlines, and write timeline + audit log.
    """
    now_naive = _to_naive_utc(now_utc) or datetime.utcnow()
    prev_group_id = ticket.assignment_group_id
    prev_group_name = ticket.assigned_group or "Unassigned"
    prev_assignee_id = ticket.assigned_to_id
    prev_assignee_name = None
    if prev_assignee_id:
        prev_user = db.query(User).filter(User.id == prev_assignee_id).first()
        prev_assignee_name = (prev_user.full_name or prev_user.email) if prev_user else str(prev_assignee_id)

    ticket.assignment_group_id = target_group.id
    ticket.assigned_group = target_group.name
    ticket.group_assigned_at = now_naive
    ticket.assigned_to_id = None
    ticket.assigned_to = None
    ticket.accepted_at = None
    if ticket.status not in ("Resolved", "Closed", "Cancelled"):
        ticket.status = "New"

    is_msp_target = _is_ticket_msp_scoped(ticket) or getattr(target_group, "owner_type", None) == "MSP" or not getattr(target_group, "customer_id", None)
    ticket.current_owner = f"MSP ({target_group.name})" if is_msp_target else f"Customer ({target_group.name})"

    cf = dict(ticket.custom_fields or {})
    cf.pop("pending_routing_suggestion", None)
    ticket.custom_fields = cf
    db.add(ticket)

    actor_name = getattr(actor, "full_name", None) or getattr(actor, "email", None) or source_label
    actor_id_str = str(actor.id) if actor and getattr(actor, "id", None) else "system"
    rule_clause = f" via rule '{matched_rule_name}'" if matched_rule_name else ""
    notes_clause = f" Notes: {notes.strip()}" if notes and notes.strip() else ""
    cleared_clause = f" Previous assignee '{prev_assignee_name}' cleared; incident moved to '{target_group.name}' Available Queue." if prev_assignee_id else f" Incident moved to '{target_group.name}' Available Queue."

    tl_desc = (
        f"Routing reassignment confirmed by {actor_name}{rule_clause}. "
        f"Group changed from '{prev_group_name}' to '{target_group.name}'.{cleared_clause}{notes_clause}"
    )
    incident_repo.log_timeline(
        db,
        ticket.id,
        "Routing Reassignment Confirmed",
        tl_desc,
        actor_id=actor.id if actor else None,
        commit=False,
        msp_id=ticket.msp_id,
        customer_id=ticket.customer_id,
    )
    audit_details = {
        "event": "routing_reassignment_confirmed",
        "source": source_label,
        "ticket_id": str(ticket.id),
        "ticket_number": ticket.ticket_number,
        "category": ticket.category,
        "subcategory": ticket.subcategory,
        "matched_rule_name": matched_rule_name,
        "previous_group_id": str(prev_group_id) if prev_group_id else None,
        "previous_group_name": prev_group_name,
        "new_group_id": str(target_group.id),
        "new_group_name": target_group.name,
        "previous_assigned_to_id": str(prev_assignee_id) if prev_assignee_id else None,
        "previous_agent_name": prev_assignee_name,
        "moved_to_available_queue": True,
        "actor_id": actor_id_str,
        "timestamp": _iso_utc(now_naive),
        "notes": notes,
    }
    incident_repo.log_audit(
        db,
        action_type,
        "Ticket",
        ticket.id,
        actor=actor,
        details=json.dumps(audit_details),
        commit=False,
    )
    db.flush()

    return {
        "reassigned": True,
        "previous_group_id": str(prev_group_id) if prev_group_id else None,
        "previous_group_name": prev_group_name,
        "new_group_id": str(target_group.id),
        "new_group_name": target_group.name,
        "previous_assigned_to_id": str(prev_assignee_id) if prev_assignee_id else None,
        "previous_agent_name": prev_assignee_name,
        "matched_rule_name": matched_rule_name,
    }


def apply_category_routing_on_update(
    db: Session,
    ticket: Ticket,
    prev_category: Optional[str],
    prev_subcategory: Optional[str],
    prev_group_id: Optional[UUID],
    prev_group_name: Optional[str] = None,
    actor: Optional[User] = None,
    now_utc: Optional[datetime] = None,
    source_label: str = "Incident Update",
    explicit_group_changed: bool = False,
    confirm_reassignment: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Re-evaluate Category/Subcategory routing rules when category or subcategory changes.
    - Available Queue tickets auto-update assignment group without changing SLAs.
    - Already assigned / In Progress tickets store a routing suggestion for explicit confirmation.
    - If no rule matches (or same group), preserves existing assignment.
    - Always logs category change and routing decisions in timeline + audit history.
    """
    now_naive = _to_naive_utc(now_utc) or datetime.utcnow()
    old_cat = (prev_category or "").strip()
    new_cat = (ticket.category or "").strip()
    old_sub = (prev_subcategory or "").strip()
    new_sub = (ticket.subcategory or "").strip()

    cat_changed = old_cat.lower() != new_cat.lower()
    sub_changed = old_sub.lower() != new_sub.lower()
    if not cat_changed and not sub_changed:
        return {"category_changed": False, "reassigned": False}

    cf = dict(ticket.custom_fields or {})
    actor_name = getattr(actor, "full_name", None) or getattr(actor, "email", None) or source_label
    actor_id_str = str(actor.id) if actor and getattr(actor, "id", None) else "system"
    old_grp_label = prev_group_name or ticket.assigned_group or "Unassigned"

    change_parts = []
    if cat_changed:
        change_parts.append(f"Category changed from '{old_cat or 'Unset'}' to '{new_cat or 'Unset'}'")
    if sub_changed:
        change_parts.append(f"Subcategory changed from '{old_sub or 'None'}' to '{new_sub or 'None'}'")
    change_summary = ". ".join(change_parts) + "."

    if explicit_group_changed:
        cf.pop("pending_routing_suggestion", None)
        ticket.custom_fields = cf
        incident_repo.log_timeline(
            db,
            ticket.id,
            "CATEGORY_CHANGED",
            f"{change_summary} Assignment group explicitly updated to '{ticket.assigned_group or 'Unassigned'}' by {actor_name}.",
            actor_id=actor.id if actor else None,
            commit=False,
            msp_id=ticket.msp_id,
            customer_id=ticket.customer_id,
        )
        incident_repo.log_audit(
            db,
            "INCIDENT_CATEGORY_CHANGED",
            "Ticket",
            ticket.id,
            actor=actor,
            details=json.dumps({
                "event": "category_changed",
                "outcome": "explicit_group_override",
                "old_category": old_cat or None,
                "new_category": new_cat or None,
                "old_subcategory": old_sub or None,
                "new_subcategory": new_sub or None,
                "assignment_group_id": str(ticket.assignment_group_id) if ticket.assignment_group_id else None,
                "assignment_group": ticket.assigned_group,
                "actor_id": actor_id_str,
                "changed_at": _iso_utc(now_naive),
            }),
            commit=False,
        )
        db.flush()
        return {"category_changed": True, "reassigned": False, "outcome": "explicit_group_override"}

    from app.modules.routing_engine.service import routing_engine_service

    cust_name = ticket.customer_name
    if not cust_name and ticket.customer_id:
        from app.models.customer import Customer
        cust_obj = db.query(Customer).filter(Customer.id == ticket.customer_id).first()
        if cust_obj:
            cust_name = cust_obj.name

    eval_data = {
        "category": ticket.category,
        "category_id": ticket.category_id,
        "subcategory": ticket.subcategory,
        "subcategory_id": ticket.subcategory_id,
        "priority": ticket.priority,
        "impact": ticket.impact,
        "urgency": ticket.urgency,
        "source": ticket.source or "ITSM",
        "integration_id": ticket.integration_id,
        "department": ticket.department,
        "customer_id": ticket.customer_id,
        "customer_name": cust_name,
        "msp_id": ticket.msp_id,
    }
    matched_rule, cand_group, _logs = routing_engine_service.evaluate_ticket_routing(
        db,
        eval_data,
        customer_id=ticket.customer_id,
        msp_id=ticket.msp_id,
        support_team_available=bool(getattr(ticket, "support_team_available", True)),
        is_msp_owned=_is_ticket_msp_scoped(ticket),
    )

    # Case 1 & 2: No matching rule OR already in the matched group -> preserve existing assignment
    if not matched_rule or not cand_group or (prev_group_id and str(cand_group.id) == str(prev_group_id)):
        outcome = "same_group" if (cand_group and prev_group_id and str(cand_group.id) == str(prev_group_id)) else "no_rule_matched"
        cf.pop("pending_routing_suggestion", None)
        ticket.custom_fields = cf
        note_suffix = (
            f" Matching rule '{matched_rule.rule_name}' already targets '{cand_group.name}'."
            if outcome == "same_group"
            else f" No matching routing rule found; current assignment ('{old_grp_label}') preserved."
        )
        incident_repo.log_timeline(
            db,
            ticket.id,
            "CATEGORY_CHANGED",
            f"{change_summary} Updated by {actor_name}.{note_suffix}",
            actor_id=actor.id if actor else None,
            commit=False,
            msp_id=ticket.msp_id,
            customer_id=ticket.customer_id,
        )
        incident_repo.log_audit(
            db,
            "INCIDENT_CATEGORY_CHANGED",
            "Ticket",
            ticket.id,
            actor=actor,
            details=json.dumps({
                "event": "category_changed",
                "outcome": outcome,
                "old_category": old_cat or None,
                "new_category": new_cat or None,
                "old_subcategory": old_sub or None,
                "new_subcategory": new_sub or None,
                "preserved_group_id": str(prev_group_id) if prev_group_id else None,
                "preserved_group_name": old_grp_label,
                "preserved_assigned_to_id": str(ticket.assigned_to_id) if ticket.assigned_to_id else None,
                "actor_id": actor_id_str,
                "changed_at": _iso_utc(now_naive),
            }),
            commit=False,
        )
        db.flush()
        return {"category_changed": True, "reassigned": False, "outcome": outcome}

    is_terminal = (ticket.status or "") in ("Resolved", "Closed", "Cancelled")
    is_available_queue = (ticket.assigned_to_id is None) and (
        (ticket.status or "New") in ("New", "Open", "Unassigned", "Pending MSP", "")
    )

    # Case 3: Available Queue -> automatically update assignment group without changing SLAs
    if is_available_queue and not is_terminal:
        ticket.assignment_group_id = cand_group.id
        ticket.assigned_group = cand_group.name
        ticket.group_assigned_at = now_naive
        ticket.assigned_to_id = None
        is_msp_target = _is_ticket_msp_scoped(ticket) or getattr(cand_group, "owner_type", None) == "MSP" or not getattr(cand_group, "customer_id", None)
        ticket.current_owner = f"MSP ({cand_group.name})" if is_msp_target else f"Customer ({cand_group.name})"
        cf.pop("pending_routing_suggestion", None)
        ticket.custom_fields = cf
        db.add(ticket)

        incident_repo.log_timeline(
            db,
            ticket.id,
            "CATEGORY_CHANGED",
            (
                f"{change_summary} Updated by {actor_name}. "
                f"Auto-routed via rule '{matched_rule.rule_name}': Group '{old_grp_label}' -> '{cand_group.name}'."
            ),
            actor_id=actor.id if actor else None,
            commit=False,
            msp_id=ticket.msp_id,
            customer_id=ticket.customer_id,
        )
        incident_repo.log_audit(
            db,
            "INCIDENT_CATEGORY_ROUTED",
            "Ticket",
            ticket.id,
            actor=actor,
            details=json.dumps({
                "event": "category_auto_routed",
                "source": source_label,
                "old_category": old_cat or None,
                "new_category": new_cat or None,
                "old_subcategory": old_sub or None,
                "new_subcategory": new_sub or None,
                "matched_rule_id": str(matched_rule.id),
                "matched_rule_name": matched_rule.rule_name,
                "previous_group_id": str(prev_group_id) if prev_group_id else None,
                "previous_group_name": old_grp_label,
                "new_group_id": str(cand_group.id),
                "new_group_name": cand_group.name,
                "actor_id": actor_id_str,
                "changed_at": _iso_utc(now_naive),
            }),
            commit=False,
        )
        db.flush()
        return {
            "category_changed": True,
            "reassigned": True,
            "outcome": "auto_routed",
            "previous_group_id": str(prev_group_id) if prev_group_id else None,
            "previous_group_name": old_grp_label,
            "new_group_id": str(cand_group.id),
            "new_group_name": cand_group.name,
            "matched_rule_name": matched_rule.rule_name,
        }

    # Case 4: Already Assigned or In Progress (non-terminal) -> suggest & require explicit confirmation
    if is_terminal:
        cf.pop("pending_routing_suggestion", None)
        ticket.custom_fields = cf
        incident_repo.log_timeline(
            db,
            ticket.id,
            "CATEGORY_CHANGED",
            f"{change_summary} Updated by {actor_name}. Incident is '{ticket.status}'; assignment preserved.",
            actor_id=actor.id if actor else None,
            commit=False,
            msp_id=ticket.msp_id,
            customer_id=ticket.customer_id,
        )
        incident_repo.log_audit(
            db,
            "INCIDENT_CATEGORY_CHANGED",
            "Ticket",
            ticket.id,
            actor=actor,
            details=json.dumps({
                "event": "category_changed",
                "outcome": "terminal_preserved",
                "old_category": old_cat or None,
                "new_category": new_cat or None,
                "old_subcategory": old_sub or None,
                "new_subcategory": new_sub or None,
                "actor_id": actor_id_str,
                "changed_at": _iso_utc(now_naive),
            }),
            commit=False,
        )
        db.flush()
        return {"category_changed": True, "reassigned": False, "outcome": "terminal_preserved"}

    # Log the category change itself before confirmation handling
    incident_repo.log_timeline(
        db,
        ticket.id,
        "CATEGORY_CHANGED",
        (
            f"{change_summary} Updated by {actor_name}. "
            f"Rule '{matched_rule.rule_name}' suggests group '{cand_group.name}' (awaiting agent confirmation)."
        ),
        actor_id=actor.id if actor else None,
        commit=False,
        msp_id=ticket.msp_id,
        customer_id=ticket.customer_id,
    )

    if confirm_reassignment is True:
        incident_repo.log_audit(
            db,
            "INCIDENT_CATEGORY_CHANGED",
            "Ticket",
            ticket.id,
            actor=actor,
            details=json.dumps({
                "event": "category_changed",
                "outcome": "confirmed_inline",
                "old_category": old_cat or None,
                "new_category": new_cat or None,
                "old_subcategory": old_sub or None,
                "new_subcategory": new_sub or None,
                "actor_id": actor_id_str,
                "changed_at": _iso_utc(now_naive),
            }),
            commit=False,
        )
        reassign_res = _execute_confirmed_group_reassignment(
            db,
            ticket,
            cand_group,
            matched_rule_name=matched_rule.rule_name,
            actor=actor,
            now_utc=now_naive,
            source_label=source_label,
        )
        return {"category_changed": True, **reassign_res, "outcome": "confirmed_reassignment"}

    if confirm_reassignment is False:
        cf.pop("pending_routing_suggestion", None)
        ticket.custom_fields = cf
        db.add(ticket)
        incident_repo.log_audit(
            db,
            "INCIDENT_ROUTING_REASSIGNMENT_KEPT",
            "Ticket",
            ticket.id,
            actor=actor,
            details=json.dumps({
                "event": "routing_reassignment_kept",
                "old_category": old_cat or None,
                "new_category": new_cat or None,
                "old_subcategory": old_sub or None,
                "new_subcategory": new_sub or None,
                "suggested_group_id": str(cand_group.id),
                "suggested_group_name": cand_group.name,
                "retained_group_id": str(prev_group_id) if prev_group_id else None,
                "retained_group_name": old_grp_label,
                "retained_assigned_to_id": str(ticket.assigned_to_id) if ticket.assigned_to_id else None,
                "actor_id": actor_id_str,
                "changed_at": _iso_utc(now_naive),
            }),
            commit=False,
        )
        db.flush()
        return {"category_changed": True, "reassigned": False, "outcome": "kept_current_assignment"}

    suggestion = {
        "suggested_group_id": str(cand_group.id),
        "suggested_group_name": cand_group.name,
        "matched_rule_id": str(matched_rule.id),
        "matched_rule_name": matched_rule.rule_name,
        "category": ticket.category,
        "subcategory": ticket.subcategory,
        "current_group_id": str(prev_group_id) if prev_group_id else None,
        "current_group_name": old_grp_label,
        "requires_confirmation": True,
    }
    cf["pending_routing_suggestion"] = suggestion
    ticket.custom_fields = cf
    db.add(ticket)
    incident_repo.log_audit(
        db,
        "INCIDENT_CATEGORY_CHANGED",
        "Ticket",
        ticket.id,
        actor=actor,
        details=json.dumps({
            "event": "category_changed",
            "outcome": "confirmation_required",
            "old_category": old_cat or None,
            "new_category": new_cat or None,
            "old_subcategory": old_sub or None,
            "new_subcategory": new_sub or None,
            "current_group_id": str(prev_group_id) if prev_group_id else None,
            "current_group_name": old_grp_label,
            "suggested_group_id": str(cand_group.id),
            "suggested_group_name": cand_group.name,
            "matched_rule_id": str(matched_rule.id),
            "matched_rule_name": matched_rule.rule_name,
            "actor_id": actor_id_str,
            "changed_at": _iso_utc(now_naive),
        }),
        commit=False,
    )
    db.flush()
    return {
        "category_changed": True,
        "reassigned": False,
        "outcome": "confirmation_required",
        "routing_suggestion": suggestion,
    }


def _normalize_routing_method(method: Optional[str]) -> str:
    """
    Normalizes routing method string to canonical representation:
    'Round Robin', 'Least Loaded', or 'Manual Claim'.
    """
    if not method:
        return "Manual Claim"
    clean = str(method).replace("-", " ").replace("_", " ").strip().lower()
    if clean in ("round robin", "roundrobin"):
        return "Round Robin"
    elif clean in ("least loaded", "leastloaded", "load balancing", "loadbalancing"):
        return "Least Loaded"
    return "Manual Claim"

def calculate_priority_from_matrix(
    db: Session,
    impact: Optional[str],
    urgency: Optional[str],
    customer_id: Optional[object] = None,
    msp_id: Optional[object] = None
) -> str:
    """
    Calculates incident priority based on Impact x Urgency using the Priority Matrix.
    Preserves ITIL standard matrix as default and tenant overrides from IncidentPriorityMatrix.
    """
    if not impact or not urgency:
        return "P3 - Moderate"
    
    imp_str = str(impact).strip()
    urg_str = str(urgency).strip()
    
    imp_clean = "High" if "high" in imp_str.lower() or "1" in imp_str else "Medium" if "medium" in imp_str.lower() or "2" in imp_str else "Low"
    urg_clean = "High" if "high" in urg_str.lower() or "1" in urg_str else "Medium" if "medium" in urg_str.lower() or "2" in urg_str else "Low"
    
    try:
        from app.models.incident_form_config import IncidentPriorityMatrix
        from sqlalchemy import func
        q = db.query(IncidentPriorityMatrix).filter(
            func.lower(func.trim(IncidentPriorityMatrix.impact)) == imp_clean.lower(),
            func.lower(func.trim(IncidentPriorityMatrix.urgency)) == urg_clean.lower(),
            IncidentPriorityMatrix.is_deleted == False
        )
        if customer_id:
            row = q.filter(IncidentPriorityMatrix.customer_id == customer_id).first()
            if row and row.priority:
                return row.priority
        if msp_id:
            row = q.filter(IncidentPriorityMatrix.msp_id == msp_id, IncidentPriorityMatrix.customer_id.is_(None)).first()
            if row and row.priority:
                return row.priority
        row = q.first()
        if row and row.priority:
            return row.priority
    except Exception:
        pass
    
    # Standard ITIL matrix
    matrix = {
        ("High", "High"): "P1 - Critical",
        ("High", "Medium"): "P2 - High",
        ("High", "Low"): "P3 - Moderate",
        ("Medium", "High"): "P2 - High",
        ("Medium", "Medium"): "P3 - Moderate",
        ("Medium", "Low"): "P4 - Low",
        ("Low", "High"): "P3 - Moderate",
        ("Low", "Medium"): "P4 - Low",
        ("Low", "Low"): "P4 - Low",
    }
    return matrix.get((imp_clean, urg_clean), "P3 - Moderate")

def _get_sla_policy(
    db: Session, 
    priority: str, 
    customer_id: Optional[object] = None, 
    msp_id: Optional[object] = None,
    is_escalated_to_msp: bool = False
):
    from sqlalchemy import or_
    from app.models.sla import SLA
    from app.models.msp import MSP
    from app.models.customer import Customer
    from app.models.admin_config import AdminSystemConfig
    from app.modules.sla.api import _resolve_customer_uuid

    if not priority:
        priority = "P3 - Moderate"

    p_code = _extract_priority_code(priority)

    def match_priority(sla_rec) -> bool:
        rec_priority = (sla_rec.priority or "").strip()
        rec_p_code = _extract_priority_code(rec_priority)
        return rec_priority.lower() == priority.strip().lower() or rec_p_code == p_code

    def is_tier_name_match(sla_rec, target_tier_str: str) -> bool:
        if not target_tier_str:
            return False
        clean_target = target_tier_str.split("(")[0].strip().lower()
        clean_target_norm = clean_target.replace("_", " ").strip()
        
        s_name = (sla_rec.name or "").lower().strip()
        s_tier = (getattr(sla_rec, "tier_name", None) or "").lower().strip()
        s_tier_norm = s_tier.replace("_", " ").strip()
        
        # 1. Primary match: tier_name matches target tier (strict multi-tier template match)
        if s_tier:
            return (
                clean_target == s_tier or
                clean_target_norm == s_tier_norm or
                clean_target in s_tier or
                s_tier in clean_target or
                clean_target_norm in s_tier_norm or
                s_tier_norm in clean_target_norm or
                s_tier.startswith(clean_target) or
                clean_target.startswith(s_tier)
            )
        
        # 2. Secondary fallback (legacy untiered rows ONLY):
        return (
            s_name.startswith(f"{clean_target} -") or
            s_name.startswith(f"{clean_target_norm} -") or
            s_name == clean_target or
            s_name == clean_target_norm or
            (s_tier and s_name.startswith(f"{s_tier} -"))
        )

    resolved_cust_uuid = _resolve_customer_uuid(db, customer_id)
    cust_msp_id = msp_id
    selected_sla_tier_name = None
    cust_obj = None

    # ──────────────────────────────────────────────────────────────────────────
    # CASE 1: Customer Incident (customer_id is present)
    # ──────────────────────────────────────────────────────────────────────────
    if resolved_cust_uuid:
        cust_obj = db.query(Customer).filter(Customer.id == resolved_cust_uuid).first()
        if cust_obj:
            if cust_obj.msp_id:
                cust_msp_id = cust_obj.msp_id
            selected_sla_tier_name = (cust_obj.sla_contract or "").strip()

        # 1a. When escalated to MSP or routed directly to MSP:
        # Strictly apply the SLA configured in MSP for that customer (MSP-side SLA policies).
        # Customer-internal SLAs are ignored: "when come msp sla what configured in msp for that customer that only work, don't care about customer in sla"
        if is_escalated_to_msp:
            effective_msp_id = cust_msp_id or msp_id
            if not effective_msp_id:
                first_msp = db.query(MSP).filter(MSP.is_active == True).first() or db.query(MSP).first()
                if first_msp:
                    effective_msp_id = first_msp.id

            # 1. First priority: Match customer's assigned SLA contract/tier from MSP SLA policies
            if selected_sla_tier_name:
                sla_tier_q = db.query(SLA).filter(SLA.customer_id.is_(None))
                if effective_msp_id:
                    sla_tier_q = sla_tier_q.filter(or_(SLA.msp_id == effective_msp_id, SLA.msp_id.is_(None)))
                msp_tier_slas = sla_tier_q.order_by(
                    SLA.tier_name.isnot(None).desc(),
                    SLA.msp_id.isnot(None).desc(),
                    SLA.id.desc()
                ).all()

                for sla_rec in msp_tier_slas:
                    if is_tier_name_match(sla_rec, selected_sla_tier_name) and match_priority(sla_rec):
                        return sla_rec

            # 2. Second priority: Match active MSP SLA policy for this priority
            msp_slas_q = db.query(SLA).filter(SLA.customer_id.is_(None))
            if effective_msp_id:
                msp_slas_q = msp_slas_q.filter(or_(SLA.msp_id == effective_msp_id, SLA.msp_id.is_(None)))
            msp_slas = msp_slas_q.order_by(
                SLA.msp_id.isnot(None).desc(),
                SLA.id.desc()
            ).all()
            for sla_rec in msp_slas:
                if match_priority(sla_rec):
                    return sla_rec

            # 3. Third fallback: Match any global SLA policy for this priority (never auto-seed defaults)
            global_slas = db.query(SLA).filter(
                SLA.customer_id.is_(None),
                SLA.msp_id.is_(None),
            ).order_by(SLA.id.desc()).all()
            for sla_rec in global_slas:
                if match_priority(sla_rec):
                    return sla_rec

            return None

        # 1b. Customer-internal incident (stays with customer internal support team):
        # Fetch SLAs explicitly defined for this Customer tenant (via customer /sla portal) first
        cust_slas = db.query(SLA).filter(
            SLA.customer_id == resolved_cust_uuid
        ).order_by(
            SLA.tier_name.isnot(None).desc(),
            SLA.id.desc()
        ).all()

        if cust_slas:
            if selected_sla_tier_name and selected_sla_tier_name.lower() not in ("none", "null", "no sla", "no_sla", "none (no sla)", ""):
                for sla_rec in cust_slas:
                    if is_tier_name_match(sla_rec, selected_sla_tier_name) and match_priority(sla_rec):
                        return sla_rec
            for sla_rec in cust_slas:
                if match_priority(sla_rec):
                    return sla_rec

        # If customer explicitly configured "None" or "No SLA", then no SLA applies
        if selected_sla_tier_name and selected_sla_tier_name.lower() in ("none", "null", "no sla", "no_sla", "none (no sla)", ""):
            return None

        # Fallback: Customer uses an MSP-assigned SLA contract tier (Customer.sla_contract -> SLA with customer_id IS NULL)
        if selected_sla_tier_name:
            effective_msp_id = cust_msp_id or msp_id
            sla_tier_q = db.query(SLA).filter(SLA.customer_id.is_(None))
            if effective_msp_id:
                sla_tier_q = sla_tier_q.filter(or_(SLA.msp_id == effective_msp_id, SLA.msp_id.is_(None)))
            msp_tier_slas = sla_tier_q.order_by(
                SLA.tier_name.isnot(None).desc(),
                SLA.msp_id.isnot(None).desc(),
                SLA.id.desc()
            ).all()

            for sla_rec in msp_tier_slas:
                if is_tier_name_match(sla_rec, selected_sla_tier_name) and match_priority(sla_rec):
                    return sla_rec

        return None

    # ──────────────────────────────────────────────────────────────────────────
    # CASE 2: MSP Internal Incident (customer_id is None / "None" / "msp_internal")
    # ──────────────────────────────────────────────────────────────────────────
    effective_msp_id = cust_msp_id or msp_id
    if not effective_msp_id:
        first_msp = db.query(MSP).filter(MSP.is_active == True).first() or db.query(MSP).first()
        if first_msp:
            effective_msp_id = first_msp.id

    internal_tier = None
    if effective_msp_id:
        msp_obj = db.query(MSP).filter(MSP.id == effective_msp_id).first()
        if msp_obj and msp_obj.internal_sla_tier:
            internal_tier = msp_obj.internal_sla_tier.strip()
        if not internal_tier:
            admin_cfg = db.query(AdminSystemConfig).filter(
                AdminSystemConfig.msp_id == effective_msp_id,
                AdminSystemConfig.customer_id.is_(None)
            ).first()
            if admin_cfg and admin_cfg.internal_sla_tier:
                internal_tier = admin_cfg.internal_sla_tier.strip()

    # If internal_tier is not configured, or explicitly configured to "None" or "No SLA"
    if not internal_tier or internal_tier.lower() in ("none", "null", "no sla", "no_sla", "none (no sla for internal incidents)", ""):
        return None

    sla_query = db.query(SLA).filter(SLA.customer_id.is_(None))
    if effective_msp_id:
        sla_query = sla_query.filter(or_(SLA.msp_id == effective_msp_id, SLA.msp_id.is_(None)))
    
    internal_slas = sla_query.order_by(
        SLA.tier_name.isnot(None).desc(),
        SLA.msp_id.isnot(None).desc(),
        SLA.id.desc()
    ).all()

    # Match strictly against the configured internal_tier
    for sla_rec in internal_slas:
        if is_tier_name_match(sla_rec, internal_tier) and match_priority(sla_rec):
            return sla_rec

    return None


def _get_sla_targets(
    db: Session, 
    priority: str, 
    customer_id: Optional[object] = None, 
    msp_id: Optional[object] = None,
    is_escalated_to_msp: bool = False
):
    """Unified SLA targets helper returning (response_time_minutes, resolution_time_minutes, sla_id)."""
    sla_policy = _get_sla_policy(db, priority, customer_id, msp_id, is_escalated_to_msp=is_escalated_to_msp)
    if sla_policy:
        return sla_policy.response_time_minutes, sla_policy.resolution_time_minutes, sla_policy.id
    return None, None, None

def is_msp_user(user: Optional[User]) -> bool:
    """Check if user has MSP role/tenant permissions."""
    if not user:
        return False
    _cust_id = getattr(user, "customer_id", None)
    # Any user without a customer_id belongs to the MSP tier
    if not _cust_id:
        return True
    role_lower = (getattr(user, "role", "") or "").lower()
    return role_lower in ["msp_admin", "super_engineer"]

def is_customer_admin_of_ticket(user: Optional[User], ticket: Optional[Ticket]) -> bool:
    """Check if user is an Administrator of the ticket's customer organization."""
    if not user or not ticket:
        return False
    role_lower = (getattr(user, "role", "") or "").lower()
    is_admin_role = role_lower in ["admin", "company_admin", "customer_admin", "administrator"]
    if not is_admin_role:
        return False
    user_cust = getattr(user, "customer_id", None) or getattr(user, "organization_id", None)
    ticket_cust = getattr(ticket, "customer_id", None) or getattr(ticket, "organization_id", None)
    if user_cust and ticket_cust and str(user_cust) == str(ticket_cust):
        return True
    if not ticket_cust and is_admin_role:
        return True
    return False

def is_ticket_msp_escalated(ticket: Optional[Ticket]) -> bool:
    """Check if ticket is escalated to MSP or assigned to an MSP group."""
    if not ticket:
        return False
    # Customer tickets: check if ticket is with MSP
    if getattr(ticket, "customer_id", None):
        if getattr(ticket, "support_team_available", True) is False:
            return True
        if getattr(ticket, "waiting_for_msp", False) or getattr(ticket, "status", None) in ["Pending MSP", "Escalated to MSP", "Escalated"]:
            return True
        if getattr(ticket, "current_owner", "") and str(getattr(ticket, "current_owner", "")).startswith("MSP"):
            return True
        if getattr(ticket, "assignment_group", None):
            grp = ticket.assignment_group
            if getattr(grp, "owner_type", None) == "MSP" or not getattr(grp, "customer_id", None):
                return True
        if getattr(ticket, "assigned_group", None) == "Pending MSP":
            return True
        return False

    # MSP internal tickets (no customer_id)
    return True

def is_ticket_requester_or_creator(user: Optional[User], ticket: Optional[Ticket]) -> bool:
    """Check if user is the creator or requester of the ticket."""
    if not user or not ticket:
        return False
    u_id = str(user.id) if getattr(user, "id", None) else None
    if u_id:
        ticket_req_ids = [
            str(getattr(ticket, "created_by", "")),
            str(getattr(ticket, "created_by_user_id", "")),
            str(getattr(ticket, "requester_id", "")),
            str(getattr(ticket, "requested_for_user_id", ""))
        ]
        if u_id in ticket_req_ids:
            return True
    u_email = getattr(user, "email", None)
    if u_email:
        if getattr(ticket, "created_by_user", None) and u_email == ticket.created_by_user.email:
            return True
        if getattr(ticket, "requester", None) and u_email == ticket.requester.email:
            return True
    return False


class IncidentService:
    def _verify_incident_ownership_for_edit(self, ticket: Ticket, user: User):
        """
        Enforce one-way escalation ownership:
        Once a ticket is escalated to MSP or assigned to an MSP group,
        customer users (including customer admins/agents) cannot modify the ticket.
        They only have view access.
        """
        if not user or user.is_superuser:
            return
        if user.customer_id and is_ticket_msp_escalated(ticket):
            raise HTTPException(
                status_code=403,
                detail="Ticket is escalated to MSP. Customer users have view-only access."
            )

    def _generate_ticket_number(self, db: Session, msp_id: Optional[UUID] = None, ticket_type: str = "incident") -> str:
        """
        Generates the next sequential ticket number strictly scoped to the specified MSP tenant.
        Uses atomic database UPDATE ... RETURNING or INSERT ... ON CONFLICT
        on the incident_counters table to guarantee concurrency safety without collisions or table contention.
        """
        if not msp_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot create incident: Unable to resolve mandatory MSP tenant context."
            )

        prefix = "SR" if ticket_type == "service_request" else "INC"
        msp_id_str = str(msp_id)

        # 1. Attempt atomic increment on existing counter row
        update_stmt = text("""
            UPDATE incident_counters
            SET last_number = last_number + 1, updated_at = NOW()
            WHERE msp_id = :msp_id AND ticket_type = :ticket_type
            RETURNING last_number
        """)
        next_val = db.execute(update_stmt, {"msp_id": msp_id_str, "ticket_type": ticket_type}).scalar()

        if next_val is not None:
            return f"{prefix}{str(next_val).zfill(6)}"

        # 2. Counter row does not exist yet; initialize from current max existing ticket in DB
        max_existing = db.execute(text(f"""
            SELECT MAX(
                NULLIF(
                    regexp_replace(ticket_number, '^{prefix}0*', ''),
                    ''
                )::integer
            )
            FROM ticket
            WHERE msp_id = :msp_id AND ticket_number ~ '^{prefix}[0-9]+$' AND is_deleted = false
        """), {"msp_id": msp_id_str}).scalar() or 0

        # Atomic upsert
        upsert_stmt = text("""
            INSERT INTO incident_counters (id, msp_id, ticket_type, last_number, created_at, updated_at)
            VALUES (gen_random_uuid(), :msp_id, :ticket_type, :next_num, NOW(), NOW())
            ON CONFLICT (msp_id, ticket_type)
            DO UPDATE SET last_number = incident_counters.last_number + 1, updated_at = NOW()
            RETURNING last_number
        """)
        next_val = db.execute(upsert_stmt, {
            "msp_id": msp_id_str,
            "ticket_type": ticket_type,
            "next_num": max_existing + 1
        }).scalar()

        return f"{prefix}{str(next_val).zfill(6)}"

    def _notify_user(
        self,
        db: Session,
        user_id: Optional[UUID],
        title: str,
        message: str,
        ticket_id: Optional[UUID] = None,
        ticket_number: Optional[str] = None,
        notification_type: Optional[str] = None,
        actor_id: Optional[UUID] = None,
        allow_actor: bool = False
    ):
        """Dispatches an in-app notification ONLY to the targeted user."""
        if not user_id:
            return
        if not allow_actor and actor_id and str(user_id) == str(actor_id):
            return
        incident_repo.create_in_app_notification(
            db,
            user_id=user_id,
            title=title,
            message=message,
            ticket_id=ticket_id,
            ticket_number=ticket_number,
            notification_type=notification_type
        )

    def _notify_group_members(
        self,
        db: Session,
        group_id: Optional[UUID],
        title: str,
        message: str,
        ticket_id: Optional[UUID] = None,
        ticket_number: Optional[str] = None,
        notification_type: Optional[str] = "GROUP_TRANSFER",
        actor_id: Optional[UUID] = None
    ):
        """Dispatches an in-app notification to members of a target assignment group queue."""
        if not group_id:
            return
        members = assignment_group_repo.get_group_members(db, group_id)
        for m in members:
            if actor_id and str(m.user_id) == str(actor_id):
                continue
            incident_repo.create_in_app_notification(
                db,
                user_id=m.user_id,
                title=title,
                message=message,
                ticket_id=ticket_id,
                ticket_number=ticket_number,
                notification_type=notification_type
            )

    def _notify_stakeholders(
        self,
        db: Session,
        ticket: Ticket,
        notification_title: str,
        notification_message: str,
        notification_type: Optional[str] = "TICKET_UPDATE",
        email_sender_func: Optional[Callable[[str, str], None]] = None,
        actor_id: Optional[UUID] = None
    ):
        """
        Dispatches Email and In-App Notifications to BOTH Requester/User and Assigned Agent
        whenever a ticket is created, updated, assigned, or resolved.
        """
        recipients: List[User] = []

        # 1. Requested For / Affected Customer
        req_id = getattr(ticket, "requested_for_user_id", None) or ticket.requester_id or ticket.created_by
        if req_id:
            req_user = db.query(User).filter(User.id == req_id).first()
            if req_user and req_user.id not in [r.id for r in recipients]:
                recipients.append(req_user)

        # 2. Assigned Agent / Engineer
        if ticket.assigned_to_id:
            agent_user = db.query(User).filter(User.id == ticket.assigned_to_id).first()
            if agent_user and agent_user.id not in [r.id for r in recipients]:
                recipients.append(agent_user)

        # Dispatch In-App Notification & Email to every stakeholder
        for u in recipients:
            try:
                self._notify_user(
                    db,
                    user_id=u.id,
                    title=notification_title,
                    message=notification_message,
                    ticket_id=ticket.id,
                    ticket_number=ticket.ticket_number,
                    notification_type=notification_type,
                    actor_id=actor_id
                )
            except Exception as e:
                logger.warning(f"In-app notification error for user {u.id}: {e}")

            if email_sender_func and u.email:
                try:
                    email_sender_func(u.email, u.full_name or u.email)
                except Exception as e:
                    logger.warning(f"Email dispatch error for user {u.email}: {e}")

    def _notify_manager_stakeholders(
        self,
        db: Session,
        ticket: Ticket,
        notification_title: str,
        notification_message: str,
        notification_type: Optional[str] = "CRITICAL_GOVERNANCE",
        email_sender_func: Optional[Callable[[str, str], None]] = None,
        actor_id: Optional[UUID] = None
    ):
        """
        Notifies Managers and Admins ONLY for critical governance events (SLA Breaches, P1 Major Incidents, Escalations).
        Routine ticket updates are excluded to prevent manager notification fatigue.
        """
        mgr_q = db.query(User).filter(User.role.in_(["manager", "admin", "customer_admin", "msp_admin"]), User.is_active == True)
        if ticket.customer_id:
            mgr_q = mgr_q.filter(User.customer_id == ticket.customer_id)
        elif ticket.msp_id:
            mgr_q = mgr_q.filter(User.customer_id.is_(None), User.msp_id == ticket.msp_id)
        managers = mgr_q.all()
        for mgr in managers:
            try:
                self._notify_user(
                    db,
                    user_id=mgr.id,
                    title=notification_title,
                    message=notification_message,
                    ticket_id=ticket.id,
                    ticket_number=ticket.ticket_number,
                    notification_type=notification_type,
                    actor_id=actor_id
                )
            except Exception as e:
                logger.warning(f"Failed manager notification for user {mgr.id}: {e}")

            if email_sender_func and mgr.email:
                try:
                    email_sender_func(mgr.email, mgr.full_name or mgr.email)
                except Exception as e:
                    logger.warning(f"Failed manager email dispatch for user {mgr.email}: {e}")
                    logger.warning(f"Failed manager email dispatch for user {mgr.email}: {e}")

    def _verify_tenant_boundary(self, ticket: Ticket, current_user: Optional[User]):
        if not current_user:
            return
        if current_user.customer_id:
            if ticket.customer_id != current_user.customer_id and not is_ticket_requester_or_creator(current_user, ticket):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
        elif current_user.msp_id:
            if ticket.msp_id != current_user.msp_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
        else:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    def get_incident(self, db: Session, incident_id: UUID, current_user: Optional[User] = None) -> Ticket:
        incident = incident_repo.get(db, incident_id)
        if not incident:
            raise HTTPException(status_code=404, detail="Ticket not found")
        if current_user:
            self._verify_tenant_boundary(incident, current_user)
        return incident

    def _verify_incident_ownership_for_edit(self, ticket: Ticket, current_user: User, is_reopen: bool = False, is_close: bool = False, is_comment_or_attachment: bool = False):
        """
        Enforce MSP escalation security, UI-aligned RBAC & tenant boundary:
        - Strict tenant isolation: customer users cannot edit another customer's ticket.
        - End users (user/employee) only have UI access to view, comment/attach, close, or reopen
          their own tickets — never staff workflow actions (assign, accept, transfer, hold,
          request-info, resolve, work-notes, delete, etc.).
        - If ticket is escalated/owned by MSP, only MSP roles can edit/take management actions.
        """
        self._verify_tenant_boundary(ticket, current_user)
        user_role_lower = (getattr(current_user, "role", "") or "").lower().strip()
        is_end_user = (
            not getattr(current_user, "is_superuser", False)
            and (
                user_role_lower in ("user", "employee", "end_user", "requester", "customer_user", "customer_employee")
                or getattr(current_user, "is_end_user", False)
            )
        )
        if is_end_user:
            if not is_ticket_requester_or_creator(current_user, ticket):
                raise HTTPException(
                    status_code=403,
                    detail="Access denied: You can only act on incidents you raised."
                )
            if not (is_reopen or is_close or is_comment_or_attachment):
                raise HTTPException(
                    status_code=403,
                    detail="Access denied: End users do not have permission to perform support staff actions on incidents."
                )

        if is_ticket_msp_escalated(ticket):
            if is_comment_or_attachment:
                return
            if (is_reopen or is_close) and is_ticket_requester_or_creator(current_user, ticket):
                return
            if not is_msp_user(current_user):
                raise HTTPException(
                    status_code=403,
                    detail="Forbidden: This incident has been escalated to MSP. Only MSP roles can perform actions on MSP-escalated incidents. Customer Administrator has view-only access."
                )

    def _is_user_member_or_manager_of_group(self, db: Session, user: User, group_id: Optional[UUID]) -> bool:
        """
        Check if user belongs to or manages the specified assignment group.
        """
        if not group_id or not user:
            return True
        if user.is_superuser or (user.role or "").lower() in ["admin", "administrator", "customer_admin", "msp_admin"]:
            return True
        # Direct group match by ID
        if user.assignment_group_id and str(user.assignment_group_id) == str(group_id):
            return True
        if getattr(user, "assignment_group", None) and getattr(user.assignment_group, "id", None):
            if str(user.assignment_group.id) == str(group_id):
                return True
        # GroupMember mapping check
        is_member = db.query(GroupMember).filter(
            GroupMember.group_id == group_id,
            GroupMember.user_id == user.id,
            GroupMember.is_deleted == False
        ).first()
        if is_member:
            return True
        # GroupManager mapping check
        is_manager = db.query(GroupManager).filter(
            GroupManager.group_id == group_id,
            GroupManager.manager_id == user.id,
            GroupManager.is_deleted == False
        ).first()
        if is_manager:
            return True
        # Managed groups from hierarchy service
        try:
            from app.modules.assignment_group.hierarchy_service import hierarchy_service
            managed_group_ids = hierarchy_service.get_managed_assignment_group_ids(db, user.id)
            if any(str(mg_id) == str(group_id) for mg_id in managed_group_ids):
                return True
        except Exception:
            pass
        return False

    def get_incidents(
        self, 
        db: Session, 
        skip: int = 0, 
        limit: int = 100, 
        status: str = None, 
        priority: str = None, 
        requester_id: UUID = None,
        ticket_type: str = None
    ):
        return incident_repo.get_multi(
            db, skip=skip, limit=limit, status=status, priority=priority, requester_id=requester_id, ticket_type=ticket_type
        )

    def create_incident(self, db: Session, incident_in: IncidentCreate, user_id: UUID = None) -> Ticket:
        if incident_in.description and len(incident_in.description) > 1000:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Description must not exceed 1000 characters."
            )
        if (not incident_in.category or not incident_in.category.strip()) and not getattr(incident_in, "category_id", None):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Category is mandatory. Please select a valid incident category."
            )

        # 1. Automatic Dynamic Assignment Routing Engine Evaluation
        from app.modules.routing_engine.service import routing_engine_service
        
        ticket_eval_data = incident_in.model_dump()
        data = incident_in.model_dump(exclude_unset=True)

        # Dynamic Source Resolution from DB and Request Context:
        # 1. Dynamic Integration Connector: if linked to an integration, fetch source_name or name from DB
        # 2. Dynamic Inbound Payload: if explicit source was passed in request, preserve it
        # 3. Dynamic Form Field / Admin Config: query DB for configured default
        # 4. Fallback platform default ("ITSM")
        canonical_src = None
        target_int_id = ticket_eval_data.get("integration_id") or data.get("integration_id")
        if target_int_id:
            try:
                from app.modules.integration.models import Integration
                integration_rec = db.query(Integration).filter(
                    Integration.id == target_int_id,
                    Integration.is_deleted == False
                ).first()
                if integration_rec:
                    canonical_src = (integration_rec.source_name or integration_rec.name or "").strip()
            except Exception:
                pass

        if not canonical_src:
            raw_src = (incident_in.source or data.get("source") or ticket_eval_data.get("source") or "").strip()
            if raw_src and raw_src.lower() != "portal":
                canonical_src = raw_src

        if not canonical_src:
            try:
                from app.models.incident_form_config import IncidentFormField
                form_field = db.query(IncidentFormField).filter(
                    IncidentFormField.field_name == "source",
                    IncidentFormField.is_deleted == False,
                    IncidentFormField.is_active == True
                ).first()
                if form_field and form_field.default_value:
                    canonical_src = form_field.default_value.strip()
            except Exception:
                pass

        if not canonical_src:
            canonical_src = "ITSM"

        ticket_eval_data["source"] = canonical_src
        data["source"] = canonical_src

        creator = db.query(User).filter(User.id == user_id).first() if user_id else None
        if creator:
            # Customer user creation: ALWAYS strictly override customer_id and msp_id from authenticated creator
            if creator.customer_id:
                ticket_eval_data["customer_id"] = creator.customer_id
                data["customer_id"] = creator.customer_id
                if creator.msp_id:
                    ticket_eval_data["msp_id"] = creator.msp_id
                    data["msp_id"] = creator.msp_id
            else:
                if not ticket_eval_data.get("customer_id") and creator.customer_id:
                    ticket_eval_data["customer_id"] = creator.customer_id
                if not ticket_eval_data.get("msp_id") and creator.msp_id:
                    ticket_eval_data["msp_id"] = creator.msp_id

            # MSP Internal users creating tickets without explicit customer defaults to MSP Internal
            if not creator.customer_id and not ticket_eval_data.get("customer_id") and not ticket_eval_data.get("customer_name"):
                msp_display = creator.msp.name if (creator and getattr(creator, "msp", None)) else "MSP"
                ticket_eval_data["customer_name"] = f"{msp_display} (Internal)"

        if ticket_eval_data.get("customer_id") and not ticket_eval_data.get("customer_name"):
            from app.models.customer import Customer
            cust = db.query(Customer).filter(Customer.id == ticket_eval_data["customer_id"]).first()
            if cust:
                ticket_eval_data["customer_name"] = cust.name
        elif not ticket_eval_data.get("customer_id") and ticket_eval_data.get("customer_name"):
            c_name_input = str(ticket_eval_data["customer_name"]).strip()
            if c_name_input.lower() not in ("msp", "msp internal", "internal") and not c_name_input.endswith("(Internal)"):
                from app.models.customer import Customer
                from sqlalchemy import or_
                c_query = db.query(Customer).filter(
                    Customer.is_deleted == False,
                    or_(Customer.name.ilike(c_name_input), Customer.code.ilike(c_name_input))
                )
                if creator and creator.msp_id:
                    c_query = c_query.filter(Customer.msp_id == creator.msp_id)
                found_cust = c_query.first()
                if found_cust:
                    ticket_eval_data["customer_id"] = found_cust.id
                    data["customer_id"] = found_cust.id
                    ticket_eval_data["customer_name"] = found_cust.name
                    data["customer_name"] = found_cust.name

        resolved_customer_id = data.get("customer_id") or ticket_eval_data.get("customer_id") or (creator.customer_id if creator else None)
        if not resolved_customer_id and creator and getattr(creator, "customer_id", None) and getattr(creator, "organization_id", None):
            from app.models.customer import Customer
            c_by_org = db.query(Customer).filter((Customer.id == creator.organization_id) | (Customer.organization_id == creator.organization_id)).first()
            if c_by_org:
                resolved_customer_id = c_by_org.id

        has_internal_customer_team = False
        cust_primary_group = None

        cust_entity = None
        if resolved_customer_id:
            from app.models.customer import Customer
            cust_entity = db.query(Customer).filter(Customer.id == resolved_customer_id).first()
            if cust_entity:
                # Ensure creator MSP matches customer MSP if creator belongs to an MSP
                if creator and creator.msp_id and cust_entity.msp_id and creator.msp_id != cust_entity.msp_id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Access Denied: Cannot create incidents for a customer outside your MSP organization."
                    )
                # First preference: assignment group explicitly owned by this customer
                cust_primary_group = db.query(AssignmentGroup).filter(
                    AssignmentGroup.customer_id == cust_entity.id,
                    AssignmentGroup.owner_type == "CUSTOMER",
                    AssignmentGroup.is_active == True,
                    AssignmentGroup.is_deleted == False
                ).first()

                # Fallback to primary_group_id ONLY if it belongs to this customer
                if not cust_primary_group and cust_entity.primary_group_id:
                    cand_grp = db.query(AssignmentGroup).filter(
                        AssignmentGroup.id == cust_entity.primary_group_id,
                        AssignmentGroup.is_active == True,
                        AssignmentGroup.is_deleted == False
                    ).first()
                    if cand_grp and (cand_grp.owner_type == "CUSTOMER" or cand_grp.customer_id == cust_entity.id):
                        cust_primary_group = cand_grp

                if cust_primary_group and cust_entity.primary_group_id != cust_primary_group.id:
                    cust_entity.primary_group_id = cust_primary_group.id

                agent_count = db.query(User).filter(
                    User.customer_id == cust_entity.id,
                    User.is_active == True,
                    User.is_deleted == False,
                    User.role.in_(["agent", "l1_agent", "l2_engineer", "customer_admin", "manager"])
                ).count()
                if agent_count > 0 or cust_primary_group:
                    has_internal_customer_team = True

        from app.modules.system_settings.api import SETTINGS_STORE
        from app.models.admin_config import AdminSystemConfig

        # Always check customer organization setting first (Support Configuration preference)
        support_team_avail = None
        if cust_entity and cust_entity.support_team_available is not None:
            support_team_avail = cust_entity.support_team_available

        if support_team_avail is None:
            db_cfg = db.query(AdminSystemConfig).first()
            if db_cfg and db_cfg.support_team_available is not None:
                support_team_avail = db_cfg.support_team_available
            else:
                support_team_avail = getattr(SETTINGS_STORE, "support_team_available", None)
                if support_team_avail is None:
                    support_team_avail = True if has_internal_customer_team else False

        resolved_msp_id = (
            (cust_entity.msp_id if cust_entity else None)
            or data.get("msp_id")
            or ticket_eval_data.get("msp_id")
            or (creator.msp_id if creator else None)
        )
        if not resolved_msp_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot create incident: Unable to resolve mandatory MSP tenant context."
            )
        data["msp_id"] = resolved_msp_id
        ticket_eval_data["msp_id"] = resolved_msp_id

        # Strictly validate and resolve mandatory Category & SubCategory IDs + canonical display names within tenant scope
        from app.modules.category.service import validate_and_resolve_incident_category_and_subcategory
        resolved_cat_obj, resolved_cat_name, resolved_sub_obj, resolved_sub_name = validate_and_resolve_incident_category_and_subcategory(
            db,
            category_id=getattr(incident_in, "category_id", None) or data.get("category_id"),
            category_name=data.get("category") or ticket_eval_data.get("category"),
            subcategory_id=getattr(incident_in, "subcategory_id", None) or data.get("subcategory_id"),
            subcategory_name=data.get("subcategory") or ticket_eval_data.get("subcategory"),
            customer_id=resolved_customer_id,
            msp_id=resolved_msp_id,
        )
        data["category_id"] = resolved_cat_obj.id
        ticket_eval_data["category_id"] = resolved_cat_obj.id
        data["category"] = resolved_cat_name
        ticket_eval_data["category"] = resolved_cat_name
        data["subcategory_id"] = resolved_sub_obj.id
        ticket_eval_data["subcategory_id"] = resolved_sub_obj.id
        data["subcategory"] = resolved_sub_name
        ticket_eval_data["subcategory"] = resolved_sub_name

        # ----------------------------------------------------------------------
        # Pre-calculate Priority from Impact & Urgency via Priority Matrix
        # before evaluating routing rules so priority-based rules match accurately
        # ----------------------------------------------------------------------
        imp = ticket_eval_data.get("impact") or data.get("impact")
        urg = ticket_eval_data.get("urgency") or data.get("urgency")
        if imp and urg:
            calculated_priority = calculate_priority_from_matrix(db, imp, urg, resolved_customer_id, resolved_msp_id)
            data["priority"] = calculated_priority
            ticket_eval_data["priority"] = calculated_priority
        else:
            prio_val = data.get("priority") or ticket_eval_data.get("priority") or "P3 - Moderate"
            data["priority"] = prio_val
            ticket_eval_data["priority"] = prio_val

        # ----------------------------------------------------------------------
        # STRICT TENANT-ISOLATED ROUTING EVALUATION SEQUENCE
        # ----------------------------------------------------------------------
        matched_rule, target_group, routing_logs = routing_engine_service.evaluate_ticket_routing(
            db,
            ticket_eval_data,
            customer_id=resolved_customer_id,
            msp_id=resolved_msp_id,
            support_team_available=bool(support_team_avail),
            is_msp_owned=not bool(resolved_customer_id and support_team_avail),
        )
        routing_rule_matched = bool(matched_rule and target_group)
        rule_name_str = matched_rule.rule_name if routing_rule_matched else None
        assigned_to_id = None  # initialize before routing branches

        t_type = getattr(incident_in, "ticket_type", None) or "incident"
        ticket_number = self._generate_ticket_number(db, msp_id=resolved_msp_id, ticket_type=t_type)

        # Propagate customer/MSP tenant fields resolved from the creator if not explicitly provided
        for field in ("customer_id", "customer_name", "msp_id"):
            if not data.get(field) and ticket_eval_data.get(field):
                data[field] = ticket_eval_data[field]

        # Step 4: Assign Ticket & Stop Evaluation
        if routing_rule_matched and target_group:
            data["assignment_group_id"] = target_group.id
            data["assigned_group"] = target_group.name
            
            assigned_to_id = incident_in.assigned_to_id
            if not assigned_to_id and matched_rule.enable_auto_assignment:
                method = _normalize_routing_method(target_group.assignment_method)
                rule_strat = _normalize_routing_method(getattr(matched_rule, "assignment_strategy", None))
                effective_method = method if method != "Manual Claim" else (rule_strat if rule_strat != "Manual Claim" else method)
                if effective_method == "Round Robin":
                    rr_user = assignment_group_repo.get_next_round_robin_user(db, target_group.id)
                    if rr_user:
                        assigned_to_id = rr_user.id
                elif effective_method == "Least Loaded":
                    ll_user = assignment_group_repo.get_least_loaded_user(db, target_group.id)
                    if ll_user:
                        assigned_to_id = ll_user.id

            data["assigned_to_id"] = assigned_to_id

            if resolved_customer_id and support_team_avail:
                data["status"] = "In Progress" if assigned_to_id else "New"
                data["waiting_for_msp"] = False
                data["support_team_available"] = True
                data["current_owner"] = f"Customer ({target_group.name})"
            elif resolved_customer_id:
                data["waiting_for_msp"] = True
                data["support_team_available"] = False
                data["current_owner"] = f"MSP ({target_group.name})"
                data["status"] = "In Progress" if assigned_to_id else "New"
                data["escalated_at"] = datetime.utcnow()
            else:
                # MSP Internal Incident
                data["waiting_for_msp"] = False
                data["support_team_available"] = False
                data["current_owner"] = f"MSP ({target_group.name})"
                data["status"] = "In Progress" if assigned_to_id else "New"

        elif resolved_customer_id and support_team_avail:
            # Customer fallback: If no routing rule matched, default strictly to General unassigned pool!
            target_group = None
            if incident_in.assignment_group_id:
                specified_grp = assignment_group_repo.get_by_id(db, incident_in.assignment_group_id)
                if specified_grp and (specified_grp.customer_id == resolved_customer_id or specified_grp.owner_type == "CUSTOMER"):
                    target_group = specified_grp
            elif incident_in.assigned_group and incident_in.assigned_group.lower() not in ("general", "available queue", "unassigned", ""):
                specified_grp = db.query(AssignmentGroup).filter(
                    AssignmentGroup.name == incident_in.assigned_group,
                    AssignmentGroup.customer_id == resolved_customer_id,
                    AssignmentGroup.is_deleted == False
                ).first()
                if specified_grp:
                    target_group = specified_grp

            if target_group:
                data["assignment_group_id"] = target_group.id
                data["assigned_group"] = target_group.name
                data["current_owner"] = f"Customer ({target_group.name})"
                assigned_to_id = incident_in.assigned_to_id
                if not assigned_to_id:
                    method = _normalize_routing_method(target_group.assignment_method)
                    if method == "Round Robin":
                        rr_user = assignment_group_repo.get_next_round_robin_user(db, target_group.id)
                        if rr_user:
                            assigned_to_id = rr_user.id
                    elif method == "Least Loaded":
                        ll_user = assignment_group_repo.get_least_loaded_user(db, target_group.id)
                        if ll_user:
                            assigned_to_id = ll_user.id
                data["assigned_to_id"] = assigned_to_id
            else:
                data["assignment_group_id"] = None
                data["assigned_group"] = "General"
                data["current_owner"] = "Customer (General Queue)"
                data["assigned_to_id"] = None

            data["status"] = "In Progress" if data.get("assigned_to_id") else "New"
            data["support_team_available"] = True
            data["waiting_for_msp"] = False

        elif resolved_customer_id:
            # Direct to MSP fallback for customer
            target_group = None
            if incident_in.assignment_group_id:
                specified_grp = assignment_group_repo.get_by_id(db, incident_in.assignment_group_id)
                if specified_grp and (not specified_grp.msp_id or specified_grp.msp_id == resolved_msp_id) and (not specified_grp.customer_id or specified_grp.customer_id == resolved_customer_id):
                    target_group = specified_grp
            elif incident_in.assigned_group and incident_in.assigned_group.lower() not in ("general", "available queue", "unassigned", ""):
                specified_grp = assignment_group_repo.get_by_name(db, incident_in.assigned_group)
                if specified_grp and (not specified_grp.msp_id or specified_grp.msp_id == resolved_msp_id) and (not specified_grp.customer_id or specified_grp.customer_id == resolved_customer_id):
                    target_group = specified_grp

            assigned_to_id = incident_in.assigned_to_id
            if target_group:
                data["assignment_group_id"] = target_group.id
                data["assigned_group"] = target_group.name
                data["current_owner"] = f"MSP ({target_group.name})"
                if not assigned_to_id:
                    method = _normalize_routing_method(target_group.assignment_method)
                    if method == "Round Robin":
                        rr_user = assignment_group_repo.get_next_round_robin_user(db, target_group.id)
                        if rr_user:
                            assigned_to_id = rr_user.id
                    elif method == "Least Loaded":
                        ll_user = assignment_group_repo.get_least_loaded_user(db, target_group.id)
                        if ll_user:
                            assigned_to_id = ll_user.id
            else:
                data["assignment_group_id"] = None
                data["assigned_group"] = "Unassigned"
                data["current_owner"] = "MSP Queue"

            data["assigned_to_id"] = assigned_to_id
            data["status"] = "In Progress" if assigned_to_id else "New"
            data["waiting_for_msp"] = True
            data["support_team_available"] = False
            data["escalated_at"] = datetime.utcnow()

        else:
            # MSP Internal fallback (no customer, no rule matched)
            if incident_in.assignment_group_id:
                target_group = assignment_group_repo.get_by_id(db, incident_in.assignment_group_id)
            elif incident_in.assigned_group:
                target_group = assignment_group_repo.get_by_name(db, incident_in.assigned_group)

            assigned_to_id = incident_in.assigned_to_id
            if target_group:
                data["assignment_group_id"] = target_group.id
                data["assigned_group"] = target_group.name
                data["current_owner"] = f"MSP ({target_group.name})"
                if not assigned_to_id:
                    method = _normalize_routing_method(target_group.assignment_method)
                    if method == "Round Robin":
                        rr_user = assignment_group_repo.get_next_round_robin_user(db, target_group.id)
                        if rr_user:
                            assigned_to_id = rr_user.id
                    elif method == "Least Loaded":
                        ll_user = assignment_group_repo.get_least_loaded_user(db, target_group.id)
                        if ll_user:
                            assigned_to_id = ll_user.id
            else:
                data["assignment_group_id"] = None
                data["assigned_group"] = "General"
                data["current_owner"] = "MSP (General Queue)"

            data["assigned_to_id"] = assigned_to_id
            data["status"] = "In Progress" if assigned_to_id else "New"
            data["waiting_for_msp"] = False
            data["support_team_available"] = False

        # Tag manual claim incidents so changing group routing method never auto-assigns existing tickets
        if target_group and not data.get("assigned_to_id") and _normalize_routing_method(target_group.assignment_method) == "Manual Claim":
            cf = dict(data.get("custom_fields") or {})
            cf["manual_claim"] = True
            cf["routing_method"] = "Manual Claim"
            data["custom_fields"] = cf

        selected_engine = "CUSTOMER" if support_team_avail else "MSP"
        logger.info(f"[ROUTING ENGINE] --------------------------------------------------")
        logger.info(f"[ROUTING ENGINE] Customer ID: {resolved_customer_id}")
        logger.info(f"[ROUTING ENGINE] support_team_available: {support_team_avail}")
        logger.info(f"[ROUTING ENGINE] Selected Routing Engine: {selected_engine}")
        logger.info(f"[ROUTING ENGINE] Matched Routing Rule: {rule_name_str or 'None (Fallback)'}")
        logger.info(f"[ROUTING ENGINE] Final Assignment Group: {data.get('assigned_group')}")
        logger.info(f"[ROUTING ENGINE] --------------------------------------------------")

        data["ticket_type"] = t_type

        # Dual Mode Requester & Creator Handling (preserve creator and explicit requester separately)
        explicit_req_for_id = data.get("requested_for_user_id")
        explicit_req_id = data.get("requester_id")
        if data.get("on_behalf_of_name") or data.get("on_behalf_of_email"):
            matched_obo_user = None
            if not explicit_req_for_id and data.get("on_behalf_of_email"):
                obo_email = str(data.get("on_behalf_of_email")).strip().lower()
                obo_q = db.query(User).filter(func.lower(User.email) == obo_email, User.is_active == True)
                if resolved_msp_id:
                    obo_q = obo_q.filter(User.msp_id == resolved_msp_id)
                if resolved_customer_id:
                    obo_q = obo_q.filter(User.customer_id == resolved_customer_id)
                matched_obo_user = obo_q.first()
            resolved_req_for_id = explicit_req_for_id or (matched_obo_user.id if matched_obo_user else None)
            data["requested_for_user_id"] = resolved_req_for_id
            req_id = explicit_req_id or resolved_req_for_id or user_id
            data["requester_id"] = req_id
        else:
            req_id = explicit_req_for_id or explicit_req_id or user_id
            data["requested_for_user_id"] = req_id
            data["requester_id"] = req_id

        data["created_by_user_id"] = user_id

        # SLA Timestamps Initialization
        now_utc = datetime.utcnow()

        target_cust_id = data.get("customer_id") or resolved_customer_id
        target_msp_id = data.get("msp_id") or resolved_msp_id

        prio = data.get("priority") or "P3 - Moderate"
        data["priority"] = prio
        c_name = data.get("customer_name") or ticket_eval_data.get("customer_name") or ""
        is_esc_msp = bool(
            data.get("waiting_for_msp", False) or 
            data.get("status") == "Pending MSP" or 
            not support_team_avail or 
            (target_group and (target_group.owner_type == "MSP" or target_group.customer_id is None))
        )
        sla_policy = _get_sla_policy(
            db, 
            prio, 
            target_cust_id, 
            data.get("msp_id") or resolved_msp_id,
            is_escalated_to_msp=is_esc_msp
        )

        # Only apply SLA timestamps when a valid SLA target exists for this incident.
        # Internal incidents (no customer, no MSP SLA configured) get None → no SLA applied.
        if sla_policy:
            from app.services.sla_calculator import calculate_sla_due_date
            resp_m = sla_policy.response_time_minutes
            res_m = sla_policy.resolution_time_minutes
            data["response_sla_start"] = now_utc
            data["resolution_sla_start"] = now_utc
            data["response_sla_due"] = calculate_sla_due_date(
                now_utc,
                resp_m,
                business_hours_mode=getattr(sla_policy, "business_hours_mode", "24x7"),
                business_hours_text=getattr(sla_policy, "business_hours_text", None),
                business_days=getattr(sla_policy, "business_days", None),
                business_hours_start=getattr(sla_policy, "business_hours_start", None),
                business_hours_end=getattr(sla_policy, "business_hours_end", None),
                timezone_str=getattr(sla_policy, "timezone", None),
            )
            data["resolution_sla_due"] = calculate_sla_due_date(
                now_utc,
                res_m,
                business_hours_mode=getattr(sla_policy, "business_hours_mode", "24x7"),
                business_hours_text=getattr(sla_policy, "business_hours_text", None),
                business_days=getattr(sla_policy, "business_days", None),
                business_hours_start=getattr(sla_policy, "business_hours_start", None),
                business_hours_end=getattr(sla_policy, "business_hours_end", None),
                timezone_str=getattr(sla_policy, "timezone", None),
            )
            data["sla_due_at"] = data.get("resolution_sla_due") or data.get("response_sla_due")
            data["sla_id"] = sla_policy.id
        else:
            data["response_sla_start"] = None
            data["resolution_sla_start"] = None
            data["response_sla_due"] = None
            data["resolution_sla_due"] = None
            data["sla_due_at"] = None
            data["sla_breached_at"] = None
            data["sla_id"] = None

        if data.get("assigned_to_id"):
            data["acknowledged_at"] = now_utc
            data["acknowledged_by_id"] = data["assigned_to_id"]
            data["status"] = "In Progress"

        from sqlalchemy.exc import IntegrityError

        # Collect dynamic/custom fields safely into custom_fields dictionary
        ticket_cols = {c.name for c in Ticket.__table__.columns}
        extracted_custom = data.get("custom_fields") or {}
        if not isinstance(extracted_custom, dict):
            extracted_custom = {}
        cleaned_data = {}
        for k, v in data.items():
            if k in ticket_cols:
                cleaned_data[k] = v
            else:
                extracted_custom[k] = v
                if k.lower() in ("phono", "phone", "phone_number", "mobile") and not cleaned_data.get("on_behalf_of_phone"):
                    cleaned_data["on_behalf_of_phone"] = str(v)
        cleaned_data["custom_fields"] = extracted_custom

        ticket = None
        for attempt in range(5):
            if attempt > 0:
                ticket_number = self._generate_ticket_number(db, msp_id=resolved_msp_id, ticket_type=t_type)
            ticket = Ticket(
                ticket_number=ticket_number,
                created_by=user_id,
                **cleaned_data
            )
            db.add(ticket)
            try:
                db.flush()
                # Audit & Timeline Entry in same atomic transaction
                requester_user = db.query(User).filter(User.id == req_id).first() if (req_id and req_id != user_id) else creator
                creator_name = creator.full_name if creator else "System"
                requester_name = requester_user.full_name if requester_user else (creator_name if creator else "Employee")

                if user_id and req_id and user_id != req_id:
                    timeline_desc = f"Created By {creator_name}, Raised For {requester_name}."
                else:
                    timeline_desc = f"Ticket created by {creator_name}."

                if routing_rule_matched and rule_name_str and target_group:
                    timeline_desc += f" Auto-routed to '{target_group.name}' via Rule '{rule_name_str}'."
                    if not data.get("assigned_to_id"):
                        timeline_desc += " All engineers at capacity. Incident routed to Available Queue unassigned."
                elif target_group:
                    timeline_desc += f" Assigned to '{target_group.name}'."
                    if not data.get("assigned_to_id"):
                        timeline_desc += " All engineers at capacity. Incident routed to Available Queue unassigned."
                elif not support_team_avail:
                    timeline_desc += " Routed directly to MSP Queue (Pending MSP)."
                else:
                    timeline_desc += " No matching routing rule found. Routed to Available Queue (New)."

                # Log timeline & audit entries without intermediate commits
                incident_repo.log_timeline(db, ticket.id, "Ticket Created", timeline_desc, actor_id=user_id, commit=False)
                if routing_rule_matched and rule_name_str and target_group:
                    incident_repo.log_timeline(db, ticket.id, "Auto-Routed", f"Assignment Engine matched rule '{rule_name_str}' and assigned ticket to group '{target_group.name}'.", actor_id=user_id, commit=False)
                incident_repo.log_audit(db, "TICKET_CREATED", "Ticket", ticket.id, actor=creator, details=f"Ticket {ticket.ticket_number} created with title '{ticket.title}'. {timeline_desc}", commit=False)

                # Single atomic commit for entire ticket creation unit
                db.commit()
                db.refresh(ticket)
                break
            except IntegrityError as ie:
                db.rollback()
                if "ticket_number" in str(ie) and attempt < 4:
                    logger.warning(f"[CONCURRENCY] Ticket number collision on {ticket_number}. Retrying with next sequence...")
                    continue
                raise

        # Check if an initial attachment was provided with incident creation (e.g. PDF or document)
        initial_attachment = None
        att_data_b64 = getattr(incident_in, "attachment_data", None) or data.get("attachment_data")
        att_name = getattr(incident_in, "attachment_name", None) or data.get("attachment_name") or "document.pdf"
        att_type = getattr(incident_in, "attachment_type", None) or data.get("attachment_type") or "application/octet-stream"

        if att_data_b64:
            try:
                import base64
                import math
                if "," in str(att_data_b64):
                    att_data_b64 = str(att_data_b64).split(",", 1)[1]
                file_bytes = base64.b64decode(att_data_b64)
                file_ext = os.path.splitext(att_name)[1] or ".bin"
                unique_name = f"{uuid.uuid4().hex}{file_ext}"
                saved_path = os.path.join(UPLOAD_DIR, unique_name)
                with open(saved_path, "wb") as f:
                    f.write(file_bytes)

                initial_attachment = incident_repo.add_attachment(
                    db,
                    ticket_id=ticket.id,
                    filename=att_name,
                    file_path=saved_path,
                    file_size=len(file_bytes),
                    content_type=att_type,
                    uploaded_by_id=user_id,
                    comment_id=None,
                    work_note_id=None
                )
                incident_repo.log_timeline(db, ticket.id, "Attachment Uploaded", f"Uploaded attachment '{att_name}'.", actor_id=user_id)
                incident_repo.log_audit(db, "ATTACHMENT_UPLOADED", "Ticket", ticket.id, actor=creator, details=f"File: {att_name}")
                db.commit()
            except Exception as e:
                logger.warning(f"Failed to process initial attachment for ticket {ticket.ticket_number}: {e}")

        # Post-Commit: Dispatch ServiceNow Role-Based Event Notifications (safely outside write transaction)
        # Only send incident information (no attachment file payload or download links)
        extra_ctx: Dict[str, Any] = {}
        try:
            notification_engine.dispatch_event(
                db,
                NotificationEvent.INCIDENT_CREATED,
                ticket,
                actor_id=user_id,
                extra_context=extra_ctx
            )
            if ticket.priority in ["P1 - Critical", "P2 - High"]:
                notification_engine.dispatch_event(
                    db,
                    NotificationEvent.MAJOR_INCIDENT,
                    ticket,
                    actor_id=user_id,
                    extra_context=extra_ctx
                )
        except Exception as ne:
            logger.error(f"[NOTIFICATION] Post-commit notification error for ticket {ticket.ticket_number}: {ne}")

        return ticket

    def accept_ticket(self, db: Session, ticket_id: UUID, current_user: User) -> Ticket:
        ticket = self.get_incident(db, ticket_id)
        self._verify_incident_ownership_for_edit(ticket, current_user)
        now_utc = datetime.utcnow()
        ticket.assigned_to_id = current_user.id
        ticket.accepted_at = now_utc
        if not ticket.acknowledged_at:
            ticket.acknowledged_at = now_utc
            ticket.acknowledged_by_id = current_user.id
        if ticket.response_sla_due and not ticket.response_breached:
            eff_resp_due = ticket.response_sla_due + timedelta(seconds=(ticket.total_paused_seconds or 0))
            if now_utc > eff_resp_due:
                ticket.response_breached = True
        ticket.status = "In Progress"
        
        is_msp = is_ticket_msp_escalated(ticket) or (not current_user.customer_id)
        if is_msp:
            ticket.waiting_for_msp = True
            ticket.current_owner = f"MSP ({ticket.assigned_group or 'Service Desk'})"
        else:
            ticket.waiting_for_msp = False
            ticket.current_owner = f"Customer ({ticket.assigned_group or 'Service Desk'})"
        db.add(ticket)

        work_note = WorkNoteCreate(
            content=f"Ticket accepted by {current_user.full_name} ({current_user.email}). Status set to In Progress.",
            is_public=False
        )
        incident_repo.add_work_note(db, ticket_id=ticket.id, obj_in=work_note, created_by=current_user.id)
        incident_repo.log_timeline(db, ticket.id, "Accepted by " + current_user.full_name, f"Ticket accepted by {current_user.full_name}.", actor_id=current_user.id)
        incident_repo.log_audit(db, "TICKET_ACCEPTED", "Ticket", ticket.id, actor=current_user, details=f"Accepted by {current_user.full_name}.")

        db.commit()
        db.refresh(ticket)
        notification_engine.dispatch_outbound_webhook(db, "incident.updated", ticket)

        # Matrix Row 4: Agent Accepts Incident (accept_ticket) ->
        # End User / Requester / Creator / Affected User: Mail + In-App (excl. accepting actor)
        # Accepting Agent (actor), Pool Agents, Group Manager, Admins: No notification
        from app.services.url_service import UrlService
        candidate_uids = []
        for uid_cand in (
            getattr(ticket, "requester_id", None),
            getattr(ticket, "created_by_user_id", None) or getattr(ticket, "created_by", None),
            getattr(ticket, "requested_for_user_id", None),
        ):
            if uid_cand and uid_cand != current_user.id and uid_cand not in candidate_uids:
                candidate_uids.append(uid_cand)

        portal_base = UrlService.get_msp_base_url(
            msp_slug=getattr(getattr(ticket, "msp", None), "slug", None)
        )
        for eu_id in candidate_uids:
            eu = db.query(User).filter(User.id == eu_id, User.is_active == True).first()
            if not eu or getattr(eu, "notifications_enabled", True) is False:
                continue
            mode = getattr(eu, "notification_mode", "all") or "all"
            if mode == "none":
                continue
            allow_in_app = (getattr(eu, "in_app_notifications_enabled", True) is not False) and mode in ("all", "in_app_only", None)
            allow_email = (getattr(eu, "email_notifications_enabled", True) is not False) and mode in ("all", "email_only", None)
            if allow_email and eu.email:
                target_url = UrlService.get_incident_url(
                    ticket, portal_base_url=portal_base, recipient_user=eu, db=db
                )
                email_service.send_ticket_in_progress_email(
                    to_email=eu.email,
                    requester_name=eu.full_name or eu.email,
                    ticket_number=ticket.ticket_number,
                    title=ticket.title,
                    category=ticket.category or "General IT",
                    priority=ticket.priority or "P3 - Moderate",
                    assigned_engineer=current_user.full_name or current_user.email,
                    ticket_id=str(ticket.id),
                    created_at=ticket.created_at,
                    incident_url=target_url,
                    portal_base_url=portal_base,
                )
            if allow_in_app:
                self._notify_user(
                    db, user_id=eu.id,
                    title=f"Work Started: [{ticket.ticket_number}]",
                    message=f"Support engineer {current_user.full_name} accepted your incident and started work.",
                    ticket_id=ticket.id, actor_id=current_user.id
                )

        return ticket

    def assign_ticket(self, db: Session, ticket_id: UUID, assign_in: TicketAssignRequest, current_user: User) -> Ticket:
        ticket = self.get_incident(db, ticket_id)
        self._verify_incident_ownership_for_edit(ticket, current_user)
        prev_assigned_to_id = ticket.assigned_to_id
        prev_group_id = ticket.assignment_group_id

        # Agent restriction: Support agents can only assign incidents to themselves (Assign to Me), cannot assign to other engineers
        is_manager_or_admin = (
            current_user.is_superuser or
            (current_user.role or "").lower() in ["admin", "administrator", "customer_admin", "msp_admin", "manager", "msp_manager"] or
            "manager" in (getattr(current_user, "support_level", "") or "").lower() or
            "manager" in (current_user.role or "").lower()
        )
        is_global_admin = (
            current_user.is_superuser or
            (current_user.role or "").lower() in ["admin", "administrator", "customer_admin", "msp_admin"]
        )
        if not is_manager_or_admin:
            if assign_in.assigned_to_id and str(assign_in.assigned_to_id) != str(current_user.id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Forbidden: Support agents can only assign incidents to themselves (Assign to Me). Only Managers and Administrators can assign incidents to other engineers."
                )

        # Option 1 Group Ownership Check:
        # Non-admin / non-manager agents can only take ownership or assign incidents belonging to their own assignment group,
        # UNLESS the incident is unassigned in the available queue and being claimed by the agent.
        is_claiming_unassigned = (
            ticket.assigned_to_id is None and
            assign_in.assigned_to_id and
            str(assign_in.assigned_to_id) == str(current_user.id)
        )
        if not is_manager_or_admin and not is_claiming_unassigned and ticket.assignment_group_id:
            if not self._is_user_member_or_manager_of_group(db, current_user, ticket.assignment_group_id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Forbidden: You can only take ownership of incidents belonging to your assignment group."
                )

        # If an agent is claiming an unassigned ticket without specifying an assignment group,
        # associate ticket to the claiming agent's group if they belong to one
        if is_claiming_unassigned and not assign_in.assignment_group_id and current_user.assignment_group_id:
            agent_group = db.query(AssignmentGroup).filter(AssignmentGroup.id == current_user.assignment_group_id, AssignmentGroup.is_deleted == False).first()
            if agent_group:
                if str(ticket.assignment_group_id or "") != str(agent_group.id):
                    ticket.group_assigned_at = datetime.utcnow()
                ticket.assignment_group_id = agent_group.id
                ticket.assigned_group = agent_group.name

        group = None
        if assign_in.assignment_group_id:
            group = db.query(AssignmentGroup).filter(AssignmentGroup.id == assign_in.assignment_group_id, AssignmentGroup.is_deleted == False).first()
            if not group:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment Group not found")
            
            # Tenant Security Validation
            if current_user.customer_id:
                if group.owner_type != "CUSTOMER" or group.customer_id != current_user.customer_id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Customer users can only assign tickets to their own customer assignment groups."
                    )
            elif not current_user.is_superuser:
                if group.owner_type == "CUSTOMER" and ticket.customer_id and group.customer_id and str(group.customer_id) != str(ticket.customer_id):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Cannot assign to an assignment group belonging to a different customer organization."
                    )

            group_changed = str(ticket.assignment_group_id or "") != str(group.id)
            if group_changed:
                ticket.group_assigned_at = datetime.utcnow()
            ticket.assignment_group_id = group.id
            ticket.assigned_group = group.name

            # If no specific engineer requested, auto-route based on group assignment method
            # only when moving into a new group or when the ticket is currently unassigned.
            # Switching an existing group to Manual Claim must not unassign or reset
            # already-assigned incidents in that group.
            if not assign_in.assigned_to_id and (group_changed or not ticket.assigned_to_id):
                method = _normalize_routing_method(group.assignment_method)
                auto_user = None
                if method == "Round Robin":
                    auto_user = assignment_group_repo.get_next_round_robin_user(db, group.id)
                elif method == "Least Loaded":
                    auto_user = assignment_group_repo.get_least_loaded_user(db, group.id)
                if auto_user:
                    now_utc_assign = datetime.utcnow()
                    ticket.assigned_to_id = auto_user.id
                    if not ticket.acknowledged_at:
                        ticket.acknowledged_at = now_utc_assign
                        ticket.accepted_at = now_utc_assign
                        ticket.acknowledged_by_id = auto_user.id
                        if ticket.response_sla_due and not ticket.response_breached:
                            eff_resp_due = ticket.response_sla_due + timedelta(seconds=(ticket.total_paused_seconds or 0))
                            if now_utc_assign > eff_resp_due:
                                ticket.response_breached = True
                    if ticket.status not in ["Closed", "Cancelled", "Resolved"]:
                        ticket.status = "In Progress"
                else:
                    ticket.assigned_to_id = None
                    ticket.assigned_to = None
                    if ticket.status not in ["Closed", "Cancelled", "Resolved"]:
                        ticket.status = "New"

        if assign_in.assigned_to_id is not None:
            ticket.assigned_to_id = assign_in.assigned_to_id
            if assign_in.assigned_to_id:
                # Rule 1: Automatically transition status to 'In Progress' when assigned
                if ticket.status not in ["Closed", "Cancelled", "Resolved"]:
                    ticket.status = "In Progress"

                # Rule 2: Auto-acknowledge upon assignment if not already acknowledged
                if not ticket.acknowledged_at:
                    now_utc_manual = datetime.utcnow()
                    ticket.acknowledged_at = now_utc_manual
                    ticket.accepted_at = now_utc_manual
                    ticket.acknowledged_by_id = assign_in.assigned_to_id
                    if ticket.response_sla_due and not ticket.response_breached:
                        eff_resp_due = ticket.response_sla_due + timedelta(seconds=(ticket.total_paused_seconds or 0))
                        if now_utc_manual > eff_resp_due:
                            ticket.response_breached = True

                # If assigned_group is missing or Pending MSP/General, auto-resolve from engineer's group/GroupMember/role
                assigned_user = db.query(User).filter(User.id == assign_in.assigned_to_id).first()
                if assigned_user:
                    generic_groups = {"pending msp", "unassigned", "general", "general queue", ""}
                    cur_grp_clean = (ticket.assigned_group or "").strip().lower()
                    if not ticket.assignment_group_id or not ticket.assigned_group or cur_grp_clean in generic_groups:
                        resolved_usr_grp = None
                        if assigned_user.assignment_group and not getattr(assigned_user.assignment_group, "is_deleted", False):
                            resolved_usr_grp = assigned_user.assignment_group
                        elif assigned_user.assignment_group_id:
                            resolved_usr_grp = db.query(AssignmentGroup).filter(
                                AssignmentGroup.id == assigned_user.assignment_group_id,
                                AssignmentGroup.is_deleted == False,
                            ).first()

                        if not resolved_usr_grp:
                            member_groups = (
                                db.query(AssignmentGroup)
                                .join(GroupMember, GroupMember.group_id == AssignmentGroup.id)
                                .filter(
                                    GroupMember.user_id == assigned_user.id,
                                    GroupMember.is_deleted == False,
                                    AssignmentGroup.is_deleted == False,
                                    AssignmentGroup.is_active == True,
                                )
                                .all()
                            )
                            filtered_grps = []
                            for mg in member_groups:
                                if ticket.msp_id and mg.msp_id and mg.msp_id != ticket.msp_id:
                                    continue
                                g_type = str(getattr(mg, "group_type", "") or "").lower()
                                if "problem" in g_type:
                                    continue
                                filtered_grps.append(mg)
                            if filtered_grps:
                                # Prefer matching customer internal vs MSP ownership scope
                                want_customer_grp = bool(
                                    ticket.customer_id
                                    and ticket.support_team_available
                                    and not is_ticket_msp_escalated(ticket)
                                )
                                for mg in filtered_grps:
                                    is_cust_grp = bool(mg.owner_type == "CUSTOMER" or mg.customer_id == ticket.customer_id)
                                    if want_customer_grp == is_cust_grp:
                                        resolved_usr_grp = mg
                                        break
                                if not resolved_usr_grp:
                                    resolved_usr_grp = filtered_grps[0]

                        if resolved_usr_grp:
                            if str(ticket.assignment_group_id or "") != str(resolved_usr_grp.id):
                                ticket.group_assigned_at = ticket.group_assigned_at or datetime.utcnow()
                            ticket.assigned_group = resolved_usr_grp.name
                            ticket.assignment_group_id = resolved_usr_grp.id
                            group = resolved_usr_grp
                        elif not ticket.assigned_group or cur_grp_clean in generic_groups:
                            role_lower = (assigned_user.role or "").lower()
                            name_lower = (assigned_user.full_name or "").lower()
                            if "l3" in role_lower or "l3" in name_lower:
                                ticket.assigned_group = "L3 Senior Engineering"
                            elif "l2" in role_lower or "l2" in name_lower:
                                ticket.assigned_group = "L2 Engineering"
                            else:
                                ticket.assigned_group = "L1 Service Desk"
            else:
                # Explicit unassign
                ticket.assigned_to_id = None
                ticket.assigned_to = None
                if ticket.status not in ["Closed", "Cancelled", "Resolved"]:
                    ticket.status = "New"

            is_msp = (
                is_ticket_msp_escalated(ticket) or
                (group and (group.owner_type == "MSP" or not group.customer_id)) or
                (not current_user.customer_id)
            )
            if is_msp:
                ticket.waiting_for_msp = True
                ticket.current_owner = f"MSP ({ticket.assigned_group or 'Service Desk'})"
            else:
                ticket.waiting_for_msp = False
                ticket.current_owner = f"Customer ({ticket.assigned_group or 'Service Desk'})"

        prev_priority = ticket.priority
        if assign_in.priority:
            ticket.priority = assign_in.priority

        db.add(ticket)

        if assign_in.priority and _extract_priority_code(prev_priority) != _extract_priority_code(ticket.priority):
            recalculate_ticket_sla_on_priority_change(
                db,
                ticket,
                prev_priority,
                ticket.priority,
                actor=current_user,
                now_utc=datetime.utcnow(),
                source_label="Ticket Assignment",
                commit=False,
            )

        assigned_user = db.query(User).filter(User.id == assign_in.assigned_to_id).first() if assign_in.assigned_to_id else None
        assigned_name = assigned_user.full_name if assigned_user else "Unassigned"
        
        notes_detail = f" Notes: {assign_in.notes}" if assign_in.notes else ""
        work_note_content = f"Ticket assigned to {assigned_name} in group '{ticket.assigned_group or 'Service Desk'}' by {current_user.full_name}.{notes_detail}"
        
        work_note = WorkNoteCreate(
            content=work_note_content,
            is_public=False
        )
        incident_repo.add_work_note(db, ticket_id=ticket.id, obj_in=work_note, created_by=current_user.id, commit=False)
        incident_repo.log_timeline(db, ticket.id, f"Assigned to {assigned_name}", work_note_content, actor_id=current_user.id, commit=False)
        incident_repo.log_audit(db, "TICKET_ASSIGNED", "Ticket", ticket.id, actor=current_user, details=work_note_content, commit=False)

        db.commit()
        db.refresh(ticket)

        # Dispatch ServiceNow Role-Based Event Notifications
        # Section 5: Do not send an assignment notification if the assignment did not actually change.
        assignment_changed = (ticket.assigned_to_id != prev_assigned_to_id) or (ticket.assignment_group_id != prev_group_id)
        if assignment_changed and (ticket.assigned_to_id or ticket.assignment_group_id):
            assigner_role_raw = current_user.role or "User"
            if "manager" in assigner_role_raw.lower():
                assigner_role_label = "Manager"
            elif "agent" in assigner_role_raw.lower() or "engineer" in assigner_role_raw.lower():
                assigner_role_label = "Agent"
            elif "admin" in assigner_role_raw.lower():
                assigner_role_label = "Administrator"
            else:
                assigner_role_label = assigner_role_raw.title()

            notification_engine.dispatch_event(
                db,
                NotificationEvent.INCIDENT_ASSIGNED,
                ticket,
                actor_id=current_user.id,
                extra_context={
                    "assigner_name": current_user.full_name or current_user.email,
                    "assigner_role": assigner_role_label,
                    "assigned_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
                    "assignment_group": ticket.assigned_group or "Service Desk"
                }
            )

        return ticket

    def bulk_assign_tickets(self, db: Session, bulk_in: BulkTicketAssignRequest, current_user: User) -> List[Ticket]:
        assigned_tickets = []
        for tid in bulk_in.ticket_ids:
            req = TicketAssignRequest(
                assignment_group_id=bulk_in.assignment_group_id,
                assigned_to_id=bulk_in.assigned_to_id,
                priority=bulk_in.priority,
                notes=bulk_in.notes
            )
            t = self.assign_ticket(db, tid, req, current_user)
            assigned_tickets.append(t)
        return assigned_tickets

    def transfer_ticket(self, db: Session, ticket_id: UUID, transfer_in: TicketTransferRequest, current_user: User) -> Ticket:
        ticket = self.get_incident(db, ticket_id)
        self._verify_incident_ownership_for_edit(ticket, current_user)

        # Option 1 Transfer Permission Check:
        # Agent 1 (Group A) transfers to Group B.
        # Once in Group B, only an assigned engineer (who has taken ownership), group manager, or administrator can transfer it.
        is_global_admin = (
            current_user.is_superuser or
            (current_user.role or "").lower() in ["admin", "administrator", "customer_admin", "msp_admin"]
        )
        if not is_global_admin:
            is_assignee = ticket.assigned_to_id and str(ticket.assigned_to_id) == str(current_user.id)
            is_group_manager = (
                (current_user.role or "").lower() == "manager" or
                "manager" in (getattr(current_user, "support_level", "") or "").lower()
            ) and self._is_user_member_or_manager_of_group(db, current_user, ticket.assignment_group_id)
            can_route_unassigned = not ticket.assignment_group_id

            if not is_assignee and not is_group_manager and not can_route_unassigned:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Forbidden: You do not have permission to transfer this incident. Only the assigned engineer, group manager, or administrator can transfer it."
                )

        target_group = assignment_group_repo.get_by_id(db, transfer_in.assignment_group_id)
        if not target_group:
            raise HTTPException(status_code=400, detail="Target assignment group not found")

        # Issue 6: Disallow transferring incidents to Problem Management groups
        target_mod = (getattr(target_group, "module_type", None) or "incident").lower().strip()
        target_gt = (getattr(target_group, "group_type", None) or "").lower().strip()
        if target_mod == "problem" or "problem" in target_gt:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid target group: Incidents cannot be transferred to Problem Management groups."
            )

        # Validation: Cannot transfer incident to the same assignment group
        if (ticket.assignment_group_id and str(ticket.assignment_group_id) == str(target_group.id)) or (
            ticket.assigned_group and target_group.name and ticket.assigned_group.strip().lower() == target_group.name.strip().lower()
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot transfer incident to the same assignment group ({target_group.name}). Please select a different group."
            )

        old_group_id = ticket.assignment_group_id
        old_group = ticket.assigned_group or "Unassigned"
        source_group = assignment_group_repo.get_by_id(db, ticket.assignment_group_id) if ticket.assignment_group_id else None
        source_agent_id = ticket.assigned_to_id
        source_agent = ticket.assigned_to or (db.query(User).filter(User.id == source_agent_id).first() if source_agent_id else None)
        source_agent_name = source_agent.full_name if source_agent else "Unassigned"

        # Dynamically determine initiator role from authenticated user (Section 6)
        role_raw = current_user.role or "User"
        if "manager" in role_raw.lower():
            initiator_role = "Manager"
        elif "agent" in role_raw.lower() or "engineer" in role_raw.lower() or "tech" in role_raw.lower():
            initiator_role = "Agent"
        elif "admin" in role_raw.lower():
            initiator_role = "Administrator"
        else:
            initiator_role = role_raw.title()

        # Parse Tier numbers (L1 -> 1, L2 -> 2, L3 -> 3)
        def parse_tier(level_str: Optional[str]) -> int:
            if not level_str:
                return 1
            s = str(level_str).upper()
            if "3" in s:
                return 3
            if "2" in s:
                return 2
            return 1

        source_tier = parse_tier(source_group.support_level if source_group else "L1")
        target_tier = parse_tier(target_group.support_level or "L1")

        reason_text = getattr(transfer_in, "transfer_reason", None) or getattr(transfer_in, "reason", None) or "No specific reason provided."

        now_utc = datetime.utcnow()

        # State Mutations
        ticket.assignment_group_id = target_group.id
        ticket.assigned_group = target_group.name
        ticket.group_assigned_at = now_utc

        # Check target group assignment method
        method = _normalize_routing_method(target_group.assignment_method)
        auto_engineer = None
        if method == "Round Robin":
            auto_engineer = assignment_group_repo.get_next_round_robin_user(db, target_group.id)
        elif method == "Least Loaded":
            auto_engineer = assignment_group_repo.get_least_loaded_user(db, target_group.id)

        # Issue 3: Ensure previous agent never remains assigned upon group transfer
        if auto_engineer and source_agent_id and str(auto_engineer.id) == str(source_agent_id):
            auto_engineer = None

        if auto_engineer:
            ticket.assigned_to_id = auto_engineer.id
            ticket.assigned_to = auto_engineer
            ticket.accepted_at = now_utc
            if ticket.status not in ["Closed", "Cancelled", "Resolved"]:
                ticket.status = "In Progress"
        else:
            ticket.assigned_to_id = None
            ticket.assigned_to = None
            ticket.accepted_at = None
            if ticket.status not in ["Closed", "Cancelled", "Resolved"]:
                ticket.status = "New"

        # Determine target group owner type and ticket custody
        was_with_msp = bool(
            ticket.waiting_for_msp or
            (ticket.current_owner and "MSP" in ticket.current_owner) or
            (old_group and "MSP" in old_group) or
            (source_group and getattr(source_group, "owner_type", None) == "MSP") or
            not ticket.customer_id
        )
        is_target_msp = (
            getattr(target_group, "owner_type", None) == "MSP" or
            not getattr(target_group, "customer_id", None) or
            target_group.name in ("Pending MSP", "MSP Available Queue", "MSP Queue")
        )
        is_transition_to_msp = (not was_with_msp) and is_target_msp and (ticket.customer_id is not None)

        # Same organization transfers (Customer->Customer or MSP->MSP) do NOT count as tier escalation
        # Only true cross-organization handoff from Customer to MSP counts as escalation
        is_escalation = is_transition_to_msp

        if is_target_msp or (not ticket.customer_id and not current_user.customer_id):
            ticket.waiting_for_msp = True
            if is_target_msp or is_escalation:
                ticket.is_escalated = True
            ticket.current_owner = f"MSP ({target_group.name})"
            if is_transition_to_msp or (is_target_msp and ticket.customer_id and (not ticket.response_sla_due or not ticket.resolution_sla_due)) or not ticket.customer_id:
                # Fresh mandatory SLA starts when escalated to MSP or assigned to MSP group
                sla_policy = _get_sla_policy(
                    db,
                    ticket.priority,
                    ticket.customer_id,
                    ticket.msp_id,
                    is_escalated_to_msp=bool(ticket.customer_id)
                )
                if sla_policy:
                    from app.services.sla_calculator import calculate_sla_due_date
                    resp_m = sla_policy.response_time_minutes
                    res_m = sla_policy.resolution_time_minutes
                    ticket.response_sla_start = now_utc
                    ticket.resolution_sla_start = now_utc
                    ticket.response_sla_due = calculate_sla_due_date(
                        now_utc,
                        resp_m,
                        business_hours_mode=getattr(sla_policy, "business_hours_mode", "24x7"),
                        business_hours_text=getattr(sla_policy, "business_hours_text", None),
                        business_days=getattr(sla_policy, "business_days", None),
                        business_hours_start=getattr(sla_policy, "business_hours_start", None),
                        business_hours_end=getattr(sla_policy, "business_hours_end", None),
                        timezone_str=getattr(sla_policy, "timezone", None),
                    )
                    ticket.resolution_sla_due = calculate_sla_due_date(
                        now_utc,
                        res_m,
                        business_hours_mode=getattr(sla_policy, "business_hours_mode", "24x7"),
                        business_hours_text=getattr(sla_policy, "business_hours_text", None),
                        business_days=getattr(sla_policy, "business_days", None),
                        business_hours_start=getattr(sla_policy, "business_hours_start", None),
                        business_hours_end=getattr(sla_policy, "business_hours_end", None),
                        timezone_str=getattr(sla_policy, "timezone", None),
                    )
                    ticket.sla_due_at = ticket.resolution_sla_due
                    ticket.resolution_remaining = res_m * 60
                    ticket.sla_id = sla_policy.id
                    ticket.acknowledged_at = None
                    ticket.acknowledged_by_id = None
                    ticket.accepted_at = None
                    ticket.total_paused_seconds = 0
                    ticket.response_breached = False
                    ticket.resolution_breached = False
                    ticket.escalated_at = now_utc
                else:
                    # Target has No SLA configured (e.g. MSP internal with no SLA, or customer without SLA)
                    ticket.response_sla_start = None
                    ticket.resolution_sla_start = None
                    ticket.response_sla_due = None
                    ticket.resolution_sla_due = None
                    ticket.sla_due_at = None
                    ticket.sla_id = None
                    ticket.resolution_remaining = None
                    ticket.response_breached = False
                    ticket.resolution_breached = False
                    ticket.total_paused_seconds = 0
                    ticket.sla_paused = False
                    ticket.sla_paused_at = None
                    ticket.sla_breached_at = None
        else:
            ticket.waiting_for_msp = False
            ticket.current_owner = f"Customer ({target_group.name})"

        if is_escalation:
            ticket.escalation_level = (ticket.escalation_level or 0) + 1

        db.add(ticket)

        # Work Note & Activity Logs
        action_title = "Escalated to MSP" if is_escalation else "Transferred"
        capacity_note = " (All engineers at capacity - ticket placed in Available Queue unassigned)" if not auto_engineer else ""
        if is_escalation:
            work_note_content = (
                f"[{action_title.upper()}] Ticket {action_title.lower()} from '{old_group}' (Tier {source_tier}) "
                f"to '{target_group.name}' (Tier {target_tier}) by {current_user.full_name or current_user.email}. "
                f"Reason: {reason_text}{capacity_note}"
            )
            timeline_title = f"{action_title} to {target_group.name}"
            timeline_details = (
                f"{action_title} from {old_group} (Tier {source_tier}) to {target_group.name} (Tier {target_tier}) "
                f"by {current_user.full_name or current_user.email}. Reason: {reason_text}{capacity_note}"
            )
        else:
            work_note_content = (
                f"[TRANSFERRED] Ticket transferred from '{old_group}' "
                f"to '{target_group.name}' by {current_user.full_name or current_user.email}. "
                f"Reason: {reason_text}{capacity_note}"
            )
            timeline_title = f"Transferred to {target_group.name}"
            timeline_details = (
                f"Transferred from {old_group} to {target_group.name} "
                f"by {current_user.full_name or current_user.email}. Reason: {reason_text}{capacity_note}"
            )

        work_note = WorkNoteCreate(content=work_note_content, is_public=False)
        incident_repo.add_work_note(db, ticket_id=ticket.id, obj_in=work_note, created_by=current_user.id, commit=False)

        # Timeline Event
        incident_repo.log_timeline(db, ticket.id, timeline_title, timeline_details, actor_id=current_user.id, commit=False)

        # Audit Log
        audit_action = "TICKET_ESCALATED" if is_escalation else "TICKET_TRANSFERRED"
        incident_repo.log_audit(
            db, audit_action, "Ticket", ticket.id, actor=current_user,
            details=f"{action_title} from {old_group} to {target_group.name}. Reason: {reason_text}",
            commit=False
        )

        db.commit()
        db.refresh(ticket)

        # Dispatch ServiceNow Role-Based Event Notifications
        event_name = NotificationEvent.INCIDENT_ESCALATED if is_escalation else NotificationEvent.INCIDENT_GROUP_TRANSFERRED
        notification_engine.dispatch_event(
            db,
            event_name,
            ticket,
            actor_id=current_user.id,
            extra_context={
                "source_group_id": str(old_group_id) if old_group_id else None,
                "source_group_name": old_group,
                "target_group_id": str(target_group.id),
                "target_group_name": target_group.name,
                "source_agent_id": str(source_agent_id) if source_agent_id else None,
                "previous_assigned_to_id": str(source_agent_id) if source_agent_id else None,
                "previous_agent_name": source_agent_name,
                "target_agent_id": str(ticket.assigned_to_id) if ticket.assigned_to_id else None,
                "new_agent_name": ticket.assigned_to.full_name if ticket.assigned_to else "Unassigned",
                "transfer_reason": reason_text,
                "initiator_name": current_user.full_name or current_user.email,
                "initiator_role": initiator_role,
                "transfer_date": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
            }
        )

        return ticket

    def request_info(self, db: Session, ticket_id: UUID, req_in: TicketRequestInfoRequest, current_user: User) -> Ticket:
        ticket = self.get_incident(db, ticket_id, current_user=current_user)
        self._verify_incident_ownership_for_edit(ticket, current_user)
        now_utc = datetime.utcnow()
        if ticket.sla_paused and ticket.sla_paused_at:
            p_at = ticket.sla_paused_at.replace(tzinfo=None) if getattr(ticket.sla_paused_at, "tzinfo", None) else ticket.sla_paused_at
            ticket.total_paused_seconds = (ticket.total_paused_seconds or 0) + max(0, int((now_utc - p_at).total_seconds()))
        ticket.status = "Waiting for Customer"
        ticket.customer_waiting = True
        ticket.sla_paused = True
        ticket.sla_paused_at = now_utc
        db.add(ticket)

        # Work Note & Comment
        incident_repo.add_work_note(
            db, ticket_id=ticket.id,
            obj_in=WorkNoteCreate(content=f"Requested customer information: \"{req_in.message}\"", is_public=False),
            created_by=current_user.id
        )
        incident_repo.add_comment(
            db, ticket_id=ticket.id,
            obj_in=TicketCommentCreate(content=f"Support Request: {req_in.message}"),
            created_by=current_user.id
        )

        # Timeline & Audit Log
        incident_repo.log_timeline(db, ticket.id, "Request Customer Information", f"Engineer {current_user.full_name} requested information: {req_in.message}", actor_id=current_user.id)
        incident_repo.log_audit(db, "REQUEST_CUSTOMER_INFO", "Ticket", ticket.id, actor=current_user, details=f"Info requested: {req_in.message}")

        db.commit()
        db.refresh(ticket)
        notification_engine.dispatch_event(db, NotificationEvent.PENDING_CUSTOMER, ticket, actor_id=current_user.id)
        return ticket

    def put_on_hold(self, db: Session, ticket_id: UUID, hold_in: TicketHoldRequest, current_user: User) -> Ticket:
        ticket = self.get_incident(db, ticket_id)
        self._verify_incident_ownership_for_edit(ticket, current_user)
        now_utc = datetime.utcnow()
        if ticket.sla_paused and ticket.sla_paused_at:
            p_at = ticket.sla_paused_at.replace(tzinfo=None) if getattr(ticket.sla_paused_at, "tzinfo", None) else ticket.sla_paused_at
            ticket.total_paused_seconds = (ticket.total_paused_seconds or 0) + max(0, int((now_utc - p_at).total_seconds()))
        ticket.status = "On Hold"
        ticket.hold_reason = hold_in.hold_reason
        ticket.sla_paused = True
        ticket.sla_paused_at = now_utc
        db.add(ticket)

        incident_repo.add_work_note(
            db, ticket_id=ticket.id,
            obj_in=WorkNoteCreate(content=f"Ticket placed ON HOLD by {current_user.full_name}. Reason: {hold_in.hold_reason}.", is_public=False),
            created_by=current_user.id
        )
        incident_repo.log_timeline(db, ticket.id, "Put On Hold", f"Placed on hold ({hold_in.hold_reason}) by {current_user.full_name}.", actor_id=current_user.id)
        incident_repo.log_audit(db, "TICKET_PUT_ON_HOLD", "Ticket", ticket.id, actor=current_user, details=f"Hold reason: {hold_in.hold_reason}")

        db.commit()
        db.refresh(ticket)
        notification_engine.dispatch_event(db, NotificationEvent.ON_HOLD, ticket, actor_id=current_user.id)

        return ticket

    def resume_ticket(self, db: Session, ticket_id: UUID, current_user: User) -> Ticket:
        ticket = self.get_incident(db, ticket_id)
        self._verify_incident_ownership_for_edit(ticket, current_user)
        if ticket.sla_paused_at:
            p_at = ticket.sla_paused_at.replace(tzinfo=None) if getattr(ticket.sla_paused_at, "tzinfo", None) else ticket.sla_paused_at
            delta = (datetime.utcnow() - p_at).total_seconds()
            ticket.total_paused_seconds = (ticket.total_paused_seconds or 0) + max(0, int(delta))
        
        ticket.status = "In Progress"
        ticket.sla_paused = False
        ticket.sla_paused_at = None
        ticket.customer_waiting = False
        ticket.hold_reason = None
        db.add(ticket)

        incident_repo.add_work_note(
            db, ticket_id=ticket.id,
            obj_in=WorkNoteCreate(content=f"Ticket resumed to IN PROGRESS by {current_user.full_name}. SLA tracking active.", is_public=False),
            created_by=current_user.id
        )
        incident_repo.log_timeline(db, ticket.id, "Ticket Resumed", f"Ticket resumed to In Progress by {current_user.full_name}.", actor_id=current_user.id)
        incident_repo.log_audit(db, "TICKET_RESUMED", "Ticket", ticket.id, actor=current_user, details="Resumed ticket status to In Progress.")

        db.commit()
        db.refresh(ticket)
        notification_engine.dispatch_event(db, NotificationEvent.WORK_RESUMED, ticket, actor_id=current_user.id)
        return ticket

    def escalate_ticket(self, db: Session, ticket_id: UUID, escalate_in: TicketEscalateRequest, current_user: User, sla_behavior: str = "carry_forward") -> Ticket:
        if not escalate_in.reason or not str(escalate_in.reason).strip() or len(str(escalate_in.reason).strip()) < 5:
            raise HTTPException(
                status_code=400,
                detail="Please provide a valid reason for escalation (minimum 5 characters)."
            )
        ticket = self.get_incident(db, ticket_id)
        
        # Validation: Only customer side can escalate to MSP (Customer Admin, Manager, or assigned engineer)
        user_role_lower = (getattr(current_user, "role", "") or "").lower().strip()
        is_cust_user = bool(getattr(current_user, "customer_id", None))
        if not is_cust_user and not current_user.is_superuser:
            raise HTTPException(
                status_code=403,
                detail="Only customer-side users can escalate an incident to MSP."
            )

        if is_cust_user:
            is_cust_admin = user_role_lower in ["customer_admin", "admin", "administrator"] or (getattr(current_user, "role_type", "") == "customer" and "admin" in user_role_lower)
            is_manager = "manager" in user_role_lower
            is_assignee = bool(ticket.assigned_to_id and ticket.assigned_to_id == current_user.id)
            is_assigned = bool(ticket.assigned_to_id)

            if is_cust_admin or current_user.is_superuser:
                pass
            elif is_manager and is_assigned:
                pass
            elif is_assignee:
                pass
            elif (is_manager or "agent" in user_role_lower) and not is_assigned:
                raise HTTPException(
                    status_code=400,
                    detail="Incident must be assigned to an agent before internal support can escalate to MSP."
                )
            else:
                raise HTTPException(
                    status_code=403,
                    detail="Only Customer Admin, Manager, or the assigned engineer can escalate an incident to MSP."
                )

        if ticket.waiting_for_msp or (ticket.current_owner and ticket.current_owner.startswith("MSP")) or ticket.support_team_available is False:
            raise HTTPException(
                status_code=400,
                detail="Ticket is already owned by MSP or internal support is not enabled for this incident."
            )

        now_utc = datetime.utcnow()
        resp_m, res_m, _ = _get_sla_targets(db, ticket.priority, ticket.customer_id, ticket.msp_id)

        # ── 1. Archive & Record Customer SLA Metrics ─────────────────────────────
        cust_sla_start = ticket.response_sla_start or ticket.created_at or now_utc
        paused_sec = ticket.total_paused_seconds or 0
        ack_time = ticket.acknowledged_at or ticket.accepted_at

        if ack_time:
            resp_sec = max(0, int((ack_time - cust_sla_start).total_seconds()) - paused_sec)
            cust_resp_mins = math.ceil(resp_sec / 60.0)
            target_resp_sec = int((ticket.response_sla_due - cust_sla_start).total_seconds()) if ticket.response_sla_due else 3600
            cust_resp_status = "Met" if resp_sec <= target_resp_sec else "Breached"
        else:
            elapsed_sec = max(0, int((now_utc - cust_sla_start).total_seconds()) - paused_sec)
            cust_resp_mins = math.ceil(elapsed_sec / 60.0)
            cust_resp_status = "Breached" if (ticket.response_sla_due and now_utc > ticket.response_sla_due) else "Pending at Escalation"

        res_elapsed_sec = max(0, int((now_utc - cust_sla_start).total_seconds()) - paused_sec)
        cust_res_mins = math.ceil(res_elapsed_sec / 60.0)
        cust_res_status = "Breached" if (ticket.resolution_sla_due and now_utc > ticket.resolution_sla_due) else "Elapsed at Escalation"

        target_group = None
        # 1. Explicit target group from request (if not placeholder)
        if escalate_in.target_group_id:
            target_group = db.query(AssignmentGroup).filter(
                AssignmentGroup.id == escalate_in.target_group_id, 
                AssignmentGroup.is_deleted == False
            ).first()
        elif escalate_in.target_group_name and escalate_in.target_group_name not in ("Pending MSP", "Service Desk", "MSP Queue", "General", "Unassigned", "MSP Available Queue"):
            target_group = db.query(AssignmentGroup).filter(
                AssignmentGroup.name == escalate_in.target_group_name, 
                AssignmentGroup.is_deleted == False,
                AssignmentGroup.owner_type == "MSP"
            ).first()

        # 2. Check Customer's configured MSP Escalation Group (escalation_group_id)
        if not target_group and ticket.customer_id:
            from app.models.customer import Customer
            cust = db.query(Customer).filter(Customer.id == ticket.customer_id).first()
            if cust and cust.escalation_group_id:
                target_group = db.query(AssignmentGroup).filter(
                    AssignmentGroup.id == cust.escalation_group_id, 
                    AssignmentGroup.is_deleted == False
                ).first()

        # 3. Check Routing Rules for this customer / MSP intake
        if not target_group and ticket.customer_id:
            from app.models.routing_rule import AssignmentRoutingRule
            rule = db.query(AssignmentRoutingRule).filter(
                AssignmentRoutingRule.customer_id == ticket.customer_id,
                AssignmentRoutingRule.owner_type == "MSP",
                AssignmentRoutingRule.is_active == True,
                AssignmentRoutingRule.is_deleted == False
            ).order_by(AssignmentRoutingRule.priority_order.asc()).first()
            if rule and rule.target_assignment_group_id:
                target_group = db.query(AssignmentGroup).filter(
                    AssignmentGroup.id == rule.target_assignment_group_id,
                    AssignmentGroup.is_deleted == False
                ).first()

        # 4. Fallback: First available active MSP Assignment Group
        if not target_group:
            msp_id_to_check = ticket.msp_id
            if not msp_id_to_check and ticket.customer_id:
                from app.models.customer import Customer
                c_obj = db.query(Customer).filter(Customer.id == ticket.customer_id).first()
                if c_obj:
                    msp_id_to_check = c_obj.msp_id

            q_msp = db.query(AssignmentGroup).filter(
                AssignmentGroup.owner_type == "MSP",
                AssignmentGroup.is_deleted == False
            )
            if msp_id_to_check:
                q_msp = q_msp.filter((AssignmentGroup.msp_id == msp_id_to_check) | (AssignmentGroup.msp_id.is_(None)))
            target_group = q_msp.order_by(AssignmentGroup.created_at.asc()).first()

        target_group_name = target_group.name if target_group else "MSP Available Queue"

        source_group_id = ticket.assignment_group_id
        source_group_name = ticket.assigned_group
        source_group = assignment_group_repo.get_by_id(db, source_group_id) if source_group_id else None

        was_with_msp = bool(
            ticket.waiting_for_msp or
            (ticket.current_owner and "MSP" in ticket.current_owner) or
            (source_group_name and "MSP" in source_group_name) or
            (source_group and getattr(source_group, "owner_type", None) == "MSP") or
            not ticket.customer_id
        )

        ticket.previous_assignment_group_id = source_group_id
        ticket.previous_assigned_group_name = source_group_name
        ticket.escalated_by_id = current_user.id

        ticket.assignment_group_id = target_group.id if target_group else None
        ticket.assigned_group = target_group_name
        ticket.group_assigned_at = now_utc

        # Check target group assignment method
        auto_engineer = None
        if target_group:
            method = _normalize_routing_method(target_group.assignment_method)
            if method == "Round Robin":
                auto_engineer = assignment_group_repo.get_next_round_robin_user(db, target_group.id)
            elif method == "Least Loaded":
                auto_engineer = assignment_group_repo.get_least_loaded_user(db, target_group.id)

        if auto_engineer:
            ticket.assigned_to_id = auto_engineer.id
            ticket.assigned_to = auto_engineer
        else:
            ticket.assigned_to_id = None
            ticket.assigned_to = None

        # Always mark escalated to MSP
        ticket.is_escalated = True
        ticket.waiting_for_msp = True
        ticket.escalation_reason = escalate_in.reason or "Escalated to MSP"
        ticket.escalated_at = now_utc
        ticket.escalation_level = (ticket.escalation_level or 0) + 1
        ticket.current_owner = f"MSP ({target_group_name})" if target_group else "MSP Available Queue"
        ticket.status = "In Progress" if ticket.assigned_to_id else "New"

        # Calculate Fresh SLA targets upon Escalation to MSP
        sla_behavior_label = "🔄 Fresh SLA Started"
        sla_detail = "Fresh SLA target applied for MSP resolution."
        sla_policy = _get_sla_policy(
            db, 
            ticket.priority, 
            ticket.customer_id, 
            ticket.msp_id, 
            is_escalated_to_msp=True
        )
        if sla_policy:
            from app.services.sla_calculator import calculate_sla_due_date
            resp_m = sla_policy.response_time_minutes
            res_m = sla_policy.resolution_time_minutes
            ticket.response_sla_start = now_utc
            ticket.resolution_sla_start = now_utc
            ticket.response_sla_due = calculate_sla_due_date(
                now_utc,
                resp_m,
                business_hours_mode=getattr(sla_policy, "business_hours_mode", "24x7"),
                business_hours_text=getattr(sla_policy, "business_hours_text", None),
                business_days=getattr(sla_policy, "business_days", None),
                business_hours_start=getattr(sla_policy, "business_hours_start", None),
                business_hours_end=getattr(sla_policy, "business_hours_end", None),
                timezone_str=getattr(sla_policy, "timezone", None),
            )
            ticket.resolution_sla_due = calculate_sla_due_date(
                now_utc,
                res_m,
                business_hours_mode=getattr(sla_policy, "business_hours_mode", "24x7"),
                business_hours_text=getattr(sla_policy, "business_hours_text", None),
                business_days=getattr(sla_policy, "business_days", None),
                business_hours_start=getattr(sla_policy, "business_hours_start", None),
                business_hours_end=getattr(sla_policy, "business_hours_end", None),
                timezone_str=getattr(sla_policy, "timezone", None),
            )
            ticket.sla_id = sla_policy.id
            ticket.acknowledged_at = None
            ticket.acknowledged_by_id = None
            ticket.accepted_at = None
            ticket.total_paused_seconds = 0
            ticket.response_breached = False
            ticket.resolution_breached = False
            sla_behavior_label = "🔄 Fresh SLA Started"
            sla_detail = f"Fresh SLA started ({resp_m}m response, {res_m}m resolution) upon escalation to MSP."
        else:
            ticket.response_sla_start = None
            ticket.resolution_sla_start = None
            ticket.response_sla_due = None
            ticket.resolution_sla_due = None
            ticket.sla_id = None
            ticket.response_breached = False
            ticket.resolution_breached = False
            sla_behavior_label = "ℹ️ No SLA Configured"
            sla_detail = "Ticket escalated to MSP without active SLA policy (No SLA assigned to customer)."

        db.add(ticket)

        reason_text = f" Reason: {escalate_in.reason}" if escalate_in.reason else ""

        incident_repo.add_work_note(
            db, ticket_id=ticket.id,
            obj_in=WorkNoteCreate(
                content=(
                    f"Ticket escalated to '{target_group_name}' by {current_user.full_name or current_user.email}. "
                    f"Pre-escalation SLA: Response {cust_resp_status} ({cust_resp_mins}m), Resolution {cust_res_status} ({cust_res_mins}m). "
                    f"{sla_behavior_label}. {sla_detail}{reason_text}"
                ),
                is_public=False
            ),
            created_by=current_user.id
        )

        incident_repo.log_timeline(
            db, ticket.id, "Pre-Escalation SLA Recorded",
            f"SLA at time of escalation — Response: {cust_resp_status} ({cust_resp_mins}m), Resolution: {cust_res_status} ({cust_res_mins}m).",
            actor_id=current_user.id
        )
        incident_repo.log_timeline(
            db, ticket.id, "Escalated to MSP",
            f"Escalated to MSP ({target_group_name}) by {current_user.full_name or current_user.email}. {sla_behavior_label}. {sla_detail}{reason_text}",
            actor_id=current_user.id
        )

        audit_details = (
            f"Escalated to MSP ({target_group_name}). Pre-escalation SLA: Response {cust_resp_status} ({cust_resp_mins}m), "
            f"Resolution {cust_res_status} ({cust_res_mins}m). {sla_detail} Reason: {escalate_in.reason}"
        )
        incident_repo.log_audit(db, "TICKET_ESCALATED", "Ticket", ticket.id, actor=current_user, details=audit_details)
        event_to_dispatch = NotificationEvent.INCIDENT_ESCALATED

        db.commit()
        db.refresh(ticket)
        notification_engine.dispatch_event(
            db,
            NotificationEvent.INCIDENT_ESCALATED,
            ticket,
            actor_id=current_user.id,
            extra_context={
                "escalation_level": "MSP",
                "escalation_reason": escalate_in.reason,
                "target_group": target_group_name,
                "is_msp_escalation": True,
                "initiator_name": current_user.full_name or current_user.email,
                "initiator_role": current_user.role or "User",
                "escalation_date": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
                "next_action": f"MSP team '{target_group_name}' review and triage incident."
            }
        )

        return ticket

    def recall_from_msp(self, db: Session, ticket_id: UUID, current_user: User, reason: Optional[str] = None) -> Ticket:
        ticket = self.get_incident(db, ticket_id)
        if not ticket.waiting_for_msp and ticket.status != "Pending MSP":
            raise HTTPException(status_code=400, detail="Ticket is not currently pending MSP escalation.")

        prev_group_name = ticket.previous_assigned_group_name or "L1 Support"
        prev_group_id = ticket.previous_assignment_group_id

        if not prev_group_id and ticket.customer_id:
            from app.models.customer import Customer
            cust = db.query(Customer).filter(Customer.id == ticket.customer_id).first()
            if cust and cust.primary_group_id:
                prev_group_id = cust.primary_group_id
                grp = assignment_group_repo.get_by_id(db, prev_group_id)
                if grp:
                    prev_group_name = grp.name

        ticket.assignment_group_id = prev_group_id
        ticket.assigned_group = prev_group_name
        ticket.assigned_to_id = None
        ticket.status = "In Progress"
        ticket.waiting_for_msp = False
        ticket.is_escalated = False
        ticket.current_owner = f"Customer Support ({prev_group_name})"

        db.add(ticket)

        reason_str = f" Reason: {reason}" if reason else ""
        work_note_content = f"Escalation recalled by {current_user.full_name or current_user.email}. Ticket returned to customer team group '{prev_group_name}'.{reason_str}"

        incident_repo.add_work_note(
            db, ticket_id=ticket.id,
            obj_in=WorkNoteCreate(content=work_note_content, is_public=False),
            created_by=current_user.id
        )
        incident_repo.log_timeline(db, ticket.id, "Recall from MSP", work_note_content, actor_id=current_user.id)
        incident_repo.log_audit(
            db, "RECALL_FROM_MSP", "Ticket", ticket.id,
            actor=current_user,
            details=f"Recalled escalation from MSP to customer group '{prev_group_name}'.{reason_str}"
        )

        db.commit()
        db.refresh(ticket)
        notification_engine.dispatch_outbound_webhook(db, "incident.updated", ticket)
        return ticket

    def transfer_back_to_customer(self, db: Session, ticket_id: UUID, current_user: User, notes: Optional[str] = None) -> Ticket:
        ticket = self.get_incident(db, ticket_id)

        user_role = (current_user.role or "").lower()
        _msp_id_t = getattr(current_user, "msp_id", None)
        _cust_id_t = getattr(current_user, "customer_id", None)
        is_msp = (
            user_role in ["msp_admin"] or
            (bool(_msp_id_t) and not bool(_cust_id_t))
        )
        if not is_msp and current_user.customer_id:
            raise HTTPException(status_code=403, detail="Access Denied: Only MSP users can transfer tickets back to Customer.")

        prev_group_name = ticket.previous_assigned_group_name or "L1 Support"
        prev_group_id = ticket.previous_assignment_group_id

        if not prev_group_id and ticket.customer_id:
            from app.models.customer import Customer
            cust = db.query(Customer).filter(Customer.id == ticket.customer_id).first()
            if cust and cust.primary_group_id:
                prev_group_id = cust.primary_group_id
                grp = assignment_group_repo.get_by_id(db, prev_group_id)
                if grp:
                    prev_group_name = grp.name

        ticket.assignment_group_id = prev_group_id
        ticket.assigned_group = prev_group_name
        ticket.assigned_to_id = None
        ticket.status = "In Progress"
        ticket.waiting_for_msp = False
        ticket.is_escalated = False
        ticket.current_owner = f"Customer Support ({prev_group_name})"

        db.add(ticket)

        notes_str = f" Notes: {notes}" if notes else ""
        work_note_content = f"Ticket transferred back to Customer support group '{prev_group_name}' by MSP User {current_user.full_name}.{notes_str}"

        incident_repo.add_work_note(
            db, ticket_id=ticket.id,
            obj_in=WorkNoteCreate(content=work_note_content, is_public=False),
            created_by=current_user.id
        )
        incident_repo.log_timeline(db, ticket.id, "Transferred Back to Customer", work_note_content, actor_id=current_user.id)
        incident_repo.log_audit(
            db, "TRANSFER_BACK_TO_CUSTOMER", "Ticket", ticket.id,
            actor=current_user,
            details=f"Transferred back to customer group '{prev_group_name}'. Restored Customer Ownership.{notes_str}"
        )

        db.commit()
        db.refresh(ticket)

        notification_engine.dispatch_event(db, NotificationEvent.INCIDENT_ASSIGNED, ticket, actor_id=current_user.id)
        return ticket

    def resolve_ticket(self, db: Session, ticket_id: UUID, resolve_in: TicketResolveRequest, current_user: User) -> Ticket:
        if not resolve_in.resolution_summary or not resolve_in.resolution_summary.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Resolution Summary is required."
            )
        ticket = self.get_incident(db, ticket_id)
        self._verify_incident_ownership_for_edit(ticket, current_user)
        ticket.status = "Resolved"
        ticket.resolved_by = current_user.id
        if not ticket.assigned_to_id:
            ticket.assigned_to_id = current_user.id
        now_utc = datetime.utcnow()
        ticket.resolved_at = now_utc
        if not ticket.acknowledged_at:
            ticket.acknowledged_at = ticket.accepted_at or now_utc
            ticket.accepted_at = ticket.accepted_at or ticket.acknowledged_at
            ticket.acknowledged_by_id = ticket.acknowledged_by_id or current_user.id
            if ticket.response_sla_due and not ticket.response_breached:
                eff_resp_due = ticket.response_sla_due + timedelta(seconds=(ticket.total_paused_seconds or 0))
                if ticket.acknowledged_at > eff_resp_due:
                    ticket.response_breached = True
        ticket.resolution_summary = resolve_in.resolution_summary
        ticket.resolution_code = resolve_in.resolution_code

        # Accurately compute or record time spent in minutes
        time_spent_mins = resolve_in.time_spent
        is_msp_escalated = bool((ticket.waiting_for_msp or ticket.status == "Pending MSP") and ticket.escalated_at)
        start_time = ticket.resolution_sla_start or (ticket.escalated_at if is_msp_escalated else ticket.created_at)
        total_seconds = 0
        paused_sec = ticket.total_paused_seconds or 0
        if ticket.sla_paused and ticket.sla_paused_at:
            s_paused = ticket.sla_paused_at.astimezone(timezone.utc).replace(tzinfo=None) if getattr(ticket.sla_paused_at, "tzinfo", None) is not None else ticket.sla_paused_at
            paused_sec += max(0, int((now_utc - s_paused).total_seconds()))
        # Persist accumulated hold/waiting pause seconds before re-anchoring sla_paused_at to resolution time
        ticket.total_paused_seconds = paused_sec
        if start_time:
            s_utc = start_time.astimezone(timezone.utc).replace(tzinfo=None) if getattr(start_time, "tzinfo", None) is not None else start_time
            total_seconds = max(0, int((now_utc - s_utc).total_seconds()) - (paused_sec or 0))

        if not time_spent_mins or time_spent_mins <= 0:
            if start_time:
                from app.services.sla_calculator import calculate_business_minutes_elapsed
                from app.models.sla import SLA
                sla_policy = None
                if ticket.sla_id:
                    sla_policy = db.query(SLA).filter(SLA.id == ticket.sla_id).first()
                if not sla_policy:
                    sla_policy = _get_sla_policy(
                        db,
                        ticket.priority,
                        ticket.customer_id,
                        ticket.msp_id,
                        is_escalated_to_msp=bool(ticket.waiting_for_msp or ticket.status == "Pending MSP")
                    )

                time_spent_mins = calculate_business_minutes_elapsed(
                    start_utc=start_time,
                    end_utc=now_utc,
                    business_hours_mode=getattr(sla_policy, "business_hours_mode", "24x7") if sla_policy else "24x7",
                    business_hours_text=getattr(sla_policy, "business_hours_text", None) if sla_policy else None,
                    business_days=getattr(sla_policy, "business_days", None) if sla_policy else None,
                    business_hours_start=getattr(sla_policy, "business_hours_start", None) if sla_policy else None,
                    business_hours_end=getattr(sla_policy, "business_hours_end", None) if sla_policy else None,
                    timezone_str=getattr(sla_policy, "timezone", None) if sla_policy else None,
                    paused_seconds=paused_sec,
                )
                if not time_spent_mins or time_spent_mins <= 0:
                    time_spent_mins = max(1, total_seconds // 60) if total_seconds >= 60 else 1
            else:
                time_spent_mins = 1

        ticket.time_spent = max(1, int(time_spent_mins))
        ticket.root_cause = resolve_in.root_cause
        ticket.customer_waiting = False

        # Format time spent in hours, mins, seconds for display in resolution notes
        disp_sec = total_seconds if total_seconds > 0 else (ticket.time_spent * 60)
        h_disp = disp_sec // 3600
        m_disp = (disp_sec % 3600) // 60
        s_disp = disp_sec % 60
        time_spent_display = f"{h_disp} hours, {m_disp} mins, {s_disp} seconds"

        # Check Resolution SLA Met vs Breached and record remaining SLA time
        if ticket.resolution_sla_due:
            effective_res_due = ticket.resolution_sla_due + timedelta(seconds=(paused_sec or 0))
            ticket.sla_due_at = effective_res_due
            if now_utc <= effective_res_due:
                ticket.resolution_breached = False
                rem_seconds = round((effective_res_due - now_utc).total_seconds())
                ticket.resolution_remaining = max(0, rem_seconds)
            else:
                ticket.resolution_breached = True
                ticket.resolution_remaining = 0
                if not ticket.sla_breached_at:
                    ticket.sla_breached_at = effective_res_due
        else:
            ticket.resolution_breached = False
            ticket.resolution_remaining = None

        # Pause SLA timer upon resolution
        ticket.sla_paused = True
        ticket.sla_paused_at = now_utc
        db.add(ticket)

        resolution_text = (
            f"Ticket marked RESOLVED by {current_user.full_name}.\n"
            f"Code: {resolve_in.resolution_code}\n"
            f"Summary: {resolve_in.resolution_summary}\n"
            f"Root Cause: {resolve_in.root_cause or 'N/A'}\n"
            f"Time Spent: {time_spent_display}"
        )
        incident_repo.add_work_note(
            db, ticket_id=ticket.id,
            obj_in=WorkNoteCreate(content=resolution_text, is_public=False),
            created_by=current_user.id
        )
        incident_repo.log_timeline(db, ticket.id, "Resolved", f"Resolved by {current_user.full_name}. Summary: {resolve_in.resolution_summary}", actor_id=current_user.id)
        incident_repo.log_audit(db, "TICKET_RESOLVED", "Ticket", ticket.id, actor=current_user, details=f"Resolution code: {resolve_in.resolution_code}")

        db.commit()
        db.refresh(ticket)
        notification_engine.dispatch_event(db, NotificationEvent.INCIDENT_RESOLVED, ticket, actor_id=current_user.id)
        if ticket.assignment_group_id:
            target_grp_id = ticket.assignment_group_id
            def _async_auto_assign():
                from app.db.session import SessionLocal
                bg_db = SessionLocal()
                try:
                    self.auto_assign_available_queue_tickets(bg_db, group_id=target_grp_id)
                except Exception as e:
                    logger.error(f"Error auto-assigning from Available Queue on ticket resolution: {e}")
                finally:
                    bg_db.close()
            import threading
            threading.Thread(target=_async_auto_assign, daemon=True).start()
        return ticket

    def close_ticket(self, db: Session, ticket_id: UUID, close_in: TicketCloseRequest, current_user: User) -> Ticket:
        ticket = self.get_incident(db, ticket_id)
        self._verify_incident_ownership_for_edit(ticket, current_user, is_close=True)

        # 1. Ticket must be Resolved before it can be closed
        if ticket.status != "Resolved":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Only Resolved incidents can be closed. Current status is '{ticket.status}'."
            )

        # 2. Only the person who raised/created the incident (or platform superuser) is authorized to close it
        if not is_ticket_requester_or_creator(current_user, ticket) and not current_user.is_superuser:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Only the person who raised this incident can close it."
            )

        now_utc = datetime.utcnow()
        ticket.status = "Closed"
        ticket.closed_by = current_user.id
        ticket.closed_at = now_utc

        # Finalize paused tracking if paused
        if ticket.sla_paused and ticket.sla_paused_at:
            delta = (now_utc - ticket.sla_paused_at).total_seconds()
            ticket.total_paused_seconds = (ticket.total_paused_seconds or 0) + int(delta)
        ticket.sla_paused = False
        ticket.sla_paused_at = None
        closing_notes = (close_in.notes or "").strip() if close_in else ""
        if closing_notes:
            cf = dict(ticket.custom_fields or {})
            cf["closing_notes"] = closing_notes
            cf["closing_feedback"] = closing_notes
            ticket.custom_fields = cf

        db.add(ticket)

        notes_text = f" Notes: {close_in.notes}" if close_in and close_in.notes else ""
        incident_repo.add_work_note(
            db, ticket_id=ticket.id,
            obj_in=WorkNoteCreate(content=f"Ticket CLOSED by {current_user.full_name}.{notes_text}", is_public=False),
            created_by=current_user.id
        )
        timeline_desc = f"Ticket closed by {current_user.full_name}."
        if closing_notes:
            timeline_desc += f" Closing Feedback: {closing_notes}"
        incident_repo.log_timeline(db, ticket.id, "Closed", timeline_desc, actor_id=current_user.id)
        incident_repo.log_audit(db, "TICKET_CLOSED", "Ticket", ticket.id, actor=current_user, details=f"Ticket officially closed.{notes_text}")

        db.commit()
        db.refresh(ticket)
        notification_engine.dispatch_event(
            db,
            NotificationEvent.INCIDENT_CLOSED,
            ticket,
            actor_id=current_user.id,
            extra_context={
                "closing_feedback": closing_notes,
                "closing_notes": closing_notes,
                "feedback": closing_notes,
                "comments": closing_notes,
                "closed_by": current_user.full_name or current_user.email,
                "actor_name": current_user.full_name or current_user.email,
            }
        )
        if ticket.assignment_group_id:
            target_grp_id = ticket.assignment_group_id
            def _async_auto_assign_close():
                from app.db.session import SessionLocal
                bg_db = SessionLocal()
                try:
                    self.auto_assign_available_queue_tickets(bg_db, group_id=target_grp_id)
                except Exception as e:
                    logger.error(f"Error auto-assigning from Available Queue on ticket closure: {e}")
                finally:
                    bg_db.close()
            import threading
            threading.Thread(target=_async_auto_assign_close, daemon=True).start()
        return ticket

    def acknowledge_ticket(self, db: Session, ticket_id: UUID, current_user: User) -> Ticket:
        ticket = self.get_incident(db, ticket_id, current_user=current_user)
        self._verify_incident_ownership_for_edit(ticket, current_user)
        now_utc = datetime.utcnow()
        if not ticket.acknowledged_at:
            ticket.acknowledged_at = now_utc
            ticket.accepted_at = now_utc
            ticket.acknowledged_by_id = current_user.id
            is_resp_breached = bool(ticket.response_sla_due and now_utc > ticket.response_sla_due)
            ticket.response_breached = is_resp_breached
            
            if ticket.status in ["New", "Assigned", "In Progress"]:
                ticket.status = "Acknowledged" if not ticket.assigned_to_id else ticket.status
            elif ticket.status == "New":
                ticket.status = "Acknowledged"

            if ticket.status == "New":
                ticket.status = "Acknowledged"

            db.add(ticket)

            sla_status_note = "Response SLA Breached" if is_resp_breached else "Response SLA Met"
            incident_repo.add_work_note(
                db, ticket_id=ticket.id,
                obj_in=WorkNoteCreate(
                    content=f"Incident acknowledged by {current_user.full_name or current_user.email} on behalf of support team ({sla_status_note}).", 
                    is_public=False
                ),
                created_by=current_user.id
            )
            incident_repo.log_timeline(
                db, ticket.id, f"Acknowledged ({sla_status_note})", 
                f"Incident acknowledged by support team member {current_user.full_name or current_user.email}.", 
                actor_id=current_user.id
            )
            incident_repo.log_audit(
                db, "TICKET_ACKNOWLEDGED", "Ticket", ticket.id, 
                actor=current_user, 
                details="Response SLA acknowledged for team."
            )

            db.commit()
            db.refresh(ticket)
        return ticket

    def reopen_ticket(self, db: Session, ticket_id: UUID, reopen_in: TicketReopenRequest, current_user: User) -> Ticket:
        ticket = self.get_incident(db, ticket_id)
        self._verify_incident_ownership_for_edit(ticket, current_user, is_reopen=True)
        if ticket.status not in ["Resolved", "Closed"]:
            raise HTTPException(status_code=400, detail="Only Resolved or Closed tickets can be reopened.")
        
        from app.models.admin_config import AdminSystemConfig
        config = db.query(AdminSystemConfig).first()
        now_utc = datetime.utcnow()

        # 1. Resolve SLA Policy for this ticket to handle Reopen SLA and Business Hours
        # Preserve original ticket SLA context; never retroactively alter SLA for existing tickets.
        is_msp = is_ticket_msp_escalated(ticket)
        sla_policy = None
        if ticket.sla_id:
            candidate_sla = db.query(SLA).filter(SLA.id == ticket.sla_id).first()
            if candidate_sla:
                if not ticket.customer_id and candidate_sla.customer_id is not None:
                    candidate_sla = None
                sla_policy = candidate_sla
        elif ticket.resolution_sla_due or ticket.response_sla_due:
            # Fallback ONLY if ticket originally had an active SLA due date
            sla_policy = _get_sla_policy(db, ticket.priority or "P4 - Low", ticket.customer_id, ticket.msp_id, is_escalated_to_msp=is_msp)

        if sla_policy and getattr(sla_policy, "priority", None) != ticket.priority:
            tier_q = db.query(SLA).filter(SLA.priority == ticket.priority)
            if getattr(sla_policy, "tier_name", None):
                tier_q = tier_q.filter(SLA.tier_name == sla_policy.tier_name)
            if getattr(sla_policy, "customer_id", None) is not None:
                tier_q = tier_q.filter(SLA.customer_id == sla_policy.customer_id)
            else:
                tier_q = tier_q.filter(SLA.customer_id.is_(None))
            if getattr(sla_policy, "msp_id", None) is not None:
                tier_q = tier_q.filter(SLA.msp_id == sla_policy.msp_id)
            tier_match = tier_q.first()
            if tier_match:
                sla_policy = tier_match

        # 2. Check Max Reopen & Auto-Close Window (Hours)
        reopen_window_hours = getattr(sla_policy, "reopen_window_hours", None)
        if not reopen_window_hours and getattr(sla_policy, "auto_close_days", None):
            reopen_window_hours = sla_policy.auto_close_days * 24
        if not reopen_window_hours:
            reopen_window_hours = 48

        if ticket.resolved_at:
            resolved_at_val = ticket.resolved_at.replace(tzinfo=None) if getattr(ticket.resolved_at, "tzinfo", None) else ticket.resolved_at
            elapsed_hours = (now_utc - resolved_at_val).total_seconds() / 3600.0
            if elapsed_hours > reopen_window_hours:
                if ticket.status != "Closed":
                    ticket.status = "Closed"
                    ticket.closed_at = resolved_at_val + timedelta(hours=reopen_window_hours)
                    db.add(ticket)
                    db.commit()
                total_mins = round(reopen_window_hours * 60)
                window_str = f"{total_mins} minute{'s' if total_mins != 1 else ''}" if total_mins < 60 else (f"{total_mins // 1440} day{'s' if (total_mins // 1440) != 1 else ''}" if total_mins % 1440 == 0 else f"{round(reopen_window_hours, 1)} hours")
                raise HTTPException(
                    status_code=400,
                    detail=f"The reopen window ({window_str}) has expired. This incident has been closed and can no longer be reopened."
                )

        prev_resolved_at = ticket.resolved_at
        prev_closed_at = ticket.closed_at
        prev_sla_paused = bool(ticket.sla_paused)
        prev_sla_paused_at = ticket.sla_paused_at
        prev_total_paused_sec = int(ticket.total_paused_seconds or 0)
        prev_res_start = ticket.resolution_sla_start
        prev_res_due = ticket.resolution_sla_due
        prev_sla_due_at = ticket.sla_due_at
        prev_sla_breached_at = ticket.sla_breached_at
        prev_was_breached = bool(ticket.resolution_breached)

        ticket.status = "Reopened"
        ticket.reopen_reason = reopen_in.reopen_reason
        ticket.reopened_count = (ticket.reopened_count or 0) + 1
        ticket.reopened_at = now_utc
        ticket.resolved_at = None
        ticket.resolved_by = None
        ticket.closed_at = None
        ticket.closed_by = None

        from app.services.sla_calculator import calculate_sla_due_date, calculate_business_minutes_elapsed

        if not sla_policy:
            ticket.response_sla_start = None
            ticket.resolution_sla_start = None
            ticket.response_sla_due = None
            ticket.resolution_sla_due = None
            ticket.sla_due_at = None
            ticket.sla_id = None
            ticket.resolution_remaining = None
            ticket.response_breached = False
            ticket.resolution_breached = False
            ticket.total_paused_seconds = 0
            ticket.sla_paused = False
            ticket.sla_paused_at = None
            ticket.sla_breached_at = None
        else:
            ticket.sla_id = sla_policy.id
            total_target_mins = sla_policy.resolution_time_minutes or 60
            total_target_sec = max(60, int(total_target_mins * 60))

            explicit_mode = (getattr(reopen_in, "reopen_sla_mode", None) or "").strip().lower()
            sla_behavior = (getattr(sla_policy, "reopen_timer_behavior", None) or "").strip().lower()
            cfg_policy = (getattr(config, "reopen_sla_policy", None) or "").strip().lower()

            if explicit_mode in ("reset", "restart"):
                effective_reopen_mode = "reset"
            elif explicit_mode in ("resume", "continue"):
                effective_reopen_mode = "resume"
            elif sla_behavior in ("reset", "restart"):
                effective_reopen_mode = "reset"
            elif sla_behavior in ("resume", "continue"):
                effective_reopen_mode = "resume"
            elif cfg_policy in ("restart", "reset"):
                effective_reopen_mode = "reset"
            else:
                effective_reopen_mode = "resume"

            # Cumulative SLA Resolution-time tracking for reopened tickets:
            # Never reset accumulated resolution time. Resume from previously consumed time.
            # (Unless configured/requested to reset fresh SLA)
            if effective_reopen_mode == "reset":
                accumulated_elapsed_sec = 0
                accumulated_elapsed_mins = 0
                ticket.time_spent = 0
                rem_sec = total_target_sec
                ticket.response_sla_start = now_utc
                ticket.response_sla_due = calculate_sla_due_date(
                    now_utc,
                    sla_policy.response_time_minutes or 15,
                    business_hours_mode=getattr(sla_policy, "business_hours_mode", "24x7"),
                    business_hours_text=getattr(sla_policy, "business_hours_text", None),
                    business_days=getattr(sla_policy, "business_days", None),
                    business_hours_start=getattr(sla_policy, "business_hours_start", None),
                    business_hours_end=getattr(sla_policy, "business_hours_end", None),
                    timezone_str=getattr(sla_policy, "timezone", None),
                )
            else:
                def _naive(dt_val):
                    if not dt_val:
                        return None
                    return dt_val.astimezone(timezone.utc).replace(tzinfo=None) if getattr(dt_val, "tzinfo", None) is not None else dt_val

                spent_sec = max(0, int((ticket.time_spent or 0) * 60))
                elapsed_candidates = [spent_sec]

                # 1. Exact seconds consumed from stored resolution_remaining (when resolved prior to breach)
                if ticket.resolution_remaining is not None and ticket.resolution_remaining > 0 and not prev_was_breached:
                    rem_elapsed_sec = max(0, total_target_sec - int(ticket.resolution_remaining))
                    elapsed_candidates.append(rem_elapsed_sec)

                # 2. Exact seconds breached at resolution/closure time (preserves full prior breach duration)
                res_dt = _naive(prev_resolved_at)
                closed_dt = _naive(prev_closed_at)
                breached_dt = _naive(prev_sla_breached_at)
                start_dt = _naive(prev_res_start)
                due_dt = _naive(prev_res_due)
                sla_due_eff_dt = _naive(prev_sla_due_at)

                if prev_was_breached or (ticket.resolution_remaining is not None and ticket.resolution_remaining <= 0):
                    anchor_end = res_dt or closed_dt or now_utc
                    if breached_dt and anchor_end > breached_dt:
                        elapsed_candidates.append(total_target_sec + int((anchor_end - breached_dt).total_seconds()))
                    elif sla_due_eff_dt and anchor_end > sla_due_eff_dt:
                        elapsed_candidates.append(total_target_sec + int((anchor_end - sla_due_eff_dt).total_seconds()))
                    elif due_dt:
                        eff_prev_due = due_dt + timedelta(seconds=prev_total_paused_sec)
                        end_for_due = (closed_dt or res_dt or now_utc) if not prev_sla_paused else (res_dt or _naive(prev_sla_paused_at) or now_utc)
                        if end_for_due > eff_prev_due:
                            elapsed_candidates.append(total_target_sec + int((end_for_due - eff_prev_due).total_seconds()))

                # 3. Timestamp-based elapsed fallback (when time_spent/resolution_remaining were unavailable)
                if start_dt:
                    mode_bh = (getattr(sla_policy, "business_hours_mode", "24x7") or "24x7").strip().lower()
                    if prev_sla_paused and res_dt:
                        pause_point = res_dt
                        prior_paused = prev_total_paused_sec
                    else:
                        pause_point = closed_dt or res_dt or now_utc
                        prior_paused = prev_total_paused_sec

                    if mode_bh in ("24x7", "continuous", "none", ""):
                        ts_elapsed_sec = max(0, int((pause_point - start_dt).total_seconds()) - prior_paused)
                    else:
                        ts_elapsed_mins = calculate_business_minutes_elapsed(
                            start_utc=start_dt,
                            end_utc=pause_point,
                            business_hours_mode=getattr(sla_policy, "business_hours_mode", "24x7"),
                            business_hours_text=getattr(sla_policy, "business_hours_text", None),
                            business_days=getattr(sla_policy, "business_days", None),
                            business_hours_start=getattr(sla_policy, "business_hours_start", None),
                            business_hours_end=getattr(sla_policy, "business_hours_end", None),
                            timezone_str=getattr(sla_policy, "timezone", None),
                            paused_seconds=prior_paused,
                        )
                        ts_elapsed_sec = max(0, int(ts_elapsed_mins * 60))
                    # Only apply timestamp fallback if it does not exceed resolved timestamp vs closed timestamp when unpaused
                    if not (closed_dt and res_dt and not prev_sla_paused and prev_total_paused_sec == 0):
                        elapsed_candidates.append(ts_elapsed_sec)
                    elif res_dt:
                        ts_res_sec = max(0, int((res_dt - start_dt).total_seconds()))
                        elapsed_candidates.append(ts_res_sec)

                accumulated_elapsed_sec = max(elapsed_candidates) if elapsed_candidates else 0
                accumulated_elapsed_mins = max(0, round(accumulated_elapsed_sec / 60.0))
                rem_sec = max(0, total_target_sec - accumulated_elapsed_sec)

            if rem_sec <= 0:
                breached_by_sec = max(1, accumulated_elapsed_sec - total_target_sec) if accumulated_elapsed_sec > total_target_sec else (
                    max(1, int(((_naive(prev_resolved_at) or now_utc) - (_naive(prev_sla_breached_at) or _naive(prev_res_due) or now_utc)).total_seconds()))
                    if prev_was_breached else 0
                )
                ticket.resolution_breached = True
                ticket.resolution_remaining = 0
                ticket.resolution_sla_start = now_utc - timedelta(seconds=max(accumulated_elapsed_sec, total_target_sec + breached_by_sec))
                ticket.resolution_sla_due = ticket.resolution_sla_start + timedelta(seconds=total_target_sec)
                ticket.sla_due_at = ticket.resolution_sla_due
                if not ticket.sla_breached_at:
                    ticket.sla_breached_at = ticket.resolution_sla_due
            else:
                ticket.resolution_breached = False
                ticket.resolution_sla_start = now_utc - timedelta(seconds=accumulated_elapsed_sec)
                ticket.resolution_sla_due = calculate_sla_due_date(
                    now_utc,
                    rem_sec / 60.0,
                    business_hours_mode=getattr(sla_policy, "business_hours_mode", "24x7"),
                    business_hours_text=getattr(sla_policy, "business_hours_text", None),
                    business_days=getattr(sla_policy, "business_days", None),
                    business_hours_start=getattr(sla_policy, "business_hours_start", None),
                    business_hours_end=getattr(sla_policy, "business_hours_end", None),
                    timezone_str=getattr(sla_policy, "timezone", None),
                )
                ticket.sla_due_at = ticket.resolution_sla_due
                ticket.resolution_remaining = int(rem_sec)

            ticket.time_spent = accumulated_elapsed_mins
            ticket.total_paused_seconds = 0
            ticket.sla_paused = False
            ticket.sla_paused_at = None

            if effective_reopen_mode == "reset":
                ticket.response_breached = False
                ticket.acknowledged_at = None
                ticket.accepted_at = None
                ticket.acknowledged_by_id = None
                ticket.sla_breached_at = None
            else:
                if not ticket.acknowledged_at:
                    ticket.acknowledged_at = ticket.accepted_at or prev_resolved_at or prev_closed_at or ticket.created_at or now_utc
                if not ticket.accepted_at:
                    ticket.accepted_at = ticket.acknowledged_at
                if ticket.response_sla_due and ticket.acknowledged_at:
                    ticket.response_breached = bool(ticket.acknowledged_at > ticket.response_sla_due)
                else:
                    ticket.response_breached = False

            # Clear any stale breach warning logs for this ticket
            from app.models.notification import SLAWarningLog
            db.query(SLAWarningLog).filter(
                SLAWarningLog.ticket_id == ticket.id,
                SLAWarningLog.is_breach == True
            ).delete(synchronize_session=False)

        # Capture previous worker before any reassignment
        previous_worker_id = ticket.assigned_to_id or getattr(ticket, "resolved_by", None)

        # 2. Reopen Assignment Policy
        target_group = None
        if ticket.assignment_group_id:
            target_group = assignment_group_repo.get_by_id(db, ticket.assignment_group_id)

        reopen_assign_policy = getattr(sla_policy, "reopen_assignment_route", None) or (config.reopen_assignment_policy if config else "previous_engineer")

        if reopen_assign_policy in ["available_queue", "team_queue"]:
            ticket.assigned_to_id = None
        elif reopen_assign_policy in ["round_robin", "least_loaded"] and target_group:
            if reopen_assign_policy == "least_loaded":
                auto_eng = assignment_group_repo.get_least_loaded_user(db, target_group.id)
            else:
                auto_eng = assignment_group_repo.get_next_round_robin_user(db, target_group.id)
            ticket.assigned_to_id = auto_eng.id if auto_eng else None
        elif reopen_assign_policy == "previous_engineer":
            # Retain previous engineer if still valid member of group, else None
            pass

        # If ticket has no assigned engineer and group is Manual Claim:
        grp_method = (target_group.assignment_method or "Manual Claim") if target_group else "Manual Claim"
        if not ticket.assigned_to_id and grp_method == "Manual Claim":
            cf = dict(ticket.custom_fields or {})
            cf["manual_claim"] = True
            cf["routing_method"] = "Manual Claim"
            ticket.custom_fields = cf

        db.add(ticket)

        comment_text = f"Ticket Reopened. Reason: {reopen_in.reopen_reason}."
        if reopen_in.comment:
            comment_text += f" Comment: {reopen_in.comment}"
        
        incident_repo.add_comment(
            db, ticket_id=ticket.id,
            obj_in=TicketCommentCreate(content=comment_text),
            created_by=current_user.id
        )
        timeline_desc = f"Ticket reopened by {current_user.full_name or current_user.email}. Reason: {reopen_in.reopen_reason}"
        if reopen_in.comment:
            timeline_desc += f". Comment: {reopen_in.comment}"
        incident_repo.log_timeline(db, ticket.id, "Ticket Reopened", timeline_desc, actor_id=current_user.id)

        audit_details = f"Reopened ticket. Reason: {reopen_in.reopen_reason}"
        if reopen_in.comment:
            audit_details += f". Comment: {reopen_in.comment}"
        incident_repo.log_audit(db, "TICKET_REOPENED", "Ticket", ticket.id, actor=current_user, details=audit_details)

        db.commit()
        db.refresh(ticket)
        reopen_comment = reopen_in.comment or reopen_in.reopen_reason or "Additional work requested"
        notification_engine.dispatch_event(
            db,
            NotificationEvent.INCIDENT_REOPENED,
            ticket,
            actor_id=current_user.id,
            extra_context={
                "reopen_reason": reopen_in.reopen_reason,
                "reopen_comment": reopen_comment,
                "comment": reopen_comment,
                "reopened_by": current_user.full_name or current_user.email,
                "actor_name": current_user.full_name or current_user.email,
                "previous_worker_id": str(previous_worker_id) if previous_worker_id else None,
            }
        )

        return ticket

    def auto_assign_available_queue_tickets(self, db: Session, group_id: Optional[UUID] = None) -> List[Ticket]:
        """
        Scans the Available Queue for unassigned tickets in the specified group (or all active groups)
        and automatically assigns them to eligible engineers who have capacity under max_active_tickets limit,
        following the group's configured assignment_method (Round Robin / Least Loaded).
        Existing and reopened tickets created under Manual Claim are never retroactively assigned.
        """
        from sqlalchemy import or_, and_

        assigned_tickets = []
        
        target_groups = []
        if group_id:
            grp = assignment_group_repo.get_by_id(db, group_id)
            if grp and not grp.is_deleted:
                target_groups = [grp]
        else:
            all_groups = db.query(AssignmentGroup).filter(AssignmentGroup.is_deleted == False).all()
            target_groups = [
                g for g in all_groups
                if _normalize_routing_method(g.assignment_method) in ("Round Robin", "Least Loaded")
            ]

        for grp in target_groups:
            method = _normalize_routing_method(grp.assignment_method)
            if method == "Manual Claim":
                continue

            # Prospective Assignment Routing Guard:
            # When an assignment routing method is configured or updated, incidents created BEFORE
            # the routing method change must NOT be retroactively auto-assigned or modified.
            cutoff_time = grp.routing_method_updated_at or grp.updated_at or grp.created_at
            if cutoff_time:
                cutoff_time = cutoff_time.replace(tzinfo=None) if getattr(cutoff_time, "tzinfo", None) else cutoff_time

            query = db.query(Ticket).filter(
                or_(
                    Ticket.assignment_group_id == grp.id,
                    and_(Ticket.assignment_group_id.is_(None), Ticket.assigned_group == grp.name)
                ),
                Ticket.assigned_to_id.is_(None),
                ~Ticket.status.in_(["Resolved", "Closed", "Cancelled"]),
                Ticket.is_deleted == False
            )
            if cutoff_time:
                query = query.filter(Ticket.created_at >= cutoff_time)

            unassigned_tickets = query.order_by(Ticket.created_at.asc()).all()

            for ticket in unassigned_tickets:
                # Extra safety check against before-incidents and manual claim tagged incidents
                if cutoff_time and ticket.created_at:
                    t_created = ticket.created_at.replace(tzinfo=None) if getattr(ticket.created_at, "tzinfo", None) else ticket.created_at
                    if t_created < cutoff_time:
                        continue
                if ticket.custom_fields and (ticket.custom_fields.get("manual_claim") or ticket.custom_fields.get("routing_method") == "Manual Claim"):
                    continue

                # Find eligible engineer based on group assignment method
                auto_user = None
                if method == "Least Loaded":
                    auto_user = assignment_group_repo.get_least_loaded_user(db, grp.id)
                else:
                    auto_user = assignment_group_repo.get_next_round_robin_user(db, grp.id)

                if not auto_user:
                    # All engineers in this group have reached their max active ticket capacity limit
                    break

                # Assign ticket to the eligible engineer
                ticket.assignment_group_id = grp.id
                ticket.assigned_group = grp.name
                ticket.assigned_to_id = auto_user.id
                ticket.assigned_to = auto_user
                ticket.status = "In Progress"
                now_utc = datetime.utcnow()
                if not ticket.group_assigned_at:
                    ticket.group_assigned_at = now_utc
                if not ticket.acknowledged_at:
                    ticket.acknowledged_at = now_utc
                    ticket.accepted_at = now_utc
                    ticket.acknowledged_by_id = auto_user.id
                if ticket.custom_fields and "manual_claim" in ticket.custom_fields:
                    cf = dict(ticket.custom_fields)
                    cf.pop("manual_claim", None)
                    cf["routing_method"] = method
                    ticket.custom_fields = cf

                db.add(ticket)

                incident_repo.add_work_note(
                    db, ticket_id=ticket.id,
                    obj_in=WorkNoteCreate(
                        content=f"⚡ Auto-assigned to {auto_user.full_name or auto_user.email} from Available Queue via {method} as engineer capacity became available.",
                        is_public=False
                    ),
                    created_by=auto_user.id
                )
                incident_repo.log_timeline(
                    db, ticket.id, "Assigned",
                    f"Auto-assigned to {auto_user.full_name or auto_user.email} from Available Queue via {method}.",
                    actor_id=auto_user.id
                )
                incident_repo.log_audit(
                    db, "AUTO_ASSIGNED_FROM_QUEUE", "Ticket", ticket.id,
                    actor=auto_user,
                    details=f"Auto-assigned to {auto_user.full_name or auto_user.email} via {method} as workload limit allowed."
                )

                db.commit()
                db.refresh(ticket)

                notification_engine.dispatch_event(db, NotificationEvent.INCIDENT_ASSIGNED, ticket, actor_id=auto_user.id)
                assigned_tickets.append(ticket)
                logger.info(f"[AUTO-ASSIGN QUEUE] Ticket {ticket.ticket_number} auto-assigned to {auto_user.email} ({method}) in group '{grp.name}'")

        return assigned_tickets

    def update_incident(self, db: Session, incident_id: UUID, incident_in: IncidentUpdate, user_id: UUID = None):
        if incident_in.description and len(incident_in.description) > 1000:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Description must not exceed 1000 characters."
            )
        ticket = self.get_incident(db, incident_id)
        user = None
        if user_id:
            user = db.query(User).filter(User.id == user_id).first()
            if user:
                self._verify_incident_ownership_for_edit(ticket, user)
                is_manager_or_admin = (
                    user.is_superuser or
                    (user.role or "").lower() in ["admin", "administrator", "customer_admin", "msp_admin", "manager", "msp_manager"] or
                    "manager" in (getattr(user, "support_level", "") or "").lower() or
                    "manager" in (user.role or "").lower()
                )
                if not is_manager_or_admin and ticket.assignment_group_id:
                    is_assignee = ticket.assigned_to_id and str(ticket.assigned_to_id) == str(user.id)
                    in_group = self._is_user_member_or_manager_of_group(db, user, ticket.assignment_group_id)
                    if not is_assignee and not in_group:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Forbidden: You do not have permission to modify this incident."
                        )

        # Lock ticket row for atomic update + SLA recalculation + audit logging
        locked_ticket = (
            db.query(Ticket)
            .filter(Ticket.id == ticket.id, Ticket.is_deleted == False)
            .with_for_update()
            .first()
        )
        if locked_ticket:
            ticket = locked_ticket

        was_with_msp = bool(
            ticket.waiting_for_msp or
            ticket.is_escalated or
            (ticket.current_owner and "MSP" in ticket.current_owner)
        )
        prev_assigned_to_id = ticket.assigned_to_id
        prev_group_id = ticket.assignment_group_id
        prev_group_name = ticket.assigned_group
        prev_status = ticket.status
        prev_priority = ticket.priority
        prev_category = ticket.category
        prev_subcategory = ticket.subcategory
        now_utc = datetime.utcnow()

        if incident_in.status == "Resolved":
            res_sum = incident_in.resolution_summary or ticket.resolution_summary
            if not res_sum or not str(res_sum).strip():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Resolution Summary is required."
                )

        if incident_in.assigned_group and not incident_in.assignment_group_id:
            grp_q = db.query(AssignmentGroup).filter(
                AssignmentGroup.name == incident_in.assigned_group,
                AssignmentGroup.is_deleted == False
            )
            if ticket.customer_id:
                grp_q = grp_q.filter(AssignmentGroup.customer_id == ticket.customer_id)
            elif ticket.msp_id:
                grp_q = grp_q.filter(AssignmentGroup.msp_id == ticket.msp_id, AssignmentGroup.customer_id.is_(None))
            matching_grp = grp_q.first()
            if matching_grp:
                incident_in.assignment_group_id = matching_grp.id

        explicit_group_changed = bool(incident_in.assignment_group_id and str(incident_in.assignment_group_id) != str(prev_group_id or ""))
        category_routing_result: Dict[str, Any] = {"category_changed": False, "reassigned": False}

        from app.modules.category.service import validate_incident_category_update
        fields_set = getattr(incident_in, "model_fields_set", set())
        validated_cat_tuple = validate_incident_category_update(
            db,
            ticket,
            fields_set=fields_set,
            incoming_category_id=getattr(incident_in, "category_id", None),
            incoming_category_name=incident_in.category,
            incoming_subcategory_id=getattr(incident_in, "subcategory_id", None),
            incoming_subcategory_name=incident_in.subcategory,
        )

        try:
            updated_ticket = incident_repo.update(db, db_obj=ticket, obj_in=incident_in, updated_by=user_id, commit=False)

            if validated_cat_tuple:
                r_cat, r_cat_name, r_sub, r_sub_name = validated_cat_tuple
                updated_ticket.category_id = r_cat.id
                updated_ticket.category = r_cat_name
                updated_ticket.subcategory_id = r_sub.id
                updated_ticket.subcategory = r_sub_name

            # Keep SLA pause state synchronized when status changes directly via update_incident
            paused_statuses = {"On Hold", "Waiting for Customer", "Pending Customer", "Pending Vendor"}
            if updated_ticket.status in paused_statuses:
                if not updated_ticket.sla_paused:
                    updated_ticket.sla_paused = True
                    updated_ticket.sla_paused_at = now_utc
                updated_ticket.customer_waiting = (updated_ticket.status == "Waiting for Customer")
                db.add(updated_ticket)
            elif updated_ticket.sla_paused and updated_ticket.status not in ("Resolved", "Closed", "Cancelled"):
                if updated_ticket.sla_paused_at:
                    p_at = updated_ticket.sla_paused_at.replace(tzinfo=None) if getattr(updated_ticket.sla_paused_at, "tzinfo", None) else updated_ticket.sla_paused_at
                    updated_ticket.total_paused_seconds = (updated_ticket.total_paused_seconds or 0) + max(0, int((now_utc - p_at).total_seconds()))
                updated_ticket.sla_paused = False
                updated_ticket.sla_paused_at = None
                updated_ticket.customer_waiting = False
                updated_ticket.hold_reason = None
                db.add(updated_ticket)

            # Recalculate priority if impact or urgency changed and priority wasn't explicitly overridden
            if incident_in.impact or incident_in.urgency:
                effective_imp = incident_in.impact or updated_ticket.impact
                effective_urg = incident_in.urgency or updated_ticket.urgency
                if effective_imp and effective_urg and not incident_in.priority:
                    updated_ticket.priority = calculate_priority_from_matrix(
                        db, effective_imp, effective_urg, updated_ticket.customer_id, updated_ticket.msp_id
                    )

            # If assignment group changed and no new assigned_to_id was explicitly provided,
            # clear previous agent assignment and reset to New so it appears in target group queue
            if incident_in.assignment_group_id and incident_in.assignment_group_id != prev_group_id:
                if not incident_in.assigned_to_id:
                    updated_ticket.assigned_to_id = None
                    updated_ticket.accepted_at = None
                    if updated_ticket.status not in ["Closed", "Cancelled", "Resolved"]:
                        updated_ticket.status = "New"

            # Check if customer ticket transitioned to MSP ownership
            is_target_msp_group = False
            target_msp_grp_name = None
            if updated_ticket.customer_id is not None and updated_ticket.assignment_group_id:
                grp = db.query(AssignmentGroup).filter(AssignmentGroup.id == updated_ticket.assignment_group_id).first()
                if grp and (grp.owner_type == "MSP" or grp.customer_id is None):
                    is_target_msp_group = True
                    target_msp_grp_name = grp.name

            is_now_msp = bool(
                updated_ticket.customer_id is not None and (
                    updated_ticket.status in ["Pending MSP", "Escalated to MSP", "Escalated"] or
                    updated_ticket.waiting_for_msp or
                    updated_ticket.is_escalated or
                    is_target_msp_group or
                    (updated_ticket.assigned_group in ["Pending MSP", "MSP Queue", "MSP Available Queue"])
                )
            )
            transitioned_to_msp = bool(is_now_msp and not was_with_msp)
            if transitioned_to_msp:
                # Fresh mandatory SLA starts in MSP
                sla_policy = _get_sla_policy(
                    db,
                    updated_ticket.priority,
                    updated_ticket.customer_id,
                    updated_ticket.msp_id,
                    is_escalated_to_msp=True
                )
                if sla_policy:
                    from app.services.sla_calculator import calculate_sla_due_date
                    resp_m = sla_policy.response_time_minutes
                    res_m = sla_policy.resolution_time_minutes
                    updated_ticket.response_sla_start = now_utc
                    updated_ticket.resolution_sla_start = now_utc
                    updated_ticket.response_sla_due = calculate_sla_due_date(
                        now_utc,
                        resp_m,
                        business_hours_mode=getattr(sla_policy, "business_hours_mode", "24x7"),
                        business_hours_text=getattr(sla_policy, "business_hours_text", None),
                        business_days=getattr(sla_policy, "business_days", None),
                        business_hours_start=getattr(sla_policy, "business_hours_start", None),
                        business_hours_end=getattr(sla_policy, "business_hours_end", None),
                        timezone_str=getattr(sla_policy, "timezone", None),
                    )
                    updated_ticket.resolution_sla_due = calculate_sla_due_date(
                        now_utc,
                        res_m,
                        business_hours_mode=getattr(sla_policy, "business_hours_mode", "24x7"),
                        business_hours_text=getattr(sla_policy, "business_hours_text", None),
                        business_days=getattr(sla_policy, "business_days", None),
                        business_hours_start=getattr(sla_policy, "business_hours_start", None),
                        business_hours_end=getattr(sla_policy, "business_hours_end", None),
                        timezone_str=getattr(sla_policy, "timezone", None),
                    )
                    updated_ticket.sla_due_at = updated_ticket.resolution_sla_due or updated_ticket.response_sla_due
                    updated_ticket.sla_id = sla_policy.id
                    updated_ticket.waiting_for_msp = True
                    updated_ticket.is_escalated = True
                    updated_ticket.escalated_at = now_utc
                    if is_target_msp_group and target_msp_grp_name:
                        updated_ticket.current_owner = f"MSP ({target_msp_grp_name})"
                    updated_ticket.acknowledged_at = None
                    updated_ticket.acknowledged_by_id = None
                    updated_ticket.accepted_at = None
                    updated_ticket.total_paused_seconds = 0
                    updated_ticket.response_breached = False
                    updated_ticket.resolution_breached = False
                else:
                    updated_ticket.response_sla_start = None
                    updated_ticket.resolution_sla_start = None
                    updated_ticket.response_sla_due = None
                    updated_ticket.resolution_sla_due = None
                    updated_ticket.sla_due_at = None
                    updated_ticket.sla_id = None
                    updated_ticket.resolution_remaining = None
                    updated_ticket.waiting_for_msp = True
                    updated_ticket.is_escalated = True
                    updated_ticket.escalated_at = now_utc
                    if is_target_msp_group and target_msp_grp_name:
                        updated_ticket.current_owner = f"MSP ({target_msp_grp_name})"
                    updated_ticket.acknowledged_at = None
                    updated_ticket.acknowledged_by_id = None
                    updated_ticket.accepted_at = None
                    updated_ticket.total_paused_seconds = 0
                    updated_ticket.response_breached = False
                    updated_ticket.resolution_breached = False
                db.add(updated_ticket)

            if _extract_priority_code(prev_priority) != _extract_priority_code(updated_ticket.priority):
                recalculate_ticket_sla_on_priority_change(
                    db,
                    updated_ticket,
                    prev_priority,
                    updated_ticket.priority,
                    actor=user,
                    now_utc=now_utc,
                    source_label="Incident Update",
                    recalculate_deadlines=not transitioned_to_msp,
                    commit=False,
                )

            category_routing_result = apply_category_routing_on_update(
                db,
                updated_ticket,
                prev_category=prev_category,
                prev_subcategory=prev_subcategory,
                prev_group_id=prev_group_id,
                prev_group_name=prev_group_name,
                actor=user,
                now_utc=now_utc,
                source_label="Incident Update",
                explicit_group_changed=explicit_group_changed,
                confirm_reassignment=getattr(incident_in, "confirm_routing_reassignment", None),
            )

            db.commit()
            db.refresh(updated_ticket)
        except Exception:
            db.rollback()
            raise

        if updated_ticket and updated_ticket.status in ["Resolved", "Closed", "Cancelled"] and updated_ticket.assignment_group_id:
            try:
                self.auto_assign_available_queue_tickets(db, group_id=updated_ticket.assignment_group_id)
            except Exception as e:
                logger.error(f"Error auto-assigning from Available Queue on ticket update: {e}")

        # Dispatch appropriate notifications after actual reassignment or updates
        assignment_updated = (updated_ticket.assigned_to_id != prev_assigned_to_id) or (updated_ticket.assignment_group_id != prev_group_id)
        if category_routing_result.get("reassigned") and updated_ticket.status not in ["Resolved", "Closed", "Cancelled"]:
            notification_engine.dispatch_event(
                db,
                NotificationEvent.INCIDENT_GROUP_TRANSFERRED,
                updated_ticket,
                actor_id=user_id,
                extra_context={
                    "source_group_id": category_routing_result.get("previous_group_id"),
                    "source_group_name": category_routing_result.get("previous_group_name") or prev_group_name or "Unassigned",
                    "target_group_id": category_routing_result.get("new_group_id"),
                    "target_group_name": category_routing_result.get("new_group_name") or updated_ticket.assigned_group,
                    "assignment_group": updated_ticket.assigned_group or "Service Desk",
                    "previous_assigned_to_id": category_routing_result.get("previous_assigned_to_id"),
                    "previous_agent_name": category_routing_result.get("previous_agent_name"),
                    "transfer_reason": f"Category routing rule '{category_routing_result.get('matched_rule_name') or 'Auto-Route'}'",
                },
            )
        elif assignment_updated and (updated_ticket.assigned_to_id or updated_ticket.assignment_group_id) and updated_ticket.status not in ["Resolved", "Closed", "Cancelled"]:
            assign_event = NotificationEvent.INCIDENT_REASSIGNED if (prev_assigned_to_id and updated_ticket.assigned_to_id != prev_assigned_to_id) else NotificationEvent.INCIDENT_ASSIGNED
            notification_engine.dispatch_event(
                db,
                assign_event,
                updated_ticket,
                actor_id=user_id,
                extra_context={"assignment_group": updated_ticket.assigned_group or "Service Desk"},
            )
        elif updated_ticket.status != prev_status:
            if updated_ticket.status == "Resolved":
                notification_engine.dispatch_event(db, NotificationEvent.INCIDENT_RESOLVED, updated_ticket, actor_id=user_id)
            elif updated_ticket.status == "Closed":
                notification_engine.dispatch_event(db, NotificationEvent.INCIDENT_CLOSED, updated_ticket, actor_id=user_id)
            else:
                notification_engine.dispatch_outbound_webhook(db, "incident.updated", updated_ticket)
        else:
            notification_engine.dispatch_outbound_webhook(db, "incident.updated", updated_ticket)
        return updated_ticket

    def confirm_category_routing(
        self,
        db: Session,
        incident_id: UUID,
        confirm_in: RoutingConfirmationRequest,
        current_user: User,
    ) -> Ticket:
        """
        Confirm or reject a suggested group reassignment after category/subcategory
        change on an already-assigned or In Progress incident.
        """
        ticket = self.get_incident(db, incident_id, current_user=current_user)
        self._verify_incident_ownership_for_edit(ticket, current_user)
        is_manager_or_admin = (
            current_user.is_superuser
            or (current_user.role or "").lower() in ["admin", "administrator", "customer_admin", "msp_admin", "manager", "msp_manager"]
            or "manager" in (getattr(current_user, "support_level", "") or "").lower()
            or "manager" in (current_user.role or "").lower()
        )
        if not is_manager_or_admin and ticket.assignment_group_id:
            is_assignee = ticket.assigned_to_id and str(ticket.assigned_to_id) == str(current_user.id)
            in_group = self._is_user_member_or_manager_of_group(db, current_user, ticket.assignment_group_id)
            if not is_assignee and not in_group:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Forbidden: You do not have permission to confirm routing for this incident.",
                )

        locked_ticket = (
            db.query(Ticket)
            .filter(Ticket.id == ticket.id, Ticket.is_deleted == False)
            .with_for_update()
            .first()
        )
        if locked_ticket:
            ticket = locked_ticket

        cf = dict(ticket.custom_fields or {})
        pending = dict(cf.get("pending_routing_suggestion") or {})
        now_utc = datetime.utcnow()
        reassigned_info = None

        try:
            if confirm_in.confirm_reassignment:
                target_grp_id = confirm_in.target_assignment_group_id or pending.get("suggested_group_id")
                if not target_grp_id:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="No target assignment group available for routing confirmation.",
                    )
                target_group = _validate_target_group_for_ticket(db, ticket, UUID(str(target_grp_id)))
                reassigned_info = _execute_confirmed_group_reassignment(
                    db,
                    ticket,
                    target_group,
                    matched_rule_name=pending.get("matched_rule_name"),
                    actor=current_user,
                    now_utc=now_utc,
                    notes=confirm_in.notes,
                    source_label="Agent Routing Confirmation",
                )
            else:
                cf.pop("pending_routing_suggestion", None)
                ticket.custom_fields = cf
                db.add(ticket)
                actor_name = current_user.full_name or current_user.email
                tl_desc = (
                    f"Suggested group reassignment to '{pending.get('suggested_group_name') or 'Suggested Group'}' "
                    f"declined by {actor_name}. Retained current group '{ticket.assigned_group or 'Unassigned'}' "
                    f"and existing assignee."
                )
                incident_repo.log_timeline(
                    db,
                    ticket.id,
                    "Routing Suggestion Declined",
                    tl_desc,
                    actor_id=current_user.id,
                    commit=False,
                    msp_id=ticket.msp_id,
                    customer_id=ticket.customer_id,
                )
                incident_repo.log_audit(
                    db,
                    "INCIDENT_ROUTING_REASSIGNMENT_KEPT",
                    "Ticket",
                    ticket.id,
                    actor=current_user,
                    details=json.dumps({
                        "event": "routing_reassignment_kept",
                        "ticket_id": str(ticket.id),
                        "ticket_number": ticket.ticket_number,
                        "suggested_group_id": pending.get("suggested_group_id"),
                        "suggested_group_name": pending.get("suggested_group_name"),
                        "retained_group_id": str(ticket.assignment_group_id) if ticket.assignment_group_id else None,
                        "retained_group_name": ticket.assigned_group,
                        "retained_assigned_to_id": str(ticket.assigned_to_id) if ticket.assigned_to_id else None,
                        "actor_id": str(current_user.id),
                        "timestamp": _iso_utc(now_utc),
                        "notes": confirm_in.notes,
                    }),
                    commit=False,
                )

            db.commit()
            db.refresh(ticket)
        except Exception:
            db.rollback()
            raise

        if reassigned_info and reassigned_info.get("reassigned") and ticket.status not in ("Resolved", "Closed", "Cancelled"):
            notification_engine.dispatch_event(
                db,
                NotificationEvent.INCIDENT_GROUP_TRANSFERRED,
                ticket,
                actor_id=current_user.id,
                extra_context={
                    "source_group_id": reassigned_info.get("previous_group_id"),
                    "source_group_name": reassigned_info.get("previous_group_name") or "Unassigned",
                    "target_group_id": reassigned_info.get("new_group_id"),
                    "target_group_name": reassigned_info.get("new_group_name") or ticket.assigned_group,
                    "assignment_group": ticket.assigned_group or "Service Desk",
                    "previous_assigned_to_id": reassigned_info.get("previous_assigned_to_id"),
                    "previous_agent_name": reassigned_info.get("previous_agent_name"),
                    "transfer_reason": f"Category routing rule '{reassigned_info.get('matched_rule_name') or 'Confirmed Routing'}'",
                },
            )

        return ticket

    def delete_incident(self, db: Session, incident_id: UUID, user_id: UUID = None):
        incident = self.get_incident(db, incident_id)
        group_id = incident.assignment_group_id if incident else None
        if user_id:
            user = db.query(User).filter(User.id == user_id).first()
            if user:
                self._verify_incident_ownership_for_edit(incident, user)
        res = incident_repo.remove(db, id=incident_id, deleted_by=user_id)
        if group_id:
            try:
                self.auto_assign_available_queue_tickets(db, group_id=group_id)
            except Exception as e:
                logger.error(f"Error auto-assigning from Available Queue on ticket delete: {e}")
        return res

    # Communication: Customer Comments vs Internal Work Notes
    def add_comment(self, db: Session, ticket_id: UUID, comment_in: TicketCommentCreate, current_user: User) -> CustomerComment:
        ticket = self.get_incident(db, ticket_id)
        if ticket.status == "Closed":
            raise HTTPException(status_code=400, detail="Cannot post comments on a Closed incident.")
        self._verify_incident_ownership_for_edit(ticket, current_user, is_comment_or_attachment=True)
        comment = incident_repo.add_comment(db, ticket_id=ticket_id, obj_in=comment_in, created_by=current_user.id)

        # Associate any uploaded attachment IDs with this comment
        if comment_in.attachment_ids:
            db.query(TicketAttachment).filter(
                TicketAttachment.id.in_(comment_in.attachment_ids),
                TicketAttachment.ticket_id == ticket_id
            ).update({"comment_id": comment.id}, synchronize_session=False)
            db.commit()

        # Log timeline
        incident_repo.log_timeline(db, ticket.id, "Customer Replied" if current_user.role == "user" else "Support Comment", f"Comment posted by {current_user.full_name}.", actor_id=current_user.id)
        incident_repo.log_audit(db, "CUSTOMER_COMMENT_ADDED", "Ticket", ticket.id, actor=current_user, details=comment_in.content)

        # Determine if comment was posted by the requester / customer end user
        req_id = getattr(ticket, "requester_id", None) or getattr(ticket, "created_by_user_id", None) or getattr(ticket, "created_by", None)
        is_by_requester = (current_user.role == "user") or (req_id and str(current_user.id) == str(req_id))
        is_customer_user = bool(getattr(current_user, "customer_id", None))

        # CUSTOMER REPLY AUTOMATION: If customer/requester replies on a ticket in "Waiting for Customer" -> auto-resume!
        if ticket.status == "Waiting for Customer" and (is_by_requester or is_customer_user):
            if ticket.sla_paused_at:
                delta = (datetime.utcnow() - ticket.sla_paused_at).total_seconds()
                ticket.total_paused_seconds += int(delta)
            ticket.status = "In Progress"
            ticket.sla_paused = False
            ticket.sla_paused_at = None
            ticket.customer_waiting = False
            db.add(ticket)

            incident_repo.log_timeline(db, ticket.id, "Customer Replied", f"Customer {current_user.full_name} replied. Status set to In Progress. SLA resumed.", actor_id=current_user.id)
            incident_repo.log_audit(db, "CUSTOMER_REPLY_AUTO_RESUME", "Ticket", ticket.id, actor=current_user, details="Status automatically set to In Progress upon customer reply.")
            db.commit()
            notification_engine.dispatch_event(db, NotificationEvent.WORK_RESUMED, ticket, actor_id=current_user.id)
        comment_event = NotificationEvent.COMMENT_WITH_ATTACHMENTS if comment_in.attachment_ids else NotificationEvent.PUBLIC_COMMENT_ADDED

        # Centralized ServiceNow Notification Engine Dispatch (Section 3 Rules)
        try:
            extra_ctx = {
                "comment": comment_in.content,
                "author_name": current_user.full_name or current_user.email,
                "author_email": (current_user.email or "").strip().lower(),
                "actor_id": str(current_user.id),
                "actor_email": (current_user.email or "").strip().lower(),
                "actor_name": current_user.full_name or current_user.email,
                "is_by_requester": is_by_requester,
            }

            notification_engine.dispatch_event(
                db,
                comment_event,
                ticket,
                actor_id=current_user.id,
                extra_context=extra_ctx
            )
        except Exception as e:
            logger.warning(f"Failed to dispatch comment notification: {e}")

        return comment

    def get_comments(self, db: Session, ticket_id: UUID):
        self.get_incident(db, ticket_id)
        return incident_repo.get_comments(db, ticket_id)

    def add_work_note(self, db: Session, incident_id: UUID, work_note_in: WorkNoteCreate, user_id: UUID = None):
        ticket = self.get_incident(db, incident_id)
        if ticket.status == "Closed":
            raise HTTPException(status_code=400, detail="Cannot add work notes on a Closed incident.")
        if user_id:
            user = db.query(User).filter(User.id == user_id).first()
            if user:
                self._verify_incident_ownership_for_edit(ticket, user)
        note = incident_repo.add_work_note(db, ticket_id=incident_id, obj_in=work_note_in, created_by=user_id)

        # Log work note to incident timeline for authorized staff
        incident_repo.log_timeline(
            db,
            ticket.id,
            "Internal Work Note",
            work_note_in.content,
            actor_id=user_id
        )

        # Associate any uploaded attachment IDs with this work note
        if work_note_in.attachment_ids:
            db.query(TicketAttachment).filter(
                TicketAttachment.id.in_(work_note_in.attachment_ids),
                TicketAttachment.ticket_id == incident_id
            ).update({"work_note_id": note.id}, synchronize_session=False)
        try:
            work_note_ctx = {
                "content": work_note_in.content,
                "actor_id": str(user_id) if user_id else None,
                "author_name": user.full_name or user.email if user else "Staff",
                "author_email": (user.email or "").strip().lower() if user else "",
                "actor_email": (user.email or "").strip().lower() if user else "",
                "actor_name": user.full_name or user.email if user else "Staff"
            }
            notification_engine.dispatch_event(
                db,
                NotificationEvent.WORK_NOTE_ADDED,
                ticket,
                actor_id=user_id,
                extra_context=work_note_ctx
            )
        except Exception as e:
            logger.warning(f"Failed to dispatch WORK_NOTE_ADDED: {e}")

        return note

    def get_work_notes(self, db: Session, incident_id: UUID):
        self.get_incident(db, incident_id)
        return incident_repo.get_work_notes(db, ticket_id=incident_id)

    # Attachments
    def upload_attachment(self, db: Session, ticket_id: UUID, file: UploadFile, current_user: User, comment_id: Optional[UUID] = None, work_note_id: Optional[UUID] = None) -> TicketAttachment:
        ticket = self.get_incident(db, ticket_id)
        if ticket.status == "Closed":
            raise HTTPException(status_code=400, detail="Cannot upload attachments on a Closed incident.")
        self._verify_incident_ownership_for_edit(ticket, current_user, is_comment_or_attachment=True)
        file_ext = os.path.splitext(file.filename)[1]
        unique_name = f"{uuid.uuid4().hex}{file_ext}"
        saved_path = os.path.join(UPLOAD_DIR, unique_name)

        MAX_FILE_SIZE = 2 * 1024 * 1024  # 2 MB
        content = file.file.read()
        if len(content) > MAX_FILE_SIZE:
            raise HTTPException(
                status_code=400,
                detail=f"File '{file.filename}' exceeds the maximum allowed size of 2 MB."
            )

        with open(saved_path, "wb") as f:
            f.write(content)

        attachment = incident_repo.add_attachment(
            db, ticket_id=ticket.id,
            filename=file.filename,
            file_path=saved_path,
            file_size=len(content),
            content_type=file.content_type or "application/octet-stream",
            uploaded_by_id=current_user.id,
            comment_id=comment_id,
            work_note_id=work_note_id
        )

        incident_repo.log_timeline(db, ticket.id, "Attachment Uploaded", f"Uploaded attachment '{file.filename}'.", actor_id=current_user.id)
        incident_repo.log_audit(db, "ATTACHMENT_UPLOADED", "Ticket", ticket.id, actor=current_user, details=f"File: {file.filename}")

        return attachment

    def get_attachments(self, db: Session, ticket_id: UUID):
        self.get_incident(db, ticket_id)
        return incident_repo.get_attachments(db, ticket_id)

    def delete_attachment(self, db: Session, ticket_id: UUID, attachment_id: UUID, current_user: User):
        ticket = self.get_incident(db, ticket_id)
        if ticket.status == "Closed":
            raise HTTPException(status_code=400, detail="Cannot delete attachments on a Closed incident.")
        att = db.query(TicketAttachment).filter(
            TicketAttachment.id == attachment_id,
            TicketAttachment.ticket_id == ticket_id,
            TicketAttachment.is_deleted == False
        ).first()
        if not att:
            raise HTTPException(status_code=404, detail="Attachment not found")

        filename = att.filename
        att.is_deleted = True
        att.deleted_at = datetime.utcnow()
        db.commit()

        incident_repo.log_timeline(db, ticket_id, "Attachment Deleted", f"Deleted attachment '{filename}'.", actor_id=current_user.id)
        return {
            "success": True,
            "message": "Attachment deleted successfully",
            "data": {
                "id": str(attachment_id),
                "filename": filename,
                "deleted": True
            }
        }

    def get_timeline(self, db: Session, ticket_id: UUID):
        self.get_incident(db, ticket_id)
        return incident_repo.get_timeline(db, ticket_id)

incident_service = IncidentService()

def recalculate_customer_open_tickets_sla(db: Session, customer_id: UUID, msp_id: Optional[UUID] = None):
    """
    Per global ITIL / ITSM rule:
    SLA updates take effect ONLY for new incidents created going forward.
    Existing/old incidents permanently retain their original SLA targets.
    """
    return
