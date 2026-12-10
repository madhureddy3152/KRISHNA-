from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import or_, and_, func
from typing import List, Optional, Union
import uuid

from app.api.deps import get_db, get_current_active_user, get_current_active_user_optional
from app.models.user import User
from app.models.category import Category, SubCategory
from app.modules.category.schemas import (
    CategoryResponse, CategoryCreate, CategoryUpdate,
    SubCategoryResponse, SubCategoryCreate, SubCategoryUpdate,
    PaginatedCategoryResponse, StatusToggleRequest
)
from app.modules.category.service import (
    get_active_incident_count_for_category,
    get_active_incident_count_for_subcategory,
    get_active_incident_counts_map,
    get_category_dependencies,
    get_subcategory_dependencies,
    rename_category_with_propagation,
    rename_subcategory_with_propagation,
)
from app.api.tenant_scope import resolve_tenant_scope

router = APIRouter(prefix="/categories", tags=["categories"])

ALLOWED_CAT_ADMIN_ROLES = {
    "admin", "customer_admin", "customer admin", "customeradmin",
    "msp_admin", "msp admin", "administrator", "super_admin", "superuser"
}

def _require_admin(current_user: User):
    if getattr(current_user, "is_superuser", False):
        return
    user_role = (current_user.role or "").lower().strip()
    if user_role not in ALLOWED_CAT_ADMIN_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to manage categories."
        )

