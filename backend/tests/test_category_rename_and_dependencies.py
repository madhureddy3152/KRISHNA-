import json
import unittest
import uuid
from datetime import datetime
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import os as _os
import sys as _sys

_BACKEND_DIR = _os.path.abspath(_os.path.join(_os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in _sys.path:
    _sys.path.insert(0, _BACKEND_DIR)
import tests._bootstrap  # noqa: E402, F401

import app.db.base  # noqa: F401
from app.api.deps import get_db, get_current_active_user, get_current_user_optional
from app.db.base_class import Base
from app.models.admin_config import AdminSystemConfig
from app.models.assignment_group import AssignmentGroup, GroupMember
from app.models.audit_log import AuditLog
from app.models.category import Category, SubCategory
from app.models.customer import Customer
from app.models.msp import MSP
from app.models.routing_rule import AssignmentRoutingRule
from app.models.sla import SLA
from app.models.ticket import Ticket
from app.models.ticket_timeline import TicketTimeline
from app.models.user import User
from app.modules.category.api import router as category_router
from app.modules.incident.api import router as incident_router
from app.modules.incident.schemas import IncidentCreate
from app.modules.incident.service import incident_service
from app.modules.integration.api import router as integration_router
from app.modules.integration.models import Integration, IntegrationCredential
from app.modules.integration.schemas import IntegrationCreate
from app.modules.integration.security import generate_api_key
from app.modules.integration.service import integration_service
from app.modules.reports.api import router as reports_router
from app.modules.routing_engine.api import router as routing_router


class TestCategoryRenameAndDependencies(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            echo=False,
        )

        @event.listens_for(self.engine, "connect")
        def _register_sqlite_now(dbapi_connection, _connection_record):
            dbapi_connection.create_function("NOW", 0, lambda: datetime.utcnow().isoformat())

        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.SessionLocal()

        self.msp_id = uuid.uuid4()
        self.cust_a_id = uuid.uuid4()
        self.cust_b_id = uuid.uuid4()

        self.db.add(MSP(id=self.msp_id, name="Primary MSP", code="MSP1", domain="msp1.local", is_active=True))
        self.db.add_all([
            Customer(
                id=self.cust_a_id,
                name="Customer A",
                code="CUSTA",
                msp_id=self.msp_id,
                sla_contract="Gold",
                support_team_available=True,
                is_active=True,
            ),
            Customer(
                id=self.cust_b_id,
                name="Customer B",
                code="CUSTB",
                msp_id=self.msp_id,
                sla_contract="Gold",
                support_team_available=True,
                is_active=True,
            ),
            AdminSystemConfig(id=uuid.uuid4(), msp_id=self.msp_id, support_team_available=True),
        ])

        self.sla_a_p3 = SLA(
            id=uuid.uuid4(),
            name="Gold - P3",
            tier_name="Gold",
            priority="P3 - Moderate",
            response_time_minutes=60,
            resolution_time_minutes=480,
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            business_hours_mode="24x7",
        )
        self.db.add(self.sla_a_p3)

        self.grp_net_a = AssignmentGroup(
            id=uuid.uuid4(),
            name="Alpha Network Group",
            owner_type="CUSTOMER",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            assignment_method="Manual Claim",
            is_active=True,
        )
        self.grp_vpn_a = AssignmentGroup(
            id=uuid.uuid4(),
            name="Alpha VPN Group",
            owner_type="CUSTOMER",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            assignment_method="Manual Claim",
            is_active=True,
        )
        self.grp_net_b = AssignmentGroup(
            id=uuid.uuid4(),
            name="Beta Network Group",
            owner_type="CUSTOMER",
            customer_id=self.cust_b_id,
            msp_id=self.msp_id,
            assignment_method="Manual Claim",
            is_active=True,
        )
        self.db.add_all([self.grp_net_a, self.grp_vpn_a, self.grp_net_b])

        self.admin_a = User(
            id=uuid.uuid4(),
            email="admin@a.test",
            full_name="Admin A",
            hashed_password="x",
            role="customer_admin",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.agent_a = User(
            id=uuid.uuid4(),
            email="agent@a.test",
            full_name="Agent A",
            hashed_password="x",
            role="agent",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            assignment_group_id=self.grp_net_a.id,
            is_active=True,
        )
        self.admin_b = User(
            id=uuid.uuid4(),
            email="admin@b.test",
            full_name="Admin B",
            hashed_password="x",
            role="customer_admin",
            customer_id=self.cust_b_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.db.add_all([self.admin_a, self.agent_a, self.admin_b])
        self.db.add(GroupMember(id=uuid.uuid4(), group_id=self.grp_net_a.id, user_id=self.agent_a.id))
        self.db.add(GroupMember(id=uuid.uuid4(), group_id=self.grp_vpn_a.id, user_id=self.agent_a.id))

        # Categories for Customer A and Customer B (both initially named "Network")
        self.cat_a = Category(
            id=uuid.uuid4(),
            name="Network",
            code="NET",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.sub_a_vpn = SubCategory(
            id=uuid.uuid4(),
            category_id=self.cat_a.id,
            name="VPN",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.cat_b = Category(
            id=uuid.uuid4(),
            name="Network",
            code="NETB",
            customer_id=self.cust_b_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.sub_b_lan = SubCategory(
            id=uuid.uuid4(),
            category_id=self.cat_b.id,
            name="LAN",
            customer_id=self.cust_b_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.cat_unused = Category(
            id=uuid.uuid4(),
            name="Unused Temp",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.db.add_all([self.cat_a, self.sub_a_vpn, self.cat_b, self.sub_b_lan, self.cat_unused])
        self.db.commit()

        self._seq = 0

        def _fake_ticket_number(db, msp_id=None, ticket_type="incident"):
            self._seq += 1
            return f"INC{self._seq:06d}"

        p_num = patch.object(incident_service, "_generate_ticket_number", side_effect=_fake_ticket_number)
        p_num.start()
        self.addCleanup(p_num.stop)

        self.current_user = self.admin_a
        self.app = FastAPI()
        self.app.include_router(category_router, prefix="/api/v1")
        self.app.include_router(incident_router, prefix="/api/v1/incidents")
        self.app.include_router(routing_router, prefix="/api/v1/routing-rules")
        self.app.include_router(integration_router, prefix="/api/v1/integrations")
        self.app.include_router(reports_router, prefix="/api/v1/reports")

        def override_get_db():
            try:
                yield self.db
            finally:
                pass

        self.app.dependency_overrides[get_db] = override_get_db
        self.app.dependency_overrides[get_current_active_user] = lambda: self.current_user
        self.app.dependency_overrides[get_current_user_optional] = lambda: self.current_user
        self.client = TestClient(self.app)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_category_and_subcategory_rename_propagates_across_incidents_routing_reports_integrations_and_isolation(self):
        # 1. Create Routing Rules (linked by stable category_id / subcategory_id)
        r_net = self.client.post(
            "/api/v1/routing-rules",
            json={
                "rule_name": "Alpha Network Rule",
                "category_id": str(self.cat_a.id),
                "category_ids": [str(self.cat_a.id)],
                "category_name": "Network",
                "subcategory_name": "*",
                "target_assignment_group_id": str(self.grp_net_a.id),
                "target_assignment_group_name": self.grp_net_a.name,
            },
        )
        self.assertEqual(r_net.status_code, 200, r_net.text)
        net_rule_id = r_net.json()["id"]

        r_vpn = self.client.post(
            "/api/v1/routing-rules",
            json={
                "rule_name": "Alpha VPN Rule",
                "category_id": str(self.cat_a.id),
                "category_ids": [str(self.cat_a.id)],
                "category_name": "Network",
                "subcategory_id": str(self.sub_a_vpn.id),
                "subcategory_ids": [str(self.sub_a_vpn.id)],
                "subcategory_name": "VPN",
                "target_assignment_group_id": str(self.grp_vpn_a.id),
                "target_assignment_group_name": self.grp_vpn_a.name,
            },
        )
        self.assertEqual(r_vpn.status_code, 200, r_vpn.text)

        # Customer B rule also using "Network" (must stay untouched by Customer A rename)
        self.db.add(
            AssignmentRoutingRule(
                id=uuid.uuid4(),
                rule_name="Beta Network Rule",
                priority_order=1,
                is_active=True,
                owner_type="CUSTOMER",
                module_type="incident",
                incident_source="*",
                category_id=self.cat_b.id,
                category_ids_json=json.dumps([str(self.cat_b.id)]),
                category_name="Network",
                subcategory_name="*",
                customer_id=self.cust_b_id,
                msp_id=self.msp_id,
                target_assignment_group_id=self.grp_net_b.id,
                target_assignment_group_name=self.grp_net_b.name,
            )
        )
        self.db.commit()

        # 2. Create existing incidents in Customer A and Customer B before rename
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            t_existing_a = incident_service.create_incident(
                self.db,
                IncidentCreate(
                    title="Existing Network Ticket",
                    description="Router packet loss",
                    category="Network",
                    subcategory="VPN",
                    priority="P3 - Moderate",
                ),
                user_id=self.admin_a.id,
            )
            t_existing_b = incident_service.create_incident(
                self.db,
                IncidentCreate(
                    title="Beta Network Ticket",
                    description="Beta router issue",
                    category="Network",
                    subcategory="LAN",
                    priority="P3 - Moderate",
                ),
                user_id=self.admin_b.id,
            )
        t_existing_a.assigned_to_id = self.agent_a.id
        t_existing_a.status = "In Progress"
        self.db.commit()
        orig_cat_id = self.cat_a.id
        orig_group_a = t_existing_a.assignment_group_id
        orig_resp_due = t_existing_a.response_sla_due
        orig_res_due = t_existing_a.resolution_sla_due
        orig_sla_id = t_existing_a.sla_id
        orig_tl_count = self.db.query(TicketTimeline).filter(TicketTimeline.ticket_id == t_existing_a.id).count()

        # 3. Create External Integration mapped to "Network"
        integ_a = integration_service.create_integration(
            self.db,
            IntegrationCreate(
                name="NetMon A",
                default_category="Network",
                default_subcategory="VPN",
                mapping_config={
                    "fields": {
                        "title": {"template": "Alert: {{msg}}"},
                        "category": {"source_path": "type", "value_map": {"NET": "Network"}, "default": "Network"},
                    }
                },
            ),
            msp_id=self.msp_id,
            customer_id=self.cust_a_id,
            user_id=self.admin_a.id,
        )
        self.assertEqual(integ_a.default_category_id, self.cat_a.id)
        raw_key, key_prefix, key_hash = generate_api_key()
        self.db.add(
            IntegrationCredential(
                id=uuid.uuid4(),
                integration_id=integ_a.id,
                name="NetMon Token",
                key_prefix=key_prefix,
                hashed_secret=key_hash,
                scopes=["incidents:create", "incidents:read", "incidents:update"],
                is_revoked=False,
                customer_id=self.cust_a_id,
                msp_id=self.msp_id,
            )
        )
        self.db.commit()

        # 4. RENAME Customer A Category "Network" -> "Network & Connectivity" & Subcategory "VPN" -> "Corporate VPN"
        rename_cat_resp = self.client.put(
            f"/api/v1/categories/{self.cat_a.id}",
            json={"name": "Network & Connectivity"},
        )
        self.assertEqual(rename_cat_resp.status_code, 200, rename_cat_resp.text)
        self.assertEqual(rename_cat_resp.json()["id"], str(orig_cat_id))
        self.assertEqual(rename_cat_resp.json()["name"], "Network & Connectivity")

        rename_sub_resp = self.client.put(
            f"/api/v1/categories/subcategories/{self.sub_a_vpn.id}",
            json={"name": "Corporate VPN"},
        )
        self.assertEqual(rename_sub_resp.status_code, 200, rename_sub_resp.text)
        self.assertEqual(rename_sub_resp.json()["name"], "Corporate VPN")

        # Assert existing incident A updated display name without altering group, assignee, SLA, or timeline history
        self.db.refresh(t_existing_a)
        self.assertEqual(t_existing_a.category_id, orig_cat_id)
        self.assertEqual(t_existing_a.category, "Network & Connectivity")
        self.assertEqual(t_existing_a.subcategory_id, self.sub_a_vpn.id)
        self.assertEqual(t_existing_a.subcategory, "Corporate VPN")
        self.assertEqual(t_existing_a.assignment_group_id, orig_group_a)
        self.assertEqual(t_existing_a.assigned_to_id, self.agent_a.id)
        self.assertEqual(t_existing_a.response_sla_due, orig_resp_due)
        self.assertEqual(t_existing_a.resolution_sla_due, orig_res_due)
        self.assertEqual(t_existing_a.sla_id, orig_sla_id)
        self.assertEqual(
            self.db.query(TicketTimeline).filter(TicketTimeline.ticket_id == t_existing_a.id).count(),
            orig_tl_count,
        )

        # Assert audit trail recorded rename
        cat_audit = self.db.query(AuditLog).filter(
            AuditLog.entity_id == orig_cat_id,
            AuditLog.action == "CATEGORY_RENAMED",
        ).one()
        self.assertEqual(json.loads(cat_audit.details)["old_name"], "Network")
        self.assertEqual(json.loads(cat_audit.details)["new_name"], "Network & Connectivity")

        # Assert Customer B isolation: Customer B category, ticket, and routing rule remain "Network"
        self.db.refresh(self.cat_b)
        self.db.refresh(t_existing_b)
        self.assertEqual(self.cat_b.name, "Network")
        self.assertEqual(t_existing_b.category, "Network")

        # Assert Routing Rules reflect new name & keep matching by ID + new name
        rules_resp = self.client.get("/api/v1/routing-rules")
        self.assertEqual(rules_resp.status_code, 200)
        rule_a_json = next(r for r in rules_resp.json() if r["id"] == net_rule_id)
        self.assertEqual(rule_a_json["category_name"], "Network & Connectivity")
        self.assertIn(str(orig_cat_id), rule_a_json["category_ids"])
        self.assertEqual(rule_a_json["target_assignment_group_id"], str(self.grp_net_a.id))

        # New incident created using renamed category & subcategory routes accurately
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            t_new_a = incident_service.create_incident(
                self.db,
                IncidentCreate(
                    title="New Incident After Rename",
                    description="Testing routing after rename",
                    category_id=orig_cat_id,
                    category="Network & Connectivity",
                    subcategory_id=self.sub_a_vpn.id,
                    priority="P3 - Moderate",
                ),
                user_id=self.admin_a.id,
            )
        self.assertEqual(t_new_a.category, "Network & Connectivity")
        self.assertEqual(t_new_a.subcategory, "Corporate VPN")
        self.assertEqual(t_new_a.assignment_group_id, self.grp_vpn_a.id)

        # External Integration continues working after rename (both mapped & pre-rename alias)
        self.db.refresh(integ_a)
        self.assertEqual(integ_a.default_category, "Network & Connectivity")
        self.assertEqual(integ_a.default_subcategory, "Corporate VPN")
        self.current_user = None
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            ext_resp = self.client.post(
                f"/api/v1/integrations/{integ_a.id}/events",
                json={"msg": "Link down", "type": "NET", "external_event_id": "EXT-NET-1"},
                headers={"X-API-Key": raw_key},
            )
        self.assertEqual(ext_resp.status_code, 200, ext_resp.text)
        ext_ticket = self.db.query(Ticket).filter(Ticket.id == uuid.UUID(ext_resp.json()["incident_id"])).one()
        self.assertEqual(ext_ticket.category_id, orig_cat_id)
        self.assertEqual(ext_ticket.category, "Network & Connectivity")
        self.assertEqual(ext_ticket.subcategory, "Corporate VPN")
        self.assertEqual(ext_ticket.assignment_group_id, self.grp_vpn_a.id)

        # Incident Filters & Reports reflect the unified renamed category name
        self.current_user = self.admin_a
        inc_filter_resp = self.client.get(f"/api/v1/incidents?category_id={orig_cat_id}")
        self.assertEqual(inc_filter_resp.status_code, 200)
        self.assertGreaterEqual(inc_filter_resp.json()["total_count"], 3)

        meta_resp = self.client.get("/api/v1/reports/meta")
        self.assertEqual(meta_resp.status_code, 200)
        self.assertIn("Network & Connectivity", meta_resp.json()["categories"])
        self.assertNotIn("Network", meta_resp.json()["categories"])

        rep_resp = self.client.get("/api/v1/reports/tab-data?tab=categories")
        self.assertEqual(rep_resp.status_code, 200, rep_resp.text)
        rows = rep_resp.json()["table"]
        self.assertTrue(any(row["category"] == "Network & Connectivity" and row["total_incidents"] >= 3 for row in rows))
        self.assertFalse(any(row["category"] == "Network" for row in rows))

        sum_resp = self.client.get("/api/v1/reports/summary?category=Network+%26+Connectivity")
        self.assertEqual(sum_resp.status_code, 200, sum_resp.text)
        self.assertGreaterEqual(sum_resp.json()["total_tickets"], 3)

    def test_prevent_delete_referenced_category_and_support_deactivation_and_isolation(self):
        # Reference cat_a via incident and routing rule
        self.client.post(
            "/api/v1/routing-rules",
            json={
                "rule_name": "Ref Rule",
                "category_id": str(self.cat_a.id),
                "category_name": "Network",
                "target_assignment_group_id": str(self.grp_net_a.id),
                "target_assignment_group_name": self.grp_net_a.name,
            },
        )
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            incident_service.create_incident(
                self.db,
                IncidentCreate(
                    title="Prevent Delete Ticket",
                    description="Ticket referencing category",
                    category="Network",
                    subcategory="VPN",
                    priority="P3 - Moderate",
                ),
                user_id=self.admin_a.id,
            )

        # Attempt permanent delete on referenced category & subcategory -> blocked (400)
        del_cat = self.client.delete(f"/api/v1/categories/{self.cat_a.id}")
        self.assertEqual(del_cat.status_code, 400, del_cat.text)

        del_sub = self.client.delete(f"/api/v1/categories/subcategories/{self.sub_a_vpn.id}")
        self.assertEqual(del_sub.status_code, 400, del_sub.text)

        # Unreferenced category deletes cleanly
        del_unused = self.client.delete(f"/api/v1/categories/{self.cat_unused.id}")
        self.assertEqual(del_unused.status_code, 200, del_unused.text)

        # Deactivating category while active incidents exist is blocked (400)
        deact_blocked = self.client.patch(f"/api/v1/categories/{self.cat_a.id}/status", json={"is_active": False})
        self.assertEqual(deact_blocked.status_code, 400, deact_blocked.text)
        self.assertIn("active incident", deact_blocked.json()["message"].lower())

        # Once active incidents for the category are resolved/closed, deactivation succeeds (permanent delete stays blocked)
        for t_active in self.db.query(Ticket).filter(Ticket.category_id == self.cat_a.id).all():
            t_active.status = "Closed"
        self.db.commit()

        deact_resp = self.client.patch(f"/api/v1/categories/{self.cat_a.id}/status", json={"is_active": False})
        self.assertEqual(deact_resp.status_code, 200, deact_resp.text)
        self.assertFalse(deact_resp.json()["is_active"])

        active_list = self.client.get("/api/v1/categories?include_inactive=false").json()
        self.assertFalse(any(c["id"] == str(self.cat_a.id) for c in active_list))

        admin_list = self.client.get("/api/v1/categories?include_inactive=true").json()
        self.assertTrue(any(c["id"] == str(self.cat_a.id) and c["is_active"] is False for c in admin_list))

        # Cross-tenant isolation: Admin B cannot rename or delete Customer A's category
        self.current_user = self.admin_b
        cross_rename = self.client.put(f"/api/v1/categories/{self.cat_a.id}", json={"name": "Hijacked"})
        self.assertEqual(cross_rename.status_code, 404)
        cross_del = self.client.delete(f"/api/v1/categories/{self.cat_a.id}")
        self.assertEqual(cross_del.status_code, 404)


if __name__ == "__main__":
    unittest.main()
