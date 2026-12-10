import json
import unittest
import uuid
import hashlib
from datetime import datetime, timedelta
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import os as _os
import sys as _sys

_BACKEND_DIR = _os.path.abspath(_os.path.join(_os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in _sys.path:
    _sys.path.insert(0, _BACKEND_DIR)
import tests._bootstrap  # noqa: E402, F401

import app.db.base  # noqa: F401
from app.db.base_class import Base
from app.api.deps import get_db, get_current_active_user, get_current_user_optional
from app.models.admin_config import AdminSystemConfig
from app.models.assignment_group import AssignmentGroup, GroupMember
from app.models.audit_log import AuditLog
from app.models.customer import Customer
from app.models.msp import MSP
from app.models.sla import SLA
from app.models.ticket import Ticket
from app.models.ticket_timeline import TicketTimeline
from app.models.user import User
from app.modules.integration.models import Integration, IntegrationCredential
from app.modules.integration.security import generate_api_key
from app.modules.incident.api import _calculate_ticket_slas, router as incident_router
from app.modules.incident.schemas import IncidentUpdate
from app.modules.incident.service import incident_service
from app.services.sla_calculator import calculate_sla_due_date


class TestPrioritySLARecalculation(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            echo=False,
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.SessionLocal()

        self.msp_id = uuid.uuid4()
        self.cust_a_id = uuid.uuid4()
        self.cust_b_id = uuid.uuid4()

        self.msp = MSP(
            id=self.msp_id,
            name="Primary MSP",
            code="MSP-TEST",
            domain="msp-test.local",
            is_active=True,
        )
        self.db.add(self.msp)

        self.cust_a = Customer(
            id=self.cust_a_id,
            name="Customer Alpha",
            code="ALPHA",
            msp_id=self.msp_id,
            sla_contract="Gold",
            is_active=True,
        )
        self.cust_b = Customer(
            id=self.cust_b_id,
            name="Customer Beta",
            code="BETA",
            msp_id=self.msp_id,
            sla_contract="Gold",
            is_active=True,
        )
        self.db.add_all([self.cust_a, self.cust_b])

        self.db.add(
            AdminSystemConfig(
                id=uuid.uuid4(),
                msp_id=self.msp_id,
                customer_id=None,
                internal_sla_tier="None",
                reopen_sla_policy="continue",
            )
        )

        # Customer A SLA Policies (24x7)
        self.sla_a_p1 = SLA(
            id=uuid.uuid4(),
            name="Gold - P1",
            tier_name="Gold",
            priority="P1 - Critical",
            response_time_minutes=15,
            resolution_time_minutes=120,
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            business_hours_mode="24x7",
        )
        self.sla_a_p2 = SLA(
            id=uuid.uuid4(),
            name="Gold - P2",
            tier_name="Gold",
            priority="P2 - High",
            response_time_minutes=30,
            resolution_time_minutes=240,
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            business_hours_mode="24x7",
        )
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
        self.sla_a_p4 = SLA(
            id=uuid.uuid4(),
            name="Gold - P4",
            tier_name="Gold",
            priority="P4 - Low",
            response_time_minutes=120,
            resolution_time_minutes=1440,
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            business_hours_mode="24x7",
        )
        self.db.add_all([self.sla_a_p1, self.sla_a_p2, self.sla_a_p3, self.sla_a_p4])

        # Customer A Assignment Group & Users
        self.group_a = AssignmentGroup(
            id=uuid.uuid4(),
            name="Alpha Service Desk",
            owner_type="CUSTOMER",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.group_b = AssignmentGroup(
            id=uuid.uuid4(),
            name="Beta Service Desk",
            owner_type="CUSTOMER",
            customer_id=self.cust_b_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.db.add_all([self.group_a, self.group_b])

        self.agent_a = User(
            id=uuid.uuid4(),
            email="agent.a@alpha.test",
            full_name="Agent Alpha",
            hashed_password="x",
            role="agent",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            assignment_group_id=self.group_a.id,
            is_active=True,
        )
        self.agent_b = User(
            id=uuid.uuid4(),
            email="agent.b@beta.test",
            full_name="Agent Beta",
            hashed_password="x",
            role="agent",
            customer_id=self.cust_b_id,
            msp_id=self.msp_id,
            assignment_group_id=self.group_b.id,
            is_active=True,
        )
        self.requester_a = User(
            id=uuid.uuid4(),
            email="user.a@alpha.test",
            full_name="Requester Alpha",
            hashed_password="x",
            role="user",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.db.add_all([self.agent_a, self.agent_b, self.requester_a])
        self.db.add(GroupMember(id=uuid.uuid4(), group_id=self.group_a.id, user_id=self.agent_a.id))
        self.db.add(GroupMember(id=uuid.uuid4(), group_id=self.group_b.id, user_id=self.agent_b.id))

        # External Integration + API Key for Customer A and Customer B
        self.raw_key_a, prefix_a, hash_a = generate_api_key()
        self.integration_a = Integration(
            id=uuid.uuid4(),
            name="Alpha Monitoring",
            integration_type="monitoring",
            status="active",
            scopes=["incidents:read", "incidents:create", "incidents:update"],
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
        )
        self.cred_a = IntegrationCredential(
            id=uuid.uuid4(),
            integration_id=self.integration_a.id,
            name="Alpha Token",
            key_prefix=prefix_a,
            hashed_secret=hash_a,
            scopes=["incidents:read", "incidents:create", "incidents:update"],
            is_revoked=False,
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
        )

        self.raw_key_b, prefix_b, hash_b = generate_api_key()
        self.integration_b = Integration(
            id=uuid.uuid4(),
            name="Beta Monitoring",
            integration_type="monitoring",
            status="active",
            scopes=["incidents:read", "incidents:create", "incidents:update"],
            customer_id=self.cust_b_id,
            msp_id=self.msp_id,
        )
        self.cred_b = IntegrationCredential(
            id=uuid.uuid4(),
            integration_id=self.integration_b.id,
            name="Beta Token",
            key_prefix=prefix_b,
            hashed_secret=hash_b,
            scopes=["incidents:read", "incidents:create", "incidents:update"],
            is_revoked=False,
            customer_id=self.cust_b_id,
            msp_id=self.msp_id,
        )
        self.db.add_all([self.integration_a, self.cred_a, self.integration_b, self.cred_b])
        self.db.commit()

        # FastAPI TestClient wired to our in-memory DB
        self.current_test_user = self.agent_a
        self.app = FastAPI()
        self.app.include_router(incident_router, prefix="/api/v1/incidents")

        def override_get_db():
            try:
                yield self.db
            finally:
                pass

        def override_active_user():
            return self.current_test_user

        def override_optional_user():
            return self.current_test_user

        self.app.dependency_overrides[get_db] = override_get_db
        self.app.dependency_overrides[get_current_active_user] = override_active_user
        self.app.dependency_overrides[get_current_user_optional] = override_optional_user
        self.client = TestClient(self.app)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _create_ticket(
        self,
        priority="P4 - Low",
        sla=None,
        created_offset_minutes=5,
        status="New",
        assigned_to_id=None,
        accepted_at=None,
        acknowledged_at=None,
        resolved_at=None,
        resolved_by=None,
        response_breached=False,
        resolution_breached=False,
        sla_breached_at=None,
        customer_id=None,
        integration_id=None,
    ):
        sla = sla or self.sla_a_p4
        cust_id = customer_id or self.cust_a_id
        created_at = datetime.utcnow() - timedelta(minutes=created_offset_minutes)
        resp_due = calculate_sla_due_date(created_at, sla.response_time_minutes, business_hours_mode="24x7")
        res_due = calculate_sla_due_date(created_at, sla.resolution_time_minutes, business_hours_mode="24x7")
        t = Ticket(
            id=uuid.uuid4(),
            ticket_number=f"INC-{str(uuid.uuid4())[:6].upper()}",
            title="Database latency spike",
            description="High query latency",
            ticket_type="Incident",
            category="Database",
            priority=priority,
            status=status,
            requester_id=self.requester_a.id,
            customer_id=cust_id,
            msp_id=self.msp_id,
            assignment_group_id=self.group_a.id if cust_id == self.cust_a_id else self.group_b.id,
            assigned_group="Alpha Service Desk" if cust_id == self.cust_a_id else "Beta Service Desk",
            assigned_to_id=assigned_to_id,
            accepted_at=accepted_at,
            acknowledged_at=acknowledged_at,
            resolved_at=resolved_at,
            resolved_by=resolved_by,
            sla_id=sla.id,
            created_at=created_at,
            response_sla_start=created_at,
            resolution_sla_start=created_at,
            response_sla_due=resp_due,
            resolution_sla_due=res_due,
            sla_due_at=res_due,
            response_breached=response_breached,
            resolution_breached=resolution_breached,
            sla_breached_at=sla_breached_at,
            integration_id=integration_id,
        )
        self.db.add(t)
        self.db.commit()
        self.db.refresh(t)
        return t

    def test_p4_to_p1_by_agent_no_manager_approval_and_breach(self):
        """Agent changes P4 -> P1 directly; deadlines recalculate from created_at and mark breach if passed."""
        # Created 30m ago as P4 (120m resp, 1440m res -> not breached)
        ticket = self._create_ticket(priority="P4 - Low", sla=self.sla_a_p4, created_offset_minutes=30, status="New")
        orig_created = ticket.created_at
        old_resp_due = ticket.response_sla_due
        old_res_due = ticket.resolution_sla_due

        self.current_test_user = self.agent_a  # Non-manager agent
        with patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"):
            resp = self.client.put(f"/api/v1/incidents/{ticket.id}", json={"priority": "P1 - Critical"})
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()

        self.db.refresh(ticket)
        self.assertEqual(ticket.priority, "P1 - Critical")
        self.assertEqual(ticket.created_at, orig_created)
        self.assertEqual(ticket.response_sla_start, orig_created)
        self.assertEqual(ticket.resolution_sla_start, orig_created)
        self.assertEqual(ticket.sla_id, self.sla_a_p1.id)
        # Recalculated from original created_at: created_at + 15m and created_at + 120m
        self.assertEqual(ticket.response_sla_due, orig_created + timedelta(minutes=15))
        self.assertEqual(ticket.resolution_sla_due, orig_created + timedelta(minutes=120))
        # P1 response deadline (created_at + 15m) is 15m in the past -> must mark response_breached=True
        self.assertTrue(ticket.response_breached)
        self.assertFalse(ticket.resolution_breached)
        self.assertIsNotNone(ticket.sla_breached_at)
        self.assertEqual(data["response_sla"]["status"], "breached")

        # Verify Timeline + Audit Log recorded old/new priority, agent ID, timestamp, old/new SLAs
        tl = self.db.query(TicketTimeline).filter(
            TicketTimeline.ticket_id == ticket.id,
            TicketTimeline.action_type == "PRIORITY_CHANGED",
        ).one()
        self.assertIn("P4 - Low", tl.description)
        self.assertIn("P1 - Critical", tl.description)
        self.assertIn(str(self.agent_a.id), tl.description)

        audit = self.db.query(AuditLog).filter(
            AuditLog.entity_id == ticket.id,
            AuditLog.action == "INCIDENT_PRIORITY_CHANGED",
        ).one()
        details = json.loads(audit.details)
        self.assertEqual(details["old_priority"], "P4 - Low")
        self.assertEqual(details["new_priority"], "P1 - Critical")
        self.assertEqual(details["agent_id"], str(self.agent_a.id))
        self.assertTrue(details["previous_response_sla_due"].startswith(old_resp_due.isoformat()))
        self.assertTrue(details["new_response_sla_due"].startswith(ticket.response_sla_due.isoformat()))
        self.assertTrue(details["previous_resolution_sla_due"].startswith(old_res_due.isoformat()))
        self.assertTrue(details["new_resolution_sla_due"].startswith(ticket.resolution_sla_due.isoformat()))
        self.assertIsNotNone(details["changed_at"])

    def test_p1_to_p4_and_multiple_priority_changes(self):
        """P1 -> P4 downgrade and repeated priority changes keep created_at immutable and chain audit deadlines."""
        ticket = self._create_ticket(priority="P1 - Critical", sla=self.sla_a_p1, created_offset_minutes=5, status="New")
        orig_created = ticket.created_at

        with patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"):
            r1 = self.client.put(f"/api/v1/incidents/{ticket.id}", json={"priority": "P4 - Low"})
            self.assertEqual(r1.status_code, 200)
            self.db.refresh(ticket)
            self.assertEqual(ticket.response_sla_due, orig_created + timedelta(minutes=120))
            self.assertEqual(ticket.resolution_sla_due, orig_created + timedelta(minutes=1440))
            self.assertEqual(ticket.sla_id, self.sla_a_p4.id)

            r2 = self.client.put(f"/api/v1/incidents/{ticket.id}", json={"priority": "P2 - High"})
            self.assertEqual(r2.status_code, 200)
            self.db.refresh(ticket)
            self.assertEqual(ticket.response_sla_due, orig_created + timedelta(minutes=30))
            self.assertEqual(ticket.resolution_sla_due, orig_created + timedelta(minutes=240))
            self.assertEqual(ticket.sla_id, self.sla_a_p2.id)

            r3 = self.client.put(f"/api/v1/incidents/{ticket.id}", json={"priority": "P3 - Moderate"})
            self.assertEqual(r3.status_code, 200)
            self.db.refresh(ticket)
            self.assertEqual(ticket.response_sla_due, orig_created + timedelta(minutes=60))
            self.assertEqual(ticket.resolution_sla_due, orig_created + timedelta(minutes=480))
            self.assertEqual(ticket.sla_id, self.sla_a_p3.id)

        self.assertEqual(ticket.created_at, orig_created)
        audits = self.db.query(AuditLog).filter(
            AuditLog.entity_id == ticket.id,
            AuditLog.action == "INCIDENT_PRIORITY_CHANGED",
        ).all()
        self.assertEqual(len(audits), 3)

    def test_already_breached_sla_preserves_breach_on_p1_to_p4(self):
        """Historical SLA breaches must never be cleared when priority is downgraded P1 -> P4."""
        breached_at = datetime.utcnow() - timedelta(minutes=180)
        ticket = self._create_ticket(
            priority="P1 - Critical",
            sla=self.sla_a_p1,
            created_offset_minutes=300,  # 5h ago (> 2h P1 res & 15m P1 resp)
            status="New",
            response_breached=True,
            resolution_breached=True,
            sla_breached_at=breached_at,
        )

        with patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"):
            resp = self.client.put(f"/api/v1/incidents/{ticket.id}", json={"priority": "P4 - Low"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()

        self.db.refresh(ticket)
        self.assertTrue(ticket.response_breached)
        self.assertTrue(ticket.resolution_breached)
        self.assertEqual(ticket.sla_breached_at, breached_at)
        self.assertEqual(data["response_sla"]["status"], "breached")
        self.assertEqual(data["resolution_sla"]["status"], "breached")

    def test_completed_response_preserved_on_p4_to_p1(self):
        """Completed response timestamps are preserved and not retroactively breached when priority increases."""
        created_at_offset = 40
        # Ticket created 40m ago, responded 10m after creation (20m? wait: responded at T+10m, met P4 120m)
        # Also test responded at T+20m (met P4's 120m, though > P1's 15m) -> must NOT flip response_breached=True
        ack_time = datetime.utcnow() - timedelta(minutes=20)
        ticket = self._create_ticket(
            priority="P4 - Low",
            sla=self.sla_a_p4,
            created_offset_minutes=created_at_offset,
            status="In Progress",
            assigned_to_id=self.agent_a.id,
            accepted_at=ack_time,
            acknowledged_at=ack_time,
            response_breached=False,
        )

        with patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"):
            resp = self.client.put(f"/api/v1/incidents/{ticket.id}", json={"priority": "P1 - Critical"})
        self.assertEqual(resp.status_code, 200)

        self.db.refresh(ticket)
        self.assertEqual(ticket.accepted_at, ack_time)
        self.assertEqual(ticket.acknowledged_at, ack_time)
        self.assertFalse(ticket.response_breached)
        self.assertEqual(ticket.resolution_sla_due, ticket.created_at + timedelta(minutes=120))
        self.assertFalse(ticket.resolution_breached)

    def test_resolved_incident_preserves_timestamps_and_not_breached(self):
        """Resolved incidents keep resolved_at/resolved_by and are not marked breached post-resolution."""
        res_time = datetime.utcnow() - timedelta(minutes=60)
        ticket = self._create_ticket(
            priority="P4 - Low",
            sla=self.sla_a_p4,
            created_offset_minutes=300,
            status="Resolved",
            assigned_to_id=self.agent_a.id,
            accepted_at=datetime.utcnow() - timedelta(minutes=290),
            acknowledged_at=datetime.utcnow() - timedelta(minutes=290),
            resolved_at=res_time,
            resolved_by=self.agent_a.id,
            response_breached=False,
            resolution_breached=False,
        )

        with patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"):
            resp = self.client.put(f"/api/v1/incidents/{ticket.id}", json={"priority": "P1 - Critical"})
        self.assertEqual(resp.status_code, 200)

        self.db.refresh(ticket)
        self.assertEqual(ticket.status, "Resolved")
        self.assertEqual(ticket.resolved_at, res_time)
        self.assertEqual(ticket.resolved_by, self.agent_a.id)
        self.assertFalse(ticket.response_breached)
        self.assertFalse(ticket.resolution_breached)

    def test_business_hours_and_timezone_sla_recalculation(self):
        """Business hours + timezone policy recalculates deadlines from created_at honoring schedule & TZ."""
        cust_bh_id = uuid.uuid4()
        cust_bh = Customer(
            id=cust_bh_id,
            name="BH Corp",
            code="BHC",
            msp_id=self.msp_id,
            sla_contract="Business",
            is_active=True,
        )
        grp_bh = AssignmentGroup(
            id=uuid.uuid4(),
            name="BH Support",
            owner_type="CUSTOMER",
            customer_id=cust_bh_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        agent_bh = User(
            id=uuid.uuid4(),
            email="agent@bh.test",
            full_name="BH Agent",
            hashed_password="x",
            role="agent",
            customer_id=cust_bh_id,
            msp_id=self.msp_id,
            assignment_group_id=grp_bh.id,
            is_active=True,
        )
        sla_bh_p4 = SLA(
            id=uuid.uuid4(),
            name="Business - P4",
            tier_name="Business",
            priority="P4 - Low",
            response_time_minutes=120,
            resolution_time_minutes=480,
            customer_id=cust_bh_id,
            msp_id=self.msp_id,
            business_hours_mode="business_hours",
            business_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
            business_hours_start="09:00",
            business_hours_end="18:00",
            timezone="Asia/Kolkata",
        )
        sla_bh_p1 = SLA(
            id=uuid.uuid4(),
            name="Business - P1",
            tier_name="Business",
            priority="P1 - Critical",
            response_time_minutes=30,
            resolution_time_minutes=120,
            customer_id=cust_bh_id,
            msp_id=self.msp_id,
            business_hours_mode="business_hours",
            business_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
            business_hours_start="09:00",
            business_hours_end="18:00",
            timezone="Asia/Kolkata",
        )
        self.db.add_all([cust_bh, grp_bh, agent_bh, sla_bh_p4, sla_bh_p1])
        # Saturday 10:00 IST = Saturday 04:30 UTC -> shifts to Monday 09:00 IST (03:30 UTC)
        sat_utc = datetime(2026, 12, 5, 4, 30, 0)
        init_resp_due = calculate_sla_due_date(
            sat_utc, 120,
            business_hours_mode="business_hours",
            business_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
            business_hours_start="09:00",
            business_hours_end="18:00",
            timezone_str="Asia/Kolkata",
        )
        init_res_due = calculate_sla_due_date(
            sat_utc, 480,
            business_hours_mode="business_hours",
            business_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
            business_hours_start="09:00",
            business_hours_end="18:00",
            timezone_str="Asia/Kolkata",
        )
        ticket = Ticket(
            id=uuid.uuid4(),
            ticket_number="INC-BH001",
            title="Weekend BH test",
            description="Weekend business hours test",
            priority="P4 - Low",
            status="New",
            customer_id=cust_bh_id,
            msp_id=self.msp_id,
            assignment_group_id=grp_bh.id,
            sla_id=sla_bh_p4.id,
            created_at=sat_utc,
            response_sla_start=sat_utc,
            resolution_sla_start=sat_utc,
            response_sla_due=init_resp_due,
            resolution_sla_due=init_res_due,
            sla_due_at=init_res_due,
        )
        self.db.add(ticket)
        self.db.commit()

        self.current_test_user = agent_bh
        with patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"):
            resp = self.client.put(f"/api/v1/incidents/{ticket.id}", json={"priority": "P1 - Critical"})
        self.assertEqual(resp.status_code, 200, resp.text)

        self.db.refresh(ticket)
        expected_p1_resp = calculate_sla_due_date(
            sat_utc, 30,
            business_hours_mode="business_hours",
            business_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
            business_hours_start="09:00",
            business_hours_end="18:00",
            timezone_str="Asia/Kolkata",
        )
        expected_p1_res = calculate_sla_due_date(
            sat_utc, 120,
            business_hours_mode="business_hours",
            business_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
            business_hours_start="09:00",
            business_hours_end="18:00",
            timezone_str="Asia/Kolkata",
        )
        self.assertEqual(ticket.response_sla_due, expected_p1_resp)
        self.assertEqual(ticket.resolution_sla_due, expected_p1_res)
        # Monday 09:00 IST + 30m = 09:30 IST = 04:00 UTC
        self.assertEqual(ticket.response_sla_due, datetime(2026, 12, 7, 4, 0, 0))
        self.assertEqual(ticket.resolution_sla_due, datetime(2026, 12, 7, 5, 30, 0))

    def test_external_api_created_incident_recalculates_sla(self):
        """External API PATCH recalculates SLAs from created_at and logs timeline + audit."""
        ticket = self._create_ticket(
            priority="P4 - Low",
            sla=self.sla_a_p4,
            created_offset_minutes=20,
            status="New",
            integration_id=self.integration_a.id,
        )
        orig_created = ticket.created_at

        self.current_test_user = None
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            resp = self.client.patch(
                f"/api/v1/incidents/{ticket.ticket_number}",
                json={"priority": "P1 - Critical"},
                headers={"X-API-Key": self.raw_key_a},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()

        self.db.refresh(ticket)
        self.assertEqual(ticket.priority, "P1 - Critical")
        self.assertEqual(ticket.created_at, orig_created)
        self.assertEqual(ticket.response_sla_due, orig_created + timedelta(minutes=15))
        self.assertEqual(ticket.resolution_sla_due, orig_created + timedelta(minutes=120))
        self.assertTrue(ticket.response_breached)
        self.assertTrue(body["response_breached"])

        audit = self.db.query(AuditLog).filter(
            AuditLog.entity_id == ticket.id,
            AuditLog.action == "INCIDENT_PRIORITY_CHANGED",
        ).one()
        self.assertEqual(json.loads(audit.details)["new_priority"], "P1 - Critical")

    def test_customer_isolation_and_atomic_rollback(self):
        """Cross-customer users/keys are blocked; mid-transaction failures roll back cleanly."""
        ticket_a = self._create_ticket(
            priority="P4 - Low",
            sla=self.sla_a_p4,
            created_offset_minutes=10,
            customer_id=self.cust_a_id,
            integration_id=self.integration_a.id,
        )
        orig_resp_due = ticket_a.response_sla_due

        # Customer B agent cannot modify Customer A incident
        self.current_test_user = self.agent_b
        r_user = self.client.put(f"/api/v1/incidents/{ticket_a.id}", json={"priority": "P1 - Critical"})
        self.assertIn(r_user.status_code, (403, 404))

        # Customer B external API key cannot modify Customer A incident
        self.current_test_user = None
        r_ext = self.client.patch(
            f"/api/v1/incidents/{ticket_a.id}",
            json={"priority": "P1 - Critical"},
            headers={"X-API-Key": self.raw_key_b},
        )
        self.assertIn(r_ext.status_code, (403, 404))

        self.db.refresh(ticket_a)
        self.assertEqual(ticket_a.priority, "P4 - Low")
        self.assertEqual(ticket_a.response_sla_due, orig_resp_due)

        # Atomic transaction check: failure during log_audit rolls back priority + SLA + timeline
        with patch("app.modules.incident.repository.incident_repo.log_audit", side_effect=RuntimeError("db failure")):
            with self.assertRaises(RuntimeError):
                incident_service.update_incident(
                    self.db,
                    ticket_a.id,
                    IncidentUpdate(priority="P1 - Critical"),
                    user_id=self.agent_a.id,
                )

        self.db.expire_all()
        reloaded = self.db.query(Ticket).filter(Ticket.id == ticket_a.id).one()
        self.assertEqual(reloaded.priority, "P4 - Low")
        self.assertEqual(reloaded.response_sla_due, orig_resp_due)
        self.assertEqual(
            self.db.query(TicketTimeline).filter(
                TicketTimeline.ticket_id == ticket_a.id,
                TicketTimeline.action_type == "PRIORITY_CHANGED",
            ).count(),
            0,
        )

    def test_impact_urgency_matrix_priority_change_recalculates_sla(self):
        """Updating Impact/Urgency without explicit priority recalculates priority & SLAs in one transaction."""
        ticket = self._create_ticket(priority="P4 - Low", sla=self.sla_a_p4, created_offset_minutes=10, status="New")
        orig_created = ticket.created_at
        self.current_test_user = self.agent_a

        with patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"):
            resp = self.client.put(
                f"/api/v1/incidents/{ticket.id}",
                json={"impact": "1 - High", "urgency": "1 - High"},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.db.refresh(ticket)
        self.assertEqual(ticket.priority, "P1 - Critical")
        self.assertEqual(ticket.created_at, orig_created)
        self.assertEqual(ticket.response_sla_due, orig_created + timedelta(minutes=15))
        self.assertEqual(ticket.resolution_sla_due, orig_created + timedelta(minutes=120))


if __name__ == "__main__":
    unittest.main()