@router.get("", response_model=Union[PaginatedCategoryResponse, List[CategoryResponse]])
@router.get("/", response_model=Union[PaginatedCategoryResponse, List[CategoryResponse]])
def get_categories(
    include_inactive: bool = False,
    customer_id: Optional[str] = None,
    search: Optional[str] = None,
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    limit: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    query = db.query(Category)
    scope = resolve_tenant_scope(current_user, customer_id)

    if scope.is_customer_user or scope.scope_type == "SPECIFIC_CUSTOMER":
        # Customer users see ONLY their customer organization's categories
        query = query.filter(Category.customer_id == scope.customer_id)
    elif scope.scope_type == "MSP_INTERNAL":
        query = query.filter(
            Category.customer_id.is_(None),
            or_(Category.msp_id == scope.msp_id, Category.msp_id.is_(None))
        )
    else:
        # Default MSP View: ONLY MSP internal categories, never show customer categories
        if scope.msp_id:
            query = query.filter(
                Category.customer_id.is_(None),
                or_(Category.msp_id == scope.msp_id, Category.msp_id.is_(None))
            )
        elif current_user.is_superuser:
            query = query.filter(Category.customer_id.is_(None))
        else:
            query = query.filter(Category.id == None)

    if not include_inactive:
        query = query.filter(Category.is_active == True)
    
    if search and search.strip():
        term = f"%{search.strip()}%"
        query = query.filter(
            or_(
                Category.name.ilike(term),
                Category.code.ilike(term),
                Category.description.ilike(term)
            )
        )

    results = query.order_by(Category.display_order, Category.name).all()

    # Deduplicate categories by case-insensitive name so options never repeat
    seen_names = set()
    unique_categories = []
    for c in results:
        norm = c.name.strip().lower()
        if norm not in seen_names:
            seen_names.add(norm)
            unique_categories.append(c)

    count_cust_id = scope.customer_id if (scope.is_customer_user or scope.scope_type == "SPECIFIC_CUSTOMER") else None
    cat_by_id, cat_by_name, sub_by_id, sub_by_pair = get_active_incident_counts_map(
        db, customer_id=count_cust_id, msp_id=scope.msp_id
    )

    serialized = []
    for c in unique_categories:
        item = CategoryResponse.model_validate(c)
        c_norm = (c.name or "").strip().lower()
        if not include_inactive:
            item.subcategories = [s for s in (item.subcategories or []) if s.is_active]
        sub_count_sum = 0
        for s_item in (item.subcategories or []):
            s_norm = (s_item.name or "").strip().lower()
            s_cnt = sub_by_id.get(str(s_item.id), 0) + sub_by_pair.get((c_norm, s_norm), 0)
            s_item.active_incidents_count = s_cnt
            sub_count_sum += s_cnt
        item.active_incidents_count = max(
            cat_by_id.get(str(c.id), 0) + cat_by_name.get(c_norm, 0),
            sub_count_sum,
        )
        serialized.append(item)

    if page is not None:
        p = max(1, page)
        ps = max(1, min(100, page_size or 10))
        total = len(serialized)
        total_pages = max(1, (total + ps - 1) // ps)
        start_idx = (p - 1) * ps
        items = serialized[start_idx : start_idx + ps]
        return PaginatedCategoryResponse(
            items=items,
            total=total,
            page=p,
            page_size=ps,
            total_pages=total_pages
        )

    if limit and limit > 0:
        serialized = serialized[:limit]

    return serialized

@router.post("", response_model=CategoryResponse, status_code=status.HTTP_201_CREATED)
@router.post("/", response_model=CategoryResponse, status_code=status.HTTP_201_CREATED)
def create_category(
    payload: CategoryCreate,
    customer_id: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    _require_admin(current_user)
    
    cat_name = (payload.name or "").strip() if payload.name is not None else ""
    if not cat_name:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "status": 400,
                "error": "Bad Request",
                "message": "category should cannot be empty"
            }
        )
    if len(cat_name) < 2:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "status": 400,
                "error": "Bad Request",
                "message": "category length should be minimum 2 charectors"
            }
        )
    if len(cat_name) > 100:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "status": 400,
                "error": "Bad Request",
                "message": "category length should be only 100 charectors"
            }
        )

    scope = resolve_tenant_scope(current_user, customer_id)
    target_msp_id = current_user.msp_id
    if scope.is_customer_user or scope.scope_type == "SPECIFIC_CUSTOMER":
        target_customer_id = scope.customer_id
    elif current_user.customer_id:
        target_customer_id = current_user.customer_id
    else:
        target_customer_id = None

    # Enforce case-insensitive uniqueness within organization tenant isolation
    dup_query = db.query(Category).filter(
        func.lower(func.trim(Category.name)) == cat_name.lower()
    )
    if target_customer_id:
        dup_query = dup_query.filter(Category.customer_id == target_customer_id)
    else:
        dup_query = dup_query.filter(
            Category.customer_id.is_(None),
            or_(Category.msp_id == target_msp_id, Category.msp_id.is_(None))
        )

    if dup_query.first():
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "status": 400,
                "error": "Bad Request",
                "message": "A category with this name already exists."
            }
        )

    initial_subs_payload: List[SubCategoryCreate] = []
    if payload.subcategories:
        initial_subs_payload.extend(payload.subcategories)
    elif payload.initial_subcategory:
        initial_subs_payload.append(SubCategoryCreate(name=payload.initial_subcategory, is_active=True))

    seen_sub_names = set()
    cleaned_subs: List[dict] = []
    for sub_in in initial_subs_payload:
        sub_nm = (sub_in.name or "").strip() if sub_in.name is not None else ""
        if not sub_nm:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"status": 400, "error": "Bad Request", "message": "subcategory should cannot be empty"},
            )
        if len(sub_nm) < 2:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"status": 400, "error": "Bad Request", "message": "subcategory length should be minimum 2 charectors"},
            )
        if len(sub_nm) > 100:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"status": 400, "error": "Bad Request", "message": "subcategory length should be only 100 charectors"},
            )
        if sub_nm.lower() in seen_sub_names:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"status": 400, "error": "Bad Request", "message": f"Duplicate subcategory name '{sub_nm}' in category."},
            )
        seen_sub_names.add(sub_nm.lower())
        sub_dict = sub_in.model_dump() if hasattr(sub_in, "model_dump") else sub_in.dict()
        sub_dict["name"] = sub_nm
        cleaned_subs.append(sub_dict)

    will_be_active = payload.is_active is not False
    has_active_sub = any(s.get("is_active") is not False for s in cleaned_subs)
    if will_be_active and not has_active_sub:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "status": 400,
                "error": "Bad Request",
                "detail": "An active category must have at least one active subcategory.",
                "message": "An active category must have at least one active subcategory.",
            },
        )

    data = payload.model_dump(exclude_unset=True) if hasattr(payload, "model_dump") else payload.dict()
    valid_cols = {c.name for c in Category.__table__.columns}
    create_kwargs = {k: v for k, v in data.items() if k in valid_cols and v is not None}
    create_kwargs["name"] = cat_name
    create_kwargs["msp_id"] = target_msp_id
    create_kwargs["customer_id"] = target_customer_id

    cat = Category(**create_kwargs)
    db.add(cat)
    db.flush()

    for idx, sub_dict in enumerate(cleaned_subs):
        db.add(
            SubCategory(
                category_id=cat.id,
                name=sub_dict["name"],
                code=sub_dict.get("code"),
                description=sub_dict.get("description"),
                is_active=sub_dict.get("is_active") is not False,
                display_order=sub_dict.get("display_order") if sub_dict.get("display_order") is not None else idx,
                msp_id=target_msp_id,
                customer_id=target_customer_id,
            )
        )

    db.commit()
    db.refresh(cat)
    return cat

