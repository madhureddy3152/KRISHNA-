import copy
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.audit_log import AuditLog
from app.models.category import Category, SubCategory
from app.models.routing_rule import AssignmentRoutingRule
from app.models.ticket import Ticket
from app.models.user import User
from app.modules.integration.models import Integration

logger = logging.getLogger(__name__)


def _apply_tenant_filter(query, model_cls, customer_id: Optional[UUID] = None, msp_id: Optional[UUID] = None):
    """Apply strict customer/MSP boundary to any tenant-scoped query."""
    if customer_id:
        query = query.filter(model_cls.customer_id == customer_id)
        if msp_id and hasattr(model_cls, "msp_id"):
            query = query.filter(or_(model_cls.msp_id == msp_id, model_cls.msp_id.is_(None)))
    else:
        query = query.filter(model_cls.customer_id.is_(None))
        if msp_id and hasattr(model_cls, "msp_id"):
            query = query.filter(or_(model_cls.msp_id == msp_id, model_cls.msp_id.is_(None)))
    return query


def _verify_category_tenant(
    obj: Any,
    customer_id: Optional[UUID] = None,
    msp_id: Optional[UUID] = None,
    label: str = "Category",
):
    obj_cust = getattr(obj, "customer_id", None)
    obj_msp = getattr(obj, "msp_id", None)
    if customer_id:
        if obj_cust and str(obj_cust) != str(customer_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Forbidden: {label} belongs to a different customer organization.",
            )
        if not obj_cust:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Forbidden: {label} does not belong to your customer organization.",
            )
    else:
        if obj_cust is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Forbidden: Customer {label.lower()} cannot be used for MSP-internal records.",
            )
    if msp_id and obj_msp and str(obj_msp) != str(msp_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Forbidden: {label} belongs to a different MSP tenant.",
        )


def resolve_category_and_subcategory(
    db: Session,
    category_id: Optional[UUID] = None,
    category_name: Optional[str] = None,
    subcategory_id: Optional[UUID] = None,
    subcategory_name: Optional[str] = None,
    customer_id: Optional[UUID] = None,
    msp_id: Optional[UUID] = None,
    strict_tenant: bool = True,
) -> Tuple[Optional[Category], Optional[str], Optional[SubCategory], Optional[str]]:
    """
    Resolve stable Category & SubCategory records from IDs or names within tenant scope.
    When an ID is provided, the authoritative display name from the DB record always wins.
    """
    cat_obj: Optional[Category] = None
    sub_obj: Optional[SubCategory] = None

    if category_id:
        cat_obj = db.query(Category).filter(Category.id == category_id).first()
        if not cat_obj:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
        if strict_tenant:
            _verify_category_tenant(cat_obj, customer_id=customer_id, msp_id=msp_id, label="Category")

    if subcategory_id:
        sub_obj = db.query(SubCategory).filter(SubCategory.id == subcategory_id).first()
        if not sub_obj:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subcategory not found")
        if strict_tenant:
            _verify_category_tenant(sub_obj, customer_id=customer_id, msp_id=msp_id, label="Subcategory")
        if cat_obj and str(sub_obj.category_id) != str(cat_obj.id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Subcategory does not belong to the selected category.",
            )
        if not cat_obj and sub_obj.category_id:
            cat_obj = db.query(Category).filter(Category.id == sub_obj.category_id).first()

    clean_cat_name = (category_name or "").strip() if category_name else None
    cat_specified = bool(category_id or (clean_cat_name and clean_cat_name != "*"))
    if not cat_obj and clean_cat_name and clean_cat_name != "*":
        cat_q = _apply_tenant_filter(
            db.query(Category).filter(func.lower(func.trim(Category.name)) == clean_cat_name.lower()),
            Category,
            customer_id=customer_id,
            msp_id=msp_id,
        )
        cat_obj = cat_q.first()

    clean_sub_name = (subcategory_name or "").strip() if subcategory_name else None
    if not sub_obj and clean_sub_name and clean_sub_name != "*":
        sub_q = db.query(SubCategory).filter(func.lower(func.trim(SubCategory.name)) == clean_sub_name.lower())
        if cat_obj:
            sub_q = sub_q.filter(SubCategory.category_id == cat_obj.id)
        elif not cat_specified:
            sub_q = _apply_tenant_filter(sub_q, SubCategory, customer_id=customer_id, msp_id=msp_id)
        else:
            sub_q = sub_q.filter(SubCategory.id.is_(None))
        sub_obj = sub_q.first()
        if sub_obj and not cat_obj and not cat_specified and sub_obj.category_id:
            cat_obj = db.query(Category).filter(Category.id == sub_obj.category_id).first()

    resolved_cat_name = cat_obj.name if cat_obj else clean_cat_name
    resolved_sub_name = sub_obj.name if sub_obj else clean_sub_name
    return cat_obj, resolved_cat_name, sub_obj, resolved_sub_name


