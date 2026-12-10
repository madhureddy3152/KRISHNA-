import json
import unittest
import uuid
from datetime import datetime, timedelta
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
from app.modules.incident.api import router as incident_router
from app.modules.incident.schemas import IncidentCreate
from app.modules.incident.service import incident_service
from app.modules.integration.api import router as integration_router
from app.modules.integration.models import Integration, IntegrationCredential
from app.modules.integration.security import generate_api_key
from app.modules.routing_engine.api import router as routing_router
from app.services.notification_engine import NotificationEvent


class TestCategoryAutoRouting(unittest.TestCase):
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

        self.msp_1_id = uuid.uuid4()
        self.msp_2_id = uuid.uuid4()
        self.cust_a_id = uuid.uuid4()
        self.cust_b_id = uuid.uuid4()

        self.msp_1 = MSP(id=self.msp_1_id, name="Primary MSP", code="MSP1", domain="msp1.local", is_active=True)
        self.msp_2 = MSP(id=self.msp_2_id, name="Other MSP", code="MSP2", domain="msp2.local", is_active=True)
        self.db.add_all([self.msp_1, self.msp_2])

        self.cust_a = Customer(
            id=self.cust_a_id,
            name="Acme Corp",
            code="ACME",
            msp_id=self.msp_1_id,
            sla_contract="Gold",
            support_team_available=True,
            is_active=True,
        )
        self.cust_b = Customer(
            id=self.cust_b_id,
            name="Beta Corp",
            code="BETA",
            msp_id=self.msp_1_id,
            sla_contract="Gold",
            support_team_available=True,
            is_active=True,
        )
        self.db.add_all([self.cust_a, self.cust_b])
        self.db.add(
            AdminSystemConfig(
                id=uuid.uuid4(),
                msp_id=self.msp_1_id,
                support_team_available=True,
                internal_sla_tier="None",
            )
        )

        # SLA policies for Customer A (same across categories — category change must not alter SLAs)
        self.sla_p3 = SLA(
            id=uuid.uuid4(),
            name="Gold - P3",
            tier_name="Gold",
            priority="P3 - Moderate",
            response_time_minutes=60,
            resolution_time_minutes=480,
            customer_id=self.cust_a_id,
            msp_id=self.msp_1_id,
            business_hours_mode="24x7",
        )
        self.sla_p4 = SLA(
            id=uuid.uuid4(),
            name="Gold - P4",
            tier_name="Gold",
            priority="P4 - Low",
            response_time_minutes=120,
            resolution_time_minutes=1440,
            customer_id=self.cust_a_id,
            msp_id=self.msp_1_id,
            business_hours_mode="24x7",
        )
        self.db.add_all([self.sla_p3, self.sla_p4])

        # Assignment Groups (Manual Claim so initial routing lands cleanly in target group Available Queue)
        self.grp_network = AssignmentGroup(
            id=uuid.uuid4(),
            name="Network Support",
            owner_type="CUSTOMER",
            customer_id=self.cust_a_id,
            msp_id=self.msp_1_id,
            assignment_method="Manual Claim",
            is_active=True,
        )
        self.grp_vpn = AssignmentGroup(
            id=uuid.uuid4(),
            name="VPN Specialists",
            owner_type="CUSTOMER",
            customer_id=self.cust_a_id,
            msp_id=self.msp_1_id,
            assignment_method="Manual Claim",
            is_active=True,
        )
        self.grp_db = AssignmentGroup(
            id=uuid.uuid4(),
            name="Database Support",
            owner_type="CUSTOMER",
            customer_id=self.cust_a_id,
            msp_id=self.msp_1_id,
            assignment_method="Manual Claim",
            is_active=True,
        )
        self.grp_beta = AssignmentGroup(
            id=uuid.uuid4(),
            name="Beta Security Team",
            owner_type="CUSTOMER",
            customer_id=self.cust_b_id,
            msp_id=self.msp_1_id,
            assignment_method="Manual Claim",
            is_active=True,
        )
        self.grp_msp2 = AssignmentGroup(
            id=uuid.uuid4(),
            name="MSP2 Cloud Ops",
            owner_type="MSP",
            customer_id=None,
            msp_id=self.msp_2_id,
            assignment_method="Manual Claim",
            is_active=True,
        )
        self.db.add_all([self.grp_network, self.grp_vpn, self.grp_db, self.grp_beta, self.grp_msp2])

        # Users
        self.cust_admin_a = User(
            id=uuid.uuid4(),
            email="admin@acme.test",
            full_name="Acme Admin",
            hashed_password="x",
            role="customer_admin",
            customer_id=self.cust_a_id,
            msp_id=self.msp_1_id,
            is_active=True,
        )
        self.agent_a = User(
            id=uuid.uuid4(),
            email="agent@acme.test",
            full_name="Acme Agent",
            hashed_password="x",
            role="agent",
            customer_id=self.cust_a_id,
            msp_id=self.msp_1_id,
            assignment_group_id=self.grp_network.id,
            is_active=True,
        )
        self.requester_a = User(
            id=uuid.uuid4(),
            email="req@acme.test",
            full_name="Acme User",
            hashed_password="x",
            role="user",
            customer_id=self.cust_a_id,
            msp_id=self.msp_1_id,
            is_active=True,
        )
        self.db.add_all([self.cust_admin_a, self.agent_a, self.requester_a])
        self.db.add(GroupMember(id=uuid.uuid4(), group_id=self.grp_network.id, user_id=self.agent_a.id))
        self.db.add(GroupMember(id=uuid.uuid4(), group_id=self.grp_vpn.id, user_id=self.agent_a.id))

        # Integration & API key for Customer A
        self.raw_key_a, key_prefix, key_hash = generate_api_key()
        self.integration_a = Integration(
            id=uuid.uuid4(),
            name="SolarWinds Monitoring",
            source_name="SolarWinds",
            integration_type="monitoring",
            status="active",
            scopes=["incidents:read", "incidents:create", "incidents:update"],
            customer_id=self.cust_a_id,
            msp_id=self.msp_1_id,
        )
        self.cred_a = IntegrationCredential(
            id=uuid.uuid4(),
            integration_id=self.integration_a.id,
            name="SolarWinds Key",
            key_prefix=key_prefix,
            hashed_secret=key_hash,
            scopes=["incidents:read", "incidents:create", "incidents:update"],
            is_revoked=False,
            customer_id=self.cust_a_id,
            msp_id=self.msp_1_id,
        )
        self.db.add_all([self.integration_a, self.cred_a])

        # Active Categories & SubCategories for Customer A (plus cross-tenant test categories)
        for cat_name, sub_names, c_id, m_id in [
            ("Network", ["VPN", "Switch", "LAN"], self.cust_a_id, self.msp_1_id),
            ("Database", ["Postgres", "Oracle"], self.cust_a_id, self.msp_1_id),
            ("Facilities", ["AC"], self.cust_a_id, self.msp_1_id),
            ("Security", ["Access"], self.cust_a_id, self.msp_1_id),
            ("Hardware", ["Laptop"], self.cust_a_id, self.msp_1_id),
            ("Security", ["Access"], self.cust_b_id, self.msp_1_id),
            ("Hardware", ["Laptop"], None, self.msp_2_id),
        ]:
            cat_obj = Category(
                id=uuid.uuid4(),
                name=cat_name,
                customer_id=c_id,
                msp_id=m_id,
                is_active=True,
            )
            self.db.add(cat_obj)
            self.db.flush()
            for s_name in sub_names:
                self.db.add(
                    SubCategory(
                        id=uuid.uuid4(),
                        category_id=cat_obj.id,
                        name=s_name,
                        customer_id=c_id,
                        msp_id=m_id,
                        is_active=True,
                    )
                )
        self.db.commit()

        self._seq = 0
        def _fake_ticket_number(db, msp_id=None, ticket_type="incident"):
            self._seq += 1
            return f"INC{self._seq:06d}"

        p_num = patch.object(incident_service, "_generate_ticket_number", side_effect=_fake_ticket_number)
        p_num.start()
        self.addCleanup(p_num.stop)

        # Configure Routing Rules via API (Customer Admin A)
        self.current_test_user = self.cust_admin_a
        self.app = FastAPI()
        self.app.include_router(incident_router, prefix="/api/v1/incidents")
        self.app.include_router(routing_router, prefix="/api/v1/routing-rules")
        self.app.include_router(integration_router, prefix="/api/v1/integrations")

        def override_get_db():
            try:
                yield self.db
            finally:
                pass

        self.app.dependency_overrides[get_db] = override_get_db
        self.app.dependency_overrides[get_current_active_user] = lambda: self.current_test_user
        self.app.dependency_overrides[get_current_user_optional] = lambda: self.current_test_user
        self.client = TestClient(self.app)

        # Create rules:
        # 1) Network + * -> Network Support
        r1 = self.client.post(
            "/api/v1/routing-rules",
            json={
                "rule_name": "Network General Rule",
                "incident_source": "*",
                "category_name": "Network",
                "subcategory_name": "*",
                "target_assignment_group_id": str(self.grp_network.id),
                "target_assignment_group_name": self.grp_network.name,
                "enable_auto_assignment": True,
            },
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        # 2) Network + VPN -> VPN Specialists (more specific Category + Subcategory rule)
        r2 = self.client.post(
            "/api/v1/routing-rules",
            json={
                "rule_name": "Network VPN Specific Rule",
                "incident_source": "*",
                "category_name": "Network",
                "subcategory_name": "VPN",
                "target_assignment_group_id": str(self.grp_vpn.id),
                "target_assignment_group_name": self.grp_vpn.name,
                "enable_auto_assignment": True,
            },
        )
        self.assertEqual(r2.status_code, 200, r2.text)
        # 3) Database + * -> Database Support
        r3 = self.client.post(
            "/api/v1/routing-rules",
            json={
                "rule_name": "Database Rule",
                "incident_source": "*",
                "category_name": "Database",
                "subcategory_name": "*",
                "target_assignment_group_id": str(self.grp_db.id),
                "target_assignment_group_name": self.grp_db.name,
                "enable_auto_assignment": True,
            },
        )
        self.assertEqual(r3.status_code, 200, r3.text)

        # Cross-tenant rules that must NEVER leak into Customer A
        self.db.add_all([
            AssignmentRoutingRule(
                id=uuid.uuid4(),
                rule_name="Beta Security Rule",
                priority_order=1,
                is_active=True,
                owner_type="CUSTOMER",
                module_type="incident",
                incident_source="*",
                category_name="Security",
                subcategory_name="*",
                customer_id=self.cust_b_id,
                msp_id=self.msp_1_id,
                target_assignment_group_id=self.grp_beta.id,
                target_assignment_group_name=self.grp_beta.name,
            ),
            AssignmentRoutingRule(
                id=uuid.uuid4(),
                rule_name="MSP2 Hardware Rule",
                priority_order=1,
                is_active=True,
                owner_type="MSP",
                module_type="incident",
                incident_source="*",
                category_name="Hardware",
                subcategory_name="*",
                customer_id=None,
                msp_id=self.msp_2_id,
                target_assignment_group_id=self.grp_msp2.id,
                target_assignment_group_name=self.grp_msp2.name,
            ),
        ])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_initial_category_and_subcategory_routing_on_creation(self):
        """Incident creation applies matching Category + Subcategory rule automatically."""
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            t_vpn = incident_service.create_incident(
                self.db,
                IncidentCreate(
                    title="VPN tunnel down",
                    description="Cannot connect to corporate VPN",
                    category="Network",
                    subcategory="VPN",
                    priority="P3 - Moderate",
                ),
                user_id=self.requester_a.id,
            )
            t_net = incident_service.create_incident(
                self.db,
                IncidentCreate(
                    title="Switch port issue",
                    description="Office switch drop",
                    category="Network",
                    subcategory="Switch",
                    priority="P3 - Moderate",
                ),
                user_id=self.requester_a.id,
            )

        self.assertEqual(t_vpn.assignment_group_id, self.grp_vpn.id)
        self.assertEqual(t_vpn.assigned_group, "VPN Specialists")
        self.assertIsNone(t_vpn.assigned_to_id)
        self.assertEqual(t_vpn.status, "New")

        self.assertEqual(t_net.assignment_group_id, self.grp_network.id)
        self.assertEqual(t_net.assigned_group, "Network Support")

    def test_unassigned_available_queue_category_change_auto_reroutes_without_changing_sla(self):
        """Available Queue incident auto-updates assignment group on category change, preserves SLAs, logs & notifies."""
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            ticket = incident_service.create_incident(
                self.db,
                IncidentCreate(
                    title="Latency alert",
                    description="Initial network category",
                    category="Network",
                    subcategory="LAN",
                    priority="P3 - Moderate",
                ),
                user_id=self.requester_a.id,
            )
        self.assertEqual(ticket.assignment_group_id, self.grp_network.id)
        orig_resp_due = ticket.response_sla_due
        orig_res_due = ticket.resolution_sla_due
        orig_sla_id = ticket.sla_id

        self.current_test_user = self.agent_a
        with patch("app.services.notification_engine.notification_engine.dispatch_event") as mock_notify:
            resp = self.client.put(
                f"/api/v1/incidents/{ticket.id}",
                json={"category": "Database", "subcategory": "Postgres"},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()

        self.db.refresh(ticket)
        self.assertEqual(ticket.category, "Database")
        self.assertEqual(ticket.assignment_group_id, self.grp_db.id)
        self.assertEqual(ticket.assigned_group, "Database Support")
        self.assertIsNone(ticket.assigned_to_id)
        self.assertEqual(ticket.status, "New")
        self.assertIsNone(body.get("routing_suggestion"))

        # Rule 12: SLAs must not change on category change
        self.assertEqual(ticket.response_sla_due, orig_resp_due)
        self.assertEqual(ticket.resolution_sla_due, orig_res_due)
        self.assertEqual(ticket.sla_id, orig_sla_id)

        # Rule 10 & 11: Audit + timeline recorded and reassignment notification fired
        audit = self.db.query(AuditLog).filter(
            AuditLog.entity_id == ticket.id,
            AuditLog.action == "INCIDENT_CATEGORY_ROUTED",
        ).one()
        details = json.loads(audit.details)
        self.assertEqual(details["old_category"], "Network")
        self.assertEqual(details["new_category"], "Database")
        self.assertEqual(details["new_group_name"], "Database Support")
        self.assertTrue(any(
            call.args[1] == NotificationEvent.INCIDENT_GROUP_TRANSFERRED
            for call in mock_notify.call_args_list
        ))

    def test_assigned_incident_requires_confirmation_then_reassign_and_keep_flows(self):
        """Assigned incident suggests new group without silent reassignment; confirm clears assignee & moves to Available Queue; keep retains assignment."""
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            ticket = incident_service.create_incident(
                self.db,
                IncidentCreate(
                    title="Assigned ticket",
                    description="Handled by agent",
                    category="Network",
                    subcategory="LAN",
                    priority="P3 - Moderate",
                ),
                user_id=self.requester_a.id,
            )
        # Agent claims ticket -> assigned & In Progress
        ticket.assigned_to_id = self.agent_a.id
        ticket.accepted_at = datetime.utcnow()
        ticket.status = "In Progress"
        self.db.commit()
        orig_resp_due = ticket.response_sla_due
        orig_res_due = ticket.resolution_sla_due

        self.current_test_user = self.agent_a
        # 1) Change category to Database -> must NOT silently reassign
        with patch("app.services.notification_engine.notification_engine.dispatch_event") as mock_notify, \
             patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"):
            r_update = self.client.put(
                f"/api/v1/incidents/{ticket.id}",
                json={"category": "Database", "subcategory": "Postgres"},
            )
        self.assertEqual(r_update.status_code, 200, r_update.text)
        data = r_update.json()
        self.assertEqual(data["assignment_group_id"], str(self.grp_network.id))
        self.assertEqual(data["assigned_to_id"], str(self.agent_a.id))
        self.assertEqual(data["status"], "In Progress")
        self.assertIsNotNone(data["routing_suggestion"])
        self.assertEqual(data["routing_suggestion"]["suggested_group_id"], str(self.grp_db.id))
        self.assertTrue(data["routing_suggestion"]["requires_confirmation"])
        self.assertFalse(mock_notify.called)

        # 2a) Keep current assignment
        with patch("app.services.notification_engine.notification_engine.dispatch_event") as mock_notify_keep:
            r_keep = self.client.post(
                f"/api/v1/incidents/{ticket.id}/confirm-routing",
                json={"confirm_reassignment": False, "notes": "Agent resolving directly"},
            )
        self.assertEqual(r_keep.status_code, 200, r_keep.text)
        keep_data = r_keep.json()
        self.assertEqual(keep_data["assignment_group_id"], str(self.grp_network.id))
        self.assertEqual(keep_data["assigned_to_id"], str(self.agent_a.id))
        self.assertIsNone(keep_data.get("routing_suggestion"))
        self.assertFalse(mock_notify_keep.called)

        # 2b) Change subcategory to VPN -> prompts again -> agent confirms reassignment
        with patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"):
            r_sub = self.client.put(
                f"/api/v1/incidents/{ticket.id}",
                json={"category": "Network", "subcategory": "VPN"},
            )
        self.assertEqual(r_sub.status_code, 200, r_sub.text)
        self.assertEqual(r_sub.json()["routing_suggestion"]["suggested_group_id"], str(self.grp_vpn.id))

        with patch("app.services.notification_engine.notification_engine.dispatch_event") as mock_notify_conf:
            r_confirm = self.client.post(
                f"/api/v1/incidents/{ticket.id}/confirm-routing",
                json={"confirm_reassignment": True},
            )
        self.assertEqual(r_confirm.status_code, 200, r_confirm.text)
        conf_data = r_confirm.json()

        self.db.refresh(ticket)
        self.assertEqual(ticket.assignment_group_id, self.grp_vpn.id)
        self.assertEqual(ticket.assigned_group, "VPN Specialists")
        self.assertIsNone(ticket.assigned_to_id)
        self.assertIsNone(ticket.accepted_at)
        self.assertEqual(ticket.status, "New")  # Moved to new group's Available Queue
        self.assertIsNone(conf_data.get("routing_suggestion"))
        self.assertEqual(ticket.response_sla_due, orig_resp_due)
        self.assertEqual(ticket.resolution_sla_due, orig_res_due)
        self.assertTrue(any(
            call.args[1] == NotificationEvent.INCIDENT_GROUP_TRANSFERRED
            for call in mock_notify_conf.call_args_list
        ))

    def test_in_progress_unassigned_or_no_matching_rule_preserves_assignment(self):
        """In Progress tickets require confirmation even if unassigned; unmatched category preserves assignment."""
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            ticket = incident_service.create_incident(
                self.db,
                IncidentCreate(
                    title="In progress check",
                    description="Testing in-progress & no-match",
                    category="Network",
                    subcategory="LAN",
                    priority="P3 - Moderate",
                ),
                user_id=self.requester_a.id,
            )
        ticket.status = "In Progress"
        self.db.commit()

        self.current_test_user = self.agent_a
        # Matching rule while In Progress -> prompt, no silent reassign
        with patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"):
            r1 = self.client.put(f"/api/v1/incidents/{ticket.id}", json={"category": "Database", "subcategory": "Postgres"})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["assignment_group_id"], str(self.grp_network.id))
        self.assertEqual(r1.json()["routing_suggestion"]["suggested_group_id"], str(self.grp_db.id))

        # No matching rule ("Facilities" / "AC") -> preserves Network Support & clears stale suggestion
        with patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"), \
             patch("app.services.notification_engine.notification_engine.dispatch_event") as mock_notify:
            r2 = self.client.put(f"/api/v1/incidents/{ticket.id}", json={"category": "Facilities", "subcategory": "AC"})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["assignment_group_id"], str(self.grp_network.id))
        self.assertIsNone(r2.json().get("routing_suggestion"))
        self.assertFalse(mock_notify.called)

    def test_external_integration_incidents_and_tenant_isolation(self):
        """External integration incidents apply category routing on create & update, preserve source/integration metadata, and never cross tenant boundaries."""
        self.current_test_user = None
        # 1) Create via Integration ingest endpoint -> matches Network+VPN -> VPN Specialists
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            ingest_resp = self.client.post(
                f"/api/v1/integrations/{self.integration_a.id}/events",
                json={
                    "title": "VPN Concentrator Down",
                    "description": "External alert from SolarWinds",
                    "category": "Network",
                    "subcategory": "VPN",
                    "priority": "P3 - Moderate",
                    "external_event_id": "SW-EVT-1001",
                },
                headers={"X-API-Key": self.raw_key_a},
            )
        self.assertEqual(ingest_resp.status_code, 200, ingest_resp.text)
        ext_ticket_id = ingest_resp.json()["incident_id"]
        ext_ticket = self.db.query(Ticket).filter(Ticket.id == uuid.UUID(ext_ticket_id)).one()
        self.assertEqual(ext_ticket.assignment_group_id, self.grp_vpn.id)
        self.assertEqual(ext_ticket.source, "SolarWinds")
        self.assertEqual(ext_ticket.integration_id, self.integration_a.id)
        orig_resp_due = ext_ticket.response_sla_due

        # 2) External PATCH changing category to Database on Available Queue ticket -> auto-routes to Database Support, preserves source/integration & SLAs
        with patch("app.services.notification_engine.notification_engine.dispatch_event") as mock_ext_notify:
            patch_resp = self.client.patch(
                f"/api/v1/incidents/{ext_ticket.ticket_number}",
                json={"category": "Database", "subcategory": "Oracle"},
                headers={"X-API-Key": self.raw_key_a},
            )
        self.assertEqual(patch_resp.status_code, 200, patch_resp.text)
        pdata = patch_resp.json()
        self.assertEqual(pdata["assignment_group_id"], str(self.grp_db.id))
        self.assertEqual(pdata["assigned_group"], "Database Support")
        self.assertEqual(pdata["source"], "SolarWinds")
        self.assertEqual(pdata["integration_id"], str(self.integration_a.id))
        self.db.refresh(ext_ticket)
        self.assertEqual(ext_ticket.response_sla_due, orig_resp_due)
        self.assertTrue(any(
            call.args[1] == NotificationEvent.INCIDENT_GROUP_TRANSFERRED
            for call in mock_ext_notify.call_args_list
        ))

        # 3) Tenant isolation: Customer B ("Security") & MSP2 ("Hardware") rules must NEVER match Customer A
        with patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"):
            r_iso1 = self.client.patch(
                f"/api/v1/incidents/{ext_ticket.ticket_number}",
                json={"category": "Security", "subcategory": "Access"},
                headers={"X-API-Key": self.raw_key_a},
            )
            self.assertEqual(r_iso1.status_code, 200)
            self.assertEqual(r_iso1.json()["assignment_group_id"], str(self.grp_db.id))  # Preserved, never routed to Beta Security

            r_iso2 = self.client.patch(
                f"/api/v1/incidents/{ext_ticket.ticket_number}",
                json={"category": "Hardware", "subcategory": "Laptop"},
                headers={"X-API-Key": self.raw_key_a},
            )
            self.assertEqual(r_iso2.status_code, 200)
            self.assertEqual(r_iso2.json()["assignment_group_id"], str(self.grp_db.id))  # Preserved, never routed to MSP2

        # 4) Confirm-routing also rejects cross-tenant/cross-customer group IDs
        self.current_test_user = self.agent_a
        r_forged = self.client.post(
            f"/api/v1/incidents/{ext_ticket.id}/confirm-routing",
            json={"confirm_reassignment": True, "target_assignment_group_id": str(self.grp_beta.id)},
        )
        self.assertEqual(r_forged.status_code, 403)
        r_forged_msp = self.client.post(
            f"/api/v1/incidents/{ext_ticket.id}/confirm-routing",
            json={"confirm_reassignment": True, "target_assignment_group_id": str(self.grp_msp2.id)},
        )
        self.assertEqual(r_forged_msp.status_code, 403)


if __name__ == "__main__":
    unittest.main()