@router.put("/{category_id}", response_model=CategoryResponse)
def update_category(
    category_id: uuid.UUID,
    payload: CategoryUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    _require_admin(current_user)
    
    query = db.query(Category).filter(Category.id == category_id)
    if current_user.customer_id:
        query = query.filter(Category.customer_id == current_user.customer_id)
    elif current_user.msp_id and not current_user.is_superuser:
        query = query.filter(
            Category.customer_id.is_(None),
            or_(Category.msp_id == current_user.msp_id, Category.msp_id.is_(None))
        )

    cat = query.first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")
    
    if payload.name is not None:
        cat_name = payload.name.strip()
        if not cat_name:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "status": 400,
                    "error": "Bad Request",
                    "message": "category should cannot be empty"
                }
            )
        if len(cat_name) < 2:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "status": 400,
                    "error": "Bad Request",
                    "message": "category length should be minimum 2 charectors"
                }
            )
        if len(cat_name) > 100:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "status": 400,
                    "error": "Bad Request",
                    "message": "category length should be only 100 charectors"
                }
            )
        
        dup_query = db.query(Category).filter(
            Category.id != cat.id,
            func.lower(func.trim(Category.name)) == cat_name.lower()
        )
        if cat.customer_id:
            dup_query = dup_query.filter(Category.customer_id == cat.customer_id)
        else:
            dup_query = dup_query.filter(
                Category.customer_id.is_(None),
                or_(Category.msp_id == cat.msp_id, Category.msp_id.is_(None))
            )

        if dup_query.first():
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "status": 400,
                    "error": "Bad Request",
                    "message": "A category with this name already exists."
                }
            )
    else:
        cat_name = None

    prev_is_active = bool(cat.is_active)
    if payload.is_active is True:
        active_sub_count = (
            db.query(SubCategory)
            .filter(SubCategory.category_id == cat.id, SubCategory.is_active == True)
            .count()
        )
        if active_sub_count == 0:
            msg = f"Cannot activate category '{cat.name}' because every active category must have at least one active subcategory. Add or activate a subcategory first."
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "status": 400,
                    "error": "Bad Request",
                    "detail": msg,
                    "message": msg,
                },
            )

    if payload.is_active is False:
        active_incidents = get_active_incident_count_for_category(db, cat)
        if active_incidents > 0:
            msg = f"Cannot deactivate category '{cat.name}' because it has {active_incidents} active incident(s). Please resolve or close those incidents first."
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "status": 400,
                    "error": "Bad Request",
                    "detail": msg,
                    "message": msg,
                    "active_incidents_count": active_incidents,
                },
            )

    try:
        if cat_name is not None and cat_name != cat.name:
            rename_category_with_propagation(db, cat, cat_name, actor=current_user)

        update_payload = payload.model_dump(exclude_unset=True) if hasattr(payload, "model_dump") else payload.dict(exclude_unset=True)
        for field, val in update_payload.items():
            if field != "name":
                setattr(cat, field, val)

        if "is_active" in update_payload and bool(cat.is_active) != prev_is_active:
            from app.models.audit_log import AuditLog
            import json as _json
            db.add(AuditLog(
                action="CATEGORY_ACTIVATED" if cat.is_active else "CATEGORY_DEACTIVATED",
                entity_type="Category",
                entity_id=cat.id,
                actor_id=current_user.id,
                actor_email=current_user.email,
                organization_id=getattr(current_user, "organization_id", None),
                msp_id=cat.msp_id,
                customer_id=cat.customer_id,
                details=_json.dumps({"category_id": str(cat.id), "name": cat.name, "is_active": bool(cat.is_active)}),
            ))

        db.commit()
        db.refresh(cat)
    except Exception:
        db.rollback()
        raise
    return cat