def validate_and_resolve_incident_category_and_subcategory(
    db: Session,
    *,
    category_id: Optional[UUID] = None,
    category_name: Optional[str] = None,
    subcategory_id: Optional[UUID] = None,
    subcategory_name: Optional[str] = None,
    customer_id: Optional[UUID] = None,
    msp_id: Optional[UUID] = None,
    require_active_category: bool = True,
    require_active_subcategory: bool = True,
) -> Tuple[Category, str, SubCategory, str]:
    """
    Strictly validate and resolve mandatory Category and SubCategory for incidents.
    Ensures both exist within tenant scope, SubCategory belongs to Category,
    and active status is enforced on selection.
    """
    clean_cat = (category_name or "").strip()
    if clean_cat == "*":
        clean_cat = ""
    clean_sub = (subcategory_name or "").strip()
    if clean_sub == "*":
        clean_sub = ""

    if not category_id and not clean_cat:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Category is mandatory and cannot be empty.",
        )
    if not subcategory_id and not clean_sub:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Subcategory is mandatory and cannot be empty.",
        )

    cat_obj, _, sub_obj, _ = resolve_category_and_subcategory(
        db,
        category_id=category_id,
        category_name=clean_cat or None,
        subcategory_id=subcategory_id,
        subcategory_name=clean_sub or None,
        customer_id=customer_id,
        msp_id=msp_id,
        strict_tenant=True,
    )

    if not cat_obj:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Category '{clean_cat}' is invalid or does not exist in this organization.",
        )
    if require_active_category and cat_obj.is_active is False:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Category '{cat_obj.name}' is inactive and cannot be selected.",
        )

    if not sub_obj:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Subcategory '{clean_sub}' is invalid or does not belong to category '{cat_obj.name}'.",
        )
    if str(sub_obj.category_id) != str(cat_obj.id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Subcategory does not belong to the selected category.",
        )
    if require_active_subcategory and sub_obj.is_active is False:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Subcategory '{sub_obj.name}' is inactive and cannot be selected.",
        )

    return cat_obj, cat_obj.name, sub_obj, sub_obj.name


def validate_incident_category_update(
    db: Session,
    ticket: Ticket,
    *,
    fields_set: set,
    incoming_category_id: Optional[UUID] = None,
    incoming_category_name: Optional[str] = None,
    incoming_subcategory_id: Optional[UUID] = None,
    incoming_subcategory_name: Optional[str] = None,
) -> Optional[Tuple[Category, str, SubCategory, str]]:
    """
    Validate category/subcategory changes on incident updates.
    - Returns None if neither field is in fields_set (or both match existing ticket values),
      allowing unrelated updates to retain historical category/subcategory references.
    - Rejects clearing either field, changing category without a valid subcategory, or
      selecting an inactive/mismatched/cross-tenant category or subcategory.
    """
    cat_touched = any(f in fields_set for f in ("category", "category_id"))
    sub_touched = any(f in fields_set for f in ("subcategory", "subcategory_id"))
    if not cat_touched and not sub_touched:
        return None

    clean_inc_cat = (incoming_category_name or "").strip() if incoming_category_name else ""
    clean_inc_sub = (incoming_subcategory_name or "").strip() if incoming_subcategory_name else ""

    if cat_touched and not incoming_category_id and not clean_inc_cat:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Category is mandatory and cannot be empty.",
        )
    if sub_touched and not incoming_subcategory_id and not clean_inc_sub:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Subcategory is mandatory and cannot be empty.",
        )

    if cat_touched:
        if incoming_category_id:
            is_cat_changed = (not ticket.category_id) or (str(incoming_category_id) != str(ticket.category_id))
        else:
            is_cat_changed = clean_inc_cat.lower() != (ticket.category or "").strip().lower()
    else:
        is_cat_changed = False

    if is_cat_changed and not sub_touched:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Subcategory is mandatory and must be re-selected when changing Category.",
        )

    if sub_touched:
        if incoming_subcategory_id:
            is_sub_changed = (not ticket.subcategory_id) or (str(incoming_subcategory_id) != str(ticket.subcategory_id))
        else:
            is_sub_changed = clean_inc_sub.lower() != (ticket.subcategory or "").strip().lower()
    else:
        is_sub_changed = False

    # Preserve existing category/subcategory references when caller resends identical values on unrelated edits
    if (
        not is_cat_changed
        and not is_sub_changed
        and (ticket.category_id or (ticket.category or "").strip())
        and (ticket.subcategory_id or (ticket.subcategory or "").strip())
    ):
        return None

    eff_cat_id = incoming_category_id if cat_touched else ticket.category_id
    eff_cat_name = clean_inc_cat if cat_touched else ticket.category
    eff_sub_id = incoming_subcategory_id if sub_touched else ticket.subcategory_id
    eff_sub_name = clean_inc_sub if sub_touched else ticket.subcategory

    return validate_and_resolve_incident_category_and_subcategory(
        db,
        category_id=eff_cat_id,
        category_name=eff_cat_name,
        subcategory_id=eff_sub_id,
        subcategory_name=eff_sub_name,
        customer_id=ticket.customer_id,
        msp_id=ticket.msp_id,
        require_active_category=True,
        require_active_subcategory=True,
    )