@router.patch("/{category_id}/status", response_model=CategoryResponse)
def toggle_category_status(
    category_id: uuid.UUID,
    payload: StatusToggleRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """Deactivate or reactivate a category without losing historical relationships."""
    return update_category(
        category_id=category_id,
        payload=CategoryUpdate(is_active=payload.is_active),
        db=db,
        current_user=current_user,
    )

@router.delete("/{category_id}")
def delete_category(
    category_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    _require_admin(current_user)
    
    query = db.query(Category).filter(Category.id == category_id)
    if current_user.customer_id:
        query = query.filter(Category.customer_id == current_user.customer_id)
    elif current_user.msp_id and not current_user.is_superuser:
        query = query.filter(
            Category.customer_id.is_(None),
            or_(Category.msp_id == current_user.msp_id, Category.msp_id.is_(None))
        )

    cat = query.first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")

    deps = get_category_dependencies(db, cat)
    total_refs = deps["incidents"] + deps["routing_rules"] + deps["integrations"] + deps["subcategory_references"]
    if total_refs > 0:
        parts = []
        if deps["incidents"] > 0:
            parts.append(f"{deps['incidents']} incident(s)")
        if deps["routing_rules"] > 0:
            parts.append(f"{deps['routing_rules']} routing rule(s)")
        if deps["integrations"] > 0:
            parts.append(f"{deps['integrations']} external integration(s)")
        if deps["subcategory_references"] > 0:
            parts.append(f"{deps['subcategory_references']} subcategory reference(s)")
        ref_summary = ", ".join(parts)
        active_incidents = get_active_incident_count_for_category(db, cat)
        hint = (
            f"Active incidents ({active_incidents}) must be resolved or closed before the category can be deactivated."
            if active_incidents > 0
            else "Please deactivate the category instead to preserve historical data."
        )
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "status": 400,
                "error": "Bad Request",
                "detail": f"Cannot permanently delete category '{cat.name}' because it is referenced by {ref_summary}. {hint}",
                "message": f"Cannot permanently delete category '{cat.name}' because it is referenced by {ref_summary}. {hint}",
                "dependencies": deps,
                "active_incidents_count": active_incidents,
            }
        )

    cat_name = cat.name
    db.delete(cat)
    db.commit()
    return {
        "success": True,
        "message": f"Category '{cat_name}' deleted successfully",
        "data": {
            "id": str(category_id),
            "name": cat_name,
            "deleted": True
        }
    }

@router.get("/{category_id}/subcategories", response_model=List[SubCategoryResponse])
def get_subcategories(
    category_id: uuid.UUID,
    include_inactive: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    query = db.query(SubCategory).filter(SubCategory.category_id == category_id)
    if current_user.customer_id:
        query = query.filter(SubCategory.customer_id == current_user.customer_id)
    elif current_user.msp_id:
        query = query.filter(SubCategory.customer_id.is_(None))
        query = query.filter(or_(SubCategory.msp_id == current_user.msp_id, SubCategory.msp_id.is_(None)))
    elif not current_user.is_superuser:
        query = query.filter(SubCategory.id == None)

    if not include_inactive:
        query = query.filter(SubCategory.is_active == True)
    
    return query.order_by(SubCategory.display_order, SubCategory.name).all()

@router.post("/{category_id}/subcategories", response_model=SubCategoryResponse, status_code=status.HTTP_201_CREATED)
def create_subcategory(
    category_id: uuid.UUID,
    payload: SubCategoryCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    _require_admin(current_user)
    
    # Validate parent category existence and tenant ownership
    parent_cat_q = db.query(Category).filter(Category.id == category_id)
    if current_user.customer_id:
        parent_cat_q = parent_cat_q.filter(Category.customer_id == current_user.customer_id)
    elif current_user.msp_id and not current_user.is_superuser:
        parent_cat_q = parent_cat_q.filter(Category.customer_id.is_(None), or_(Category.msp_id == current_user.msp_id, Category.msp_id.is_(None)))
    parent_cat = parent_cat_q.first()
    if not parent_cat:
        raise HTTPException(status_code=404, detail="Parent category not found.")

    sub_name = (payload.name or "").strip() if payload.name is not None else ""
    if not sub_name:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "status": 400,
                "error": "Bad Request",
                "message": "subcategory should cannot be empty"
            }
        )
    if len(sub_name) < 2:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "status": 400,
                "error": "Bad Request",
                "message": "subcategory length should be minimum 2 charectors"
            }
        )
    if len(sub_name) > 100:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "status": 400,
                "error": "Bad Request",
                "message": "subcategory length should be only 100 charectors"
            }
        )

    dup_sub = db.query(SubCategory).filter(
        SubCategory.category_id == category_id,
        func.lower(func.trim(SubCategory.name)) == sub_name.lower()
    ).first()
    if dup_sub:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "status": 400,
                "error": "Bad Request",
                "message": "A subcategory with this name already exists under this category."
            }
        )

    data = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
    data["name"] = sub_name
    data["category_id"] = category_id
    data["msp_id"] = parent_cat.msp_id
    data["customer_id"] = parent_cat.customer_id

    sub = SubCategory(**data)
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return sub

@router.put("/subcategories/{subcategory_id}", response_model=SubCategoryResponse)
def update_subcategory(
    subcategory_id: uuid.UUID,
    payload: SubCategoryUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    _require_admin(current_user)
    
    query = db.query(SubCategory).filter(SubCategory.id == subcategory_id)
    if current_user.customer_id:
        query = query.filter(SubCategory.customer_id == current_user.customer_id)
    elif current_user.msp_id and not current_user.is_superuser:
        query = query.filter(SubCategory.customer_id.is_(None), or_(SubCategory.msp_id == current_user.msp_id, SubCategory.msp_id.is_(None)))

    sub = query.first()
    if not sub:
        raise HTTPException(status_code=404, detail="Subcategory not found")
    
    if payload.name is not None:
        sub_name = payload.name.strip()
        if not sub_name:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "status": 400,
                    "error": "Bad Request",
                    "message": "subcategory should cannot be empty"
                }
            )
        if len(sub_name) < 2:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "status": 400,
                    "error": "Bad Request",
                    "message": "subcategory length should be minimum 2 charectors"
                }
            )
        if len(sub_name) > 100:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "status": 400,
                    "error": "Bad Request",
                    "message": "subcategory length should be only 100 charectors"
                }
            )
        dup_sub = db.query(SubCategory).filter(
            SubCategory.id != sub.id,
            SubCategory.category_id == sub.category_id,
            func.lower(func.trim(SubCategory.name)) == sub_name.lower()
        ).first()
        if dup_sub:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "status": 400,
                    "error": "Bad Request",
                    "message": "A subcategory with this name already exists under this category."
                }
            )
    else:
        sub_name = None

    if payload.is_active is False and sub.category_id:
        parent_cat = db.query(Category).filter(Category.id == sub.category_id).first()
        if parent_cat and parent_cat.is_active:
            remaining_active = (
                db.query(SubCategory)
                .filter(
                    SubCategory.category_id == sub.category_id,
                    SubCategory.id != sub.id,
                    SubCategory.is_active == True,
                )
                .count()
            )
            if remaining_active == 0:
                msg = f"Cannot deactivate '{sub.name}' because active category '{parent_cat.name}' requires at least one active subcategory. Deactivate the category or activate another subcategory first."
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={
                        "status": 400,
                        "error": "Bad Request",
                        "detail": msg,
                        "message": msg,
                    },
                )

    if payload.is_active is False:
        active_sub_incidents = get_active_incident_count_for_subcategory(db, sub)
        if active_sub_incidents > 0:
            msg = f"Cannot deactivate subcategory '{sub.name}' because it has {active_sub_incidents} active incident(s). Please resolve or close those incidents first."
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "status": 400,
                    "error": "Bad Request",
                    "detail": msg,
                    "message": msg,
                    "active_incidents_count": active_sub_incidents,
                },
            )

    try:
        if sub_name is not None and sub_name != sub.name:
            rename_subcategory_with_propagation(db, sub, sub_name, actor=current_user)

        update_payload = payload.model_dump(exclude_unset=True) if hasattr(payload, "model_dump") else payload.dict(exclude_unset=True)
        for field, val in update_payload.items():
            if field != "name":
                setattr(sub, field, val)

        db.commit()
        db.refresh(sub)
    except Exception:
        db.rollback()
        raise
    return sub