def _parse_rule_ids(raw_json: Optional[str], fallback_id: Optional[UUID] = None) -> List[str]:
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                return [str(x) for x in parsed if x]
        except Exception:
            pass
    return [str(fallback_id)] if fallback_id else []


def _replace_csv_token(csv_str: Optional[str], old_name: str, new_name: str) -> Tuple[Optional[str], bool]:
    if not csv_str or csv_str.strip() == "*":
        return csv_str, False
    old_low = old_name.strip().lower()
    tokens = [t.strip() for t in csv_str.split(",") if t.strip()]
    changed = False
    updated_tokens: List[str] = []
    seen = set()
    for tok in tokens:
        if tok.lower() == old_low:
            if new_name.lower() not in seen:
                updated_tokens.append(new_name)
                seen.add(new_name.lower())
            changed = True
        else:
            if tok.lower() not in seen:
                updated_tokens.append(tok)
                seen.add(tok.lower())
    return (", ".join(updated_tokens) if updated_tokens else "*"), changed


def _update_mapping_config_category(
    mapping_cfg: Optional[Dict[str, Any]],
    field_key: str,
    old_name: str,
    new_name: str,
    entity_id: UUID,
    alias_key: str,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    if not isinstance(mapping_cfg, dict) or not mapping_cfg:
        return mapping_cfg, False

    cfg = copy.deepcopy(mapping_cfg)
    old_low = old_name.strip().lower()
    id_str = str(entity_id)
    changed = False

    def _matches(val: Any) -> bool:
        return isinstance(val, str) and (val.strip().lower() == old_low or val.strip() == id_str)

    fields_dict = cfg.get("fields") if isinstance(cfg.get("fields"), dict) else cfg
    if isinstance(fields_dict, dict) and field_key in fields_dict:
        rule = fields_dict[field_key]
        if isinstance(rule, str) and _matches(rule):
            fields_dict[field_key] = new_name
            changed = True
        elif isinstance(rule, dict):
            for k in ("default", "static_value"):
                if k in rule and _matches(rule[k]):
                    rule[k] = new_name
                    changed = True
            if isinstance(rule.get("value_map"), dict):
                for mk, mv in list(rule["value_map"].items()):
                    if _matches(mv):
                        rule["value_map"][mk] = new_name
                        changed = True

    if isinstance(cfg.get("conditional_rules"), list):
        for cond in cfg["conditional_rules"]:
            if isinstance(cond, dict) and isinstance(cond.get("set"), dict):
                if field_key in cond["set"] and _matches(cond["set"][field_key]):
                    cond["set"][field_key] = new_name
                    changed = True

    aliases = cfg.get(alias_key)
    if isinstance(aliases, dict):
        if old_low not in aliases or str(aliases.get(old_low)) != id_str:
            aliases[old_low] = id_str
            changed = True
    elif changed:
        cfg[alias_key] = {old_low: id_str}

    return cfg, changed


def _rule_references_entity(
    rule: AssignmentRoutingRule,
    entity_id: UUID,
    entity_name: str,
    id_attr: str,
    ids_json_attr: str,
    name_attr: str,
) -> bool:
    id_str = str(entity_id)
    if getattr(rule, id_attr, None) and str(getattr(rule, id_attr)) == id_str:
        return True
    if id_str in _parse_rule_ids(getattr(rule, ids_json_attr, None)):
        return True
    raw_names = getattr(rule, name_attr, None) or ""
    if raw_names and raw_names.strip() != "*":
        tokens = [t.strip().lower() for t in raw_names.split(",") if t.strip()]
        if entity_name.strip().lower() in tokens:
            return True
    return False


def get_category_dependencies(db: Session, cat: Category) -> Dict[str, int]:
    """Count incidents, routing rules, and integrations referencing a Category within its tenant."""
    cat_low = cat.name.strip().lower()

    inc_q = _apply_tenant_filter(
        db.query(Ticket).filter(
            Ticket.is_deleted == False,
            or_(
                Ticket.category_id == cat.id,
                func.lower(func.trim(Ticket.category)) == cat_low,
            ),
        ),
        Ticket,
        customer_id=cat.customer_id,
        msp_id=cat.msp_id,
    )
    incident_count = inc_q.count()

    rules_q = _apply_tenant_filter(
        db.query(AssignmentRoutingRule).filter(AssignmentRoutingRule.is_deleted == False),
        AssignmentRoutingRule,
        customer_id=cat.customer_id,
        msp_id=cat.msp_id,
    )
    routing_rule_count = sum(
        1
        for r in rules_q.all()
        if _rule_references_entity(r, cat.id, cat.name, "category_id", "category_ids_json", "category_name")
    )

    integ_q = _apply_tenant_filter(
        db.query(Integration).filter(Integration.is_deleted == False),
        Integration,
        customer_id=cat.customer_id,
        msp_id=cat.msp_id,
    )
    integration_count = 0
    for integ in integ_q.all():
        if integ.default_category_id and str(integ.default_category_id) == str(cat.id):
            integration_count += 1
        elif integ.default_category and integ.default_category.strip().lower() == cat_low:
            integration_count += 1
        else:
            _, cfg_match = _update_mapping_config_category(
                integ.mapping_config, "category", cat.name, cat.name, cat.id, "_category_aliases"
            )
            if cfg_match:
                integration_count += 1

    # Also check dependent subcategories referenced directly by subcategory_id/name
    sub_refs = 0
    for sub in getattr(cat, "subcategories", None) or []:
        deps = get_subcategory_dependencies(db, sub)
        sub_refs += deps["incidents"] + deps["routing_rules"] + deps["integrations"]

    return {
        "incidents": incident_count,
        "routing_rules": routing_rule_count,
        "integrations": integration_count,
        "subcategory_references": sub_refs,
    }


def get_subcategory_dependencies(db: Session, sub: SubCategory) -> Dict[str, int]:
    """Count incidents, routing rules, and integrations referencing a SubCategory within its tenant."""
    sub_low = sub.name.strip().lower()

    inc_q = _apply_tenant_filter(
        db.query(Ticket).filter(
            Ticket.is_deleted == False,
            or_(
                Ticket.subcategory_id == sub.id,
                func.lower(func.trim(Ticket.subcategory)) == sub_low,
            ),
        ),
        Ticket,
        customer_id=sub.customer_id,
        msp_id=sub.msp_id,
    )
    if sub.category_id:
        parent = db.query(Category).filter(Category.id == sub.category_id).first()
        if parent:
            inc_q = inc_q.filter(
                or_(
                    Ticket.subcategory_id == sub.id,
                    Ticket.category_id == parent.id,
                    func.lower(func.trim(Ticket.category)) == parent.name.strip().lower(),
                )
            )
    incident_count = inc_q.count()

    rules_q = _apply_tenant_filter(
        db.query(AssignmentRoutingRule).filter(AssignmentRoutingRule.is_deleted == False),
        AssignmentRoutingRule,
        customer_id=sub.customer_id,
        msp_id=sub.msp_id,
    )
    routing_rule_count = sum(
        1
        for r in rules_q.all()
        if _rule_references_entity(r, sub.id, sub.name, "subcategory_id", "subcategory_ids_json", "subcategory_name")
    )

    integ_q = _apply_tenant_filter(
        db.query(Integration).filter(Integration.is_deleted == False),
        Integration,
        customer_id=sub.customer_id,
        msp_id=sub.msp_id,
    )
    integration_count = 0
    for integ in integ_q.all():
        if integ.default_subcategory_id and str(integ.default_subcategory_id) == str(sub.id):
            integration_count += 1
        elif integ.default_subcategory and integ.default_subcategory.strip().lower() == sub_low:
            integration_count += 1

    return {
        "incidents": incident_count,
        "routing_rules": routing_rule_count,
        "integrations": integration_count,
    }


TERMINAL_INCIDENT_STATUSES = ("resolved", "closed", "cancelled")


def _active_tickets_base_query(db: Session, customer_id: Optional[UUID] = None, msp_id: Optional[UUID] = None):
    q = db.query(Ticket).filter(
        Ticket.is_deleted == False,
        or_(
            Ticket.status.is_(None),
            ~func.lower(func.trim(Ticket.status)).in_(TERMINAL_INCIDENT_STATUSES),
        ),
    )
    return _apply_tenant_filter(q, Ticket, customer_id=customer_id, msp_id=msp_id)


def get_active_incident_count_for_category(db: Session, cat: Category) -> int:
    """Count non-terminal (active) incidents referencing a Category or its subcategories within tenant scope."""
    cat_low = (cat.name or "").strip().lower()
    sub_ids = [s.id for s in (getattr(cat, "subcategories", None) or []) if getattr(s, "id", None)]
    conditions = [Ticket.category_id == cat.id, func.lower(func.trim(Ticket.category)) == cat_low]
    if sub_ids:
        conditions.append(Ticket.subcategory_id.in_(sub_ids))
    return _active_tickets_base_query(db, customer_id=cat.customer_id, msp_id=cat.msp_id).filter(or_(*conditions)).count()


def get_active_incident_count_for_subcategory(db: Session, sub: SubCategory) -> int:
    """Count non-terminal (active) incidents referencing a SubCategory within tenant scope."""
    sub_low = (sub.name or "").strip().lower()
    q = _active_tickets_base_query(db, customer_id=sub.customer_id, msp_id=sub.msp_id).filter(
        or_(
            Ticket.subcategory_id == sub.id,
            func.lower(func.trim(Ticket.subcategory)) == sub_low,
        )
    )
    if sub.category_id:
        parent = db.query(Category).filter(Category.id == sub.category_id).first()
        if parent:
            q = q.filter(
                or_(
                    Ticket.subcategory_id == sub.id,
                    Ticket.category_id == parent.id,
                    func.lower(func.trim(Ticket.category)) == (parent.name or "").strip().lower(),
                )
            )
    return q.count()


def get_active_incident_counts_map(
    db: Session,
    customer_id: Optional[UUID] = None,
    msp_id: Optional[UUID] = None,
) -> Tuple[Dict[str, int], Dict[str, int], Dict[str, int], Dict[Tuple[str, str], int]]:
    """Aggregate active incident counts for categories and subcategories in one query."""
    q = _active_tickets_base_query(db, customer_id=customer_id, msp_id=msp_id)
    rows = q.with_entities(Ticket.category_id, Ticket.category, Ticket.subcategory_id, Ticket.subcategory).all()
    cat_by_id: Dict[str, int] = {}
    cat_by_name: Dict[str, int] = {}
    sub_by_id: Dict[str, int] = {}
    sub_by_pair: Dict[Tuple[str, str], int] = {}

    for c_id, c_name, s_id, s_name in rows:
        c_key = (c_name or "").strip().lower()
        s_key = (s_name or "").strip().lower()
        if c_id:
            cid_str = str(c_id)
            cat_by_id[cid_str] = cat_by_id.get(cid_str, 0) + 1
        elif c_key:
            cat_by_name[c_key] = cat_by_name.get(c_key, 0) + 1
        if s_id:
            sid_str = str(s_id)
            sub_by_id[sid_str] = sub_by_id.get(sid_str, 0) + 1
        elif c_key and s_key:
            pair = (c_key, s_key)
            sub_by_pair[pair] = sub_by_pair.get(pair, 0) + 1

    return cat_by_id, cat_by_name, sub_by_id, sub_by_pair


def rename_category_with_propagation(
    db: Session,
    cat: Category,
    new_name: str,
    actor: Optional[User] = None,
) -> Dict[str, Any]:
    """
    Rename a category without altering its stable ID and propagate the new display name
    atomically across existing incidents, routing rules, and external integrations.
    Does not alter assignment groups, SLA policies, or routing targets.
    """
    old_name = (cat.name or "").strip()
    clean_new = new_name.strip()
    if old_name == clean_new:
        return {"renamed": False, "updated_incidents": 0, "updated_routing_rules": 0, "updated_integrations": 0}

    cat.name = clean_new
    db.add(cat)

    # 1. Propagate to existing incidents (preserving assignment, SLA, and timeline history)
    inc_q = _apply_tenant_filter(
        db.query(Ticket).filter(
            Ticket.is_deleted == False,
            or_(
                Ticket.category_id == cat.id,
                func.lower(func.trim(Ticket.category)) == old_name.lower(),
            ),
        ),
        Ticket,
        customer_id=cat.customer_id,
        msp_id=cat.msp_id,
    )
    tickets = inc_q.all()
    for t in tickets:
        t.category = clean_new
        t.category_id = cat.id
        db.add(t)

    # 2. Propagate to existing assignment routing rules (keep group, priority_order, and ID link intact)
    rules_q = _apply_tenant_filter(
        db.query(AssignmentRoutingRule).filter(AssignmentRoutingRule.is_deleted == False),
        AssignmentRoutingRule,
        customer_id=cat.customer_id,
        msp_id=cat.msp_id,
    )
    updated_rules = 0
    for rule in rules_q.all():
        id_linked = (
            (rule.category_id and str(rule.category_id) == str(cat.id))
            or str(cat.id) in _parse_rule_ids(rule.category_ids_json)
        )
        new_csv, name_changed = _replace_csv_token(rule.category_name, old_name, clean_new)
        if id_linked or name_changed:
            rule.category_name = new_csv if name_changed else clean_new
            existing_ids = _parse_rule_ids(rule.category_ids_json, rule.category_id)
            if str(cat.id) not in existing_ids:
                existing_ids.append(str(cat.id))
            rule.category_ids_json = json.dumps(existing_ids)
            if not rule.category_id:
                rule.category_id = cat.id
            db.add(rule)
            updated_rules += 1

    # 3. Propagate to external integration defaults & mapping_config
    integ_q = _apply_tenant_filter(
        db.query(Integration).filter(Integration.is_deleted == False),
        Integration,
        customer_id=cat.customer_id,
        msp_id=cat.msp_id,
    )
    updated_integrations = 0
    for integ in integ_q.all():
        changed_integ = False
        if integ.default_category_id and str(integ.default_category_id) == str(cat.id):
            integ.default_category = clean_new
            changed_integ = True
        elif integ.default_category and integ.default_category.strip().lower() == old_name.lower():
            integ.default_category = clean_new
            integ.default_category_id = cat.id
            changed_integ = True

        new_cfg, cfg_changed = _update_mapping_config_category(
            integ.mapping_config, "category", old_name, clean_new, cat.id, "_category_aliases"
        )
        if cfg_changed:
            integ.mapping_config = new_cfg
            changed_integ = True
        if changed_integ:
            db.add(integ)
            updated_integrations += 1

    # 4. Record audit log preserving historical old_name -> new_name mapping
    audit = AuditLog(
        action="CATEGORY_RENAMED",
        entity_type="Category",
        entity_id=cat.id,
        actor_id=actor.id if actor else None,
        actor_email=actor.email if actor else "system",
        organization_id=getattr(actor, "organization_id", None) if actor else None,
        msp_id=cat.msp_id,
        customer_id=cat.customer_id,
        details=json.dumps({
            "event": "category_renamed",
            "category_id": str(cat.id),
            "old_name": old_name,
            "new_name": clean_new,
            "updated_incidents": len(tickets),
            "updated_routing_rules": updated_rules,
            "updated_integrations": updated_integrations,
            "timestamp": f"{datetime.utcnow().isoformat()}Z",
        }),
    )
    db.add(audit)
    db.flush()

    return {
        "renamed": True,
        "category_id": str(cat.id),
        "old_name": old_name,
        "new_name": clean_new,
        "updated_incidents": len(tickets),
        "updated_routing_rules": updated_rules,
        "updated_integrations": updated_integrations,
    }


def rename_subcategory_with_propagation(
    db: Session,
    sub: SubCategory,
    new_name: str,
    actor: Optional[User] = None,
) -> Dict[str, Any]:
    """
    Rename a subcategory without changing its stable ID or parent category relationship,
    propagating the new display name atomically across incidents, routing rules, and integrations.
    """
    old_name = (sub.name or "").strip()
    clean_new = new_name.strip()
    if old_name == clean_new:
        return {"renamed": False, "updated_incidents": 0, "updated_routing_rules": 0, "updated_integrations": 0}

    parent_cat = db.query(Category).filter(Category.id == sub.category_id).first() if sub.category_id else None
    sub.name = clean_new
    db.add(sub)

    inc_q = _apply_tenant_filter(
        db.query(Ticket).filter(
            Ticket.is_deleted == False,
            or_(
                Ticket.subcategory_id == sub.id,
                func.lower(func.trim(Ticket.subcategory)) == old_name.lower(),
            ),
        ),
        Ticket,
        customer_id=sub.customer_id,
        msp_id=sub.msp_id,
    )
    if parent_cat:
        inc_q = inc_q.filter(
            or_(
                Ticket.subcategory_id == sub.id,
                Ticket.category_id == parent_cat.id,
                func.lower(func.trim(Ticket.category)) == parent_cat.name.strip().lower(),
            )
        )
    tickets = inc_q.all()
    for t in tickets:
        t.subcategory = clean_new
        t.subcategory_id = sub.id
        if parent_cat and not t.category_id:
            t.category_id = parent_cat.id
        db.add(t)

    rules_q = _apply_tenant_filter(
        db.query(AssignmentRoutingRule).filter(AssignmentRoutingRule.is_deleted == False),
        AssignmentRoutingRule,
        customer_id=sub.customer_id,
        msp_id=sub.msp_id,
    )
    updated_rules = 0
    for rule in rules_q.all():
        id_linked = (
            (rule.subcategory_id and str(rule.subcategory_id) == str(sub.id))
            or str(sub.id) in _parse_rule_ids(rule.subcategory_ids_json)
        )
        new_csv, name_changed = _replace_csv_token(rule.subcategory_name, old_name, clean_new)
        if id_linked or name_changed:
            rule.subcategory_name = new_csv if name_changed else clean_new
            existing_ids = _parse_rule_ids(rule.subcategory_ids_json, rule.subcategory_id)
            if str(sub.id) not in existing_ids:
                existing_ids.append(str(sub.id))
            rule.subcategory_ids_json = json.dumps(existing_ids)
            if not rule.subcategory_id:
                rule.subcategory_id = sub.id
            db.add(rule)
            updated_rules += 1

    integ_q = _apply_tenant_filter(
        db.query(Integration).filter(Integration.is_deleted == False),
        Integration,
        customer_id=sub.customer_id,
        msp_id=sub.msp_id,
    )
    updated_integrations = 0
    for integ in integ_q.all():
        changed_integ = False
        if integ.default_subcategory_id and str(integ.default_subcategory_id) == str(sub.id):
            integ.default_subcategory = clean_new
            changed_integ = True
        elif integ.default_subcategory and integ.default_subcategory.strip().lower() == old_name.lower():
            integ.default_subcategory = clean_new
            integ.default_subcategory_id = sub.id
            changed_integ = True

        new_cfg, cfg_changed = _update_mapping_config_category(
            integ.mapping_config, "subcategory", old_name, clean_new, sub.id, "_subcategory_aliases"
        )
        if cfg_changed:
            integ.mapping_config = new_cfg
            changed_integ = True
        if changed_integ:
            db.add(integ)
            updated_integrations += 1

    audit = AuditLog(
        action="SUBCATEGORY_RENAMED",
        entity_type="SubCategory",
        entity_id=sub.id,
        actor_id=actor.id if actor else None,
        actor_email=actor.email if actor else "system",
        organization_id=getattr(actor, "organization_id", None) if actor else None,
        msp_id=sub.msp_id,
        customer_id=sub.customer_id,
        details=json.dumps({
            "event": "subcategory_renamed",
            "subcategory_id": str(sub.id),
            "category_id": str(sub.category_id) if sub.category_id else None,
            "old_name": old_name,
            "new_name": clean_new,
            "updated_incidents": len(tickets),
            "updated_routing_rules": updated_rules,
            "updated_integrations": updated_integrations,
            "timestamp": f"{datetime.utcnow().isoformat()}Z",
        }),
    )
    db.add(audit)
    db.flush()

    return {
        "renamed": True,
        "subcategory_id": str(sub.id),
        "old_name": old_name,
        "new_name": clean_new,
        "updated_incidents": len(tickets),
        "updated_routing_rules": updated_rules,
        "updated_integrations": updated_integrations,
    }