@router.patch("/subcategories/{subcategory_id}/status", response_model=SubCategoryResponse)
def toggle_subcategory_status(
    subcategory_id: uuid.UUID,
    payload: StatusToggleRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """Deactivate or reactivate a subcategory without losing historical relationships."""
    return update_subcategory(
        subcategory_id=subcategory_id,
        payload=SubCategoryUpdate(is_active=payload.is_active),
        db=db,
        current_user=current_user,
    )

@router.delete("/subcategories/{subcategory_id}")
def delete_subcategory(
    subcategory_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    _require_admin(current_user)
    
    query = db.query(SubCategory).filter(SubCategory.id == subcategory_id)
    if current_user.customer_id:
        query = query.filter(SubCategory.customer_id == current_user.customer_id)
    elif current_user.msp_id and not current_user.is_superuser:
        query = query.filter(SubCategory.customer_id.is_(None), or_(SubCategory.msp_id == current_user.msp_id, SubCategory.msp_id.is_(None)))

    sub = query.first()
    if not sub:
        raise HTTPException(status_code=404, detail="Subcategory not found")

    deps = get_subcategory_dependencies(db, sub)
    total_refs = deps["incidents"] + deps["routing_rules"] + deps["integrations"]
    if total_refs > 0:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "status": 400,
                "error": "Bad Request",
                "detail": f"Cannot permanently delete subcategory '{sub.name}' because it is referenced by existing incident(s), routing rule(s), or integration(s). Please deactivate it instead.",
                "message": f"Cannot permanently delete subcategory '{sub.name}' because it is referenced by existing incident(s), routing rule(s), or integration(s). Please deactivate it instead.",
                "dependencies": deps,
            }
        )

    if sub.category_id:
        parent_cat = db.query(Category).filter(Category.id == sub.category_id).first()
        if parent_cat and parent_cat.is_active:
            remaining_active = (
                db.query(SubCategory)
                .filter(
                    SubCategory.category_id == sub.category_id,
                    SubCategory.id != sub.id,
                    SubCategory.is_active == True,
                )
                .count()
            )
            if remaining_active == 0:
                msg = f"Cannot delete '{sub.name}' because active category '{parent_cat.name}' requires at least one active subcategory. Deactivate the category or add another active subcategory first."
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={
                        "status": 400,
                        "error": "Bad Request",
                        "detail": msg,
                        "message": msg,
                    },
                )

    sub_name = sub.name
    db.delete(sub)
    db.commit()
    return {
        "success": True,
        "message": f"Subcategory '{sub_name}' deleted successfully",
        "data": {
            "id": str(subcategory_id),
            "name": sub_name,
            "deleted": True
        }
    }
