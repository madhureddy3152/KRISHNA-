import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
import tests._bootstrap  # noqa: E402, F401
from tests._db_isolation import get_isolated_test_engine  # noqa: E402

import app.db.base  # noqa: E401
from app.api.deps import get_db
from app.core.security import create_access_token, get_password_hash
from app.db.base_class import Base
from app.main import app
from app.models.assignment_group import AssignmentGroup, GroupManager, GroupMember
from app.models.audit_log import AuditLog
from app.models.customer import Customer
from app.models.msp import MSP
from app.models.problem import (
    Problem,
    ProblemIncident,
    ProblemInvestigationRequest,
    ProblemTimeline,
)
from app.models.ticket import Ticket
from app.models.ticket_timeline import TicketTimeline
from app.models.user import User


class TestExistingProblemLinkingWorkflow(unittest.TestCase):
    """End-to-end tests for Existing Problem Identification and Incident Linking Workflow."""

    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        cls.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)

    def setUp(self):
        Base.metadata.create_all(bind=self.engine)
        self.db = self.SessionLocal()

        def override_get_db():
            try:
                yield self.db
            finally:
                pass

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)

        self.msp_a = MSP(
            id=uuid4(),
            name="Alpha MSP",
            code=f"AL{uuid4().hex[:4].upper()}",
            domain=f"alpha-{uuid4().hex[:4]}.local",
            is_active=True,
            status="active",
        )
        self.msp_b = MSP(
            id=uuid4(),
            name="Beta MSP",
            code=f"BT{uuid4().hex[:4].upper()}",
            domain=f"beta-{uuid4().hex[:4]}.local",
            is_active=True,
            status="active",
        )
        self.db.add_all([self.msp_a, self.msp_b])
        self.db.flush()

        self.cust_a = Customer(
            id=uuid4(),
            msp_id=self.msp_a.id,
            name="Customer A",
            code=f"CA{uuid4().hex[:4].upper()}",
            is_active=True,
        )
        self.cust_b = Customer(
            id=uuid4(),
            msp_id=self.msp_a.id,
            name="Customer B",
            code=f"CB{uuid4().hex[:4].upper()}",
            is_active=True,
        )
        self.db.add_all([self.cust_a, self.cust_b])
        self.db.flush()

        self.prob_group = AssignmentGroup(
            id=uuid4(),
            msp_id=self.msp_a.id,
            customer_id=self.cust_a.id,
            owner_type="CUSTOMER",
            name="Core Problem Team",
            module_type="problem",
            is_active=True,
        )
        self.inc_group = AssignmentGroup(
            id=uuid4(),
            msp_id=self.msp_a.id,
            customer_id=self.cust_a.id,
            owner_type="CUSTOMER",
            name="Service Desk L1",
            module_type="incident",
            is_active=True,
        )
        self.db.add_all([self.prob_group, self.inc_group])
        self.db.flush()

        pw = get_password_hash("StrongPass!123")
        self.pm_user = User(
            id=uuid4(),
            email="pm.a@alpha.local",
            hashed_password=pw,
            full_name="Alice Problem Manager",
            role="problem_manager",
            msp_id=self.msp_a.id,
            customer_id=self.cust_a.id,
            problem_assignment_group_id=self.prob_group.id,
            is_active=True,
        )
        self.agent_a = User(
            id=uuid4(),
            email="agent.a@alpha.local",
            hashed_password=pw,
            full_name="Bob Incident Agent",
            role="incident_agent_l1",
            msp_id=self.msp_a.id,
            customer_id=self.cust_a.id,
            assignment_group_id=self.inc_group.id,
            is_active=True,
        )
        self.agent_b = User(
            id=uuid4(),
            email="agent.b@alpha.local",
            hashed_password=pw,
            full_name="Charlie Customer B Agent",
            role="incident_agent_l1",
            msp_id=self.msp_a.id,
            customer_id=self.cust_b.id,
            is_active=True,
        )
        self.end_user_a = User(
            id=uuid4(),
            email="user.a@alpha.local",
            hashed_password=pw,
            full_name="Dave End User",
            role="employee",
            msp_id=self.msp_a.id,
            customer_id=self.cust_a.id,
            is_active=True,
        )
        self.db.add_all([self.pm_user, self.agent_a, self.agent_b, self.end_user_a])
        self.db.flush()

        self.db.add_all([
            GroupManager(msp_id=self.msp_a.id, group_id=self.prob_group.id, manager_id=self.pm_user.id),
            GroupMember(msp_id=self.msp_a.id, group_id=self.inc_group.id, user_id=self.agent_a.id),
        ])
        self.db.commit()

    def tearDown(self):
        app.dependency_overrides.clear()
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)

    def _headers(self, user: User):
        token = create_access_token(
            subject=str(user.id),
            extra_claims={
                "role": user.role,
                "msp_id": str(user.msp_id),
                "customer_id": str(user.customer_id) if user.customer_id else None,
            },
        )
        return {"Authorization": f"Bearer {token}"}

    def _make_problem(self, number: str, title: str, status: str = "Assess", customer=None, ci: str = "VPN-GW-01", days_ago: int = 1):
        cust = customer if customer is not None else self.cust_a
        p = Problem(
            id=uuid4(),
            msp_id=cust.msp_id,
            customer_id=cust.id,
            customer_name=cust.name,
            problem_number=number,
            title=title,
            description=f"Underlying root cause analysis for {title}",
            category="Network",
            subcategory="VPN",
            configuration_item=ci,
            status=status,
            priority="P2 - High",
            problem_manager_id=self.pm_user.id,
            assignment_group_id=self.prob_group.id,
            assigned_group=self.prob_group.name,
            created_at=datetime.utcnow() - timedelta(days=days_ago),
        )
        self.db.add(p)
        self.db.commit()
        self.db.refresh(p)
        return p

    def _make_incident(self, number: str, title: str, customer=None):
        cust = customer if customer is not None else self.cust_a
        t = Ticket(
            id=uuid4(),
            msp_id=cust.msp_id,
            customer_id=cust.id,
            ticket_number=number,
            title=title,
            description=f"User reported {title}",
            category="Network",
            subcategory="VPN",
            priority="P2 - High",
            status="In Progress",
            assigned_to_id=self.agent_a.id,
            assignment_group_id=self.inc_group.id,
            requester_id=self.end_user_a.id,
        )
        self.db.add(t)
        self.db.commit()
        self.db.refresh(t)
        return t

    def test_01_search_yesterday_problem_and_link_without_pir(self):
        """Scenarios 1, 10, 11: Agent searches existing Problem, links with confirmation, updates counts & audit log without creating PIR."""
        prb = self._make_problem("PRB000101", "Corporate VPN concentrator session drops", status="Assess", ci="VPN-GW-01", days_ago=1)
        inc = self._make_incident("INC000501", "VPN disconnects every 10 minutes")

        search_resp = self.client.get(
            "/api/v1/problems/existing-search",
            params={"incident_id": str(inc.id), "search": "VPN-GW-01"},
            headers=self._headers(self.agent_a),
        )
        self.assertEqual(search_resp.status_code, 200, search_resp.text)
        body = search_resp.json()
        self.assertEqual(len(body["active_items"]), 1)
        item = body["active_items"][0]
        self.assertEqual(item["problem_number"], "PRB000101")
        self.assertEqual(item["category"], "Network")
        self.assertEqual(item["subcategory"], "VPN")
        self.assertEqual(item["configuration_item"], "VPN-GW-01")
        self.assertEqual(item["problem_manager_name"], "Alice Problem Manager")
        self.assertTrue(item["is_linkable"])

        link_resp = self.client.post(
            f"/api/v1/problems/{prb.id}/link-incident",
            json={"incident_id": str(inc.id), "confirmed": True, "link_reason": "Same VPN gateway timeout"},
            headers=self._headers(self.agent_a),
        )
        self.assertEqual(link_resp.status_code, 200, link_resp.text)

        # No PIR should be generated
        self.assertEqual(self.db.query(ProblemInvestigationRequest).count(), 0)

        # Both Incident Detail and Problem Detail show relationship and updated count
        inc_detail = self.client.get(f"/api/v1/incidents/{inc.id}", headers=self._headers(self.agent_a))
        self.assertEqual(inc_detail.status_code, 200, inc_detail.text)
        linked_problems = inc_detail.json()["linked_problems"]
        self.assertEqual(len(linked_problems), 1)
        self.assertEqual(linked_problems[0]["problem_number"], "PRB000101")
        self.assertEqual(linked_problems[0]["linked_incidents_count"], 1)

        prob_detail = self.client.get(f"/api/v1/problems/{prb.id}", headers=self._headers(self.agent_a))
        self.assertEqual(prob_detail.status_code, 200, prob_detail.text)
        self.assertEqual(prob_detail.json()["linked_incidents_count"], 1)
        self.assertEqual(prob_detail.json()["linked_incidents"][0]["incident_number"], "INC000501")

        # AuditLog + ProblemTimeline + TicketTimeline recorded
        audit = self.db.query(AuditLog).filter(AuditLog.action == "PROBLEM_INCIDENT_LINKED").first()
        self.assertIsNotNone(audit)
        details = json.loads(audit.details)
        self.assertEqual(details["user_email"], "agent.a@alpha.local")
        self.assertEqual(details["incident_number"], "INC000501")
        self.assertEqual(details["problem_number"], "PRB000101")
        self.assertIn("timestamp", details)

        self.assertEqual(self.db.query(ProblemTimeline).filter(ProblemTimeline.problem_id == prb.id, ProblemTimeline.action_type == "incident_linked").count(), 1)
        self.assertEqual(self.db.query(TicketTimeline).filter(TicketTimeline.ticket_id == inc.id, TicketTimeline.action_type == "PROBLEM_LINKED").count(), 1)

    def test_02_multiple_incidents_and_duplicate_link_prevention(self):
        """Scenarios 3 & 7: Multiple incidents link to same Problem; duplicate link to same or second Problem blocked."""
        prb1 = self._make_problem("PRB000201", "Email SMTP Relay Outage", status="RCA")
        prb2 = self._make_problem("PRB000202", "Active Directory Lockout", status="New")
        inc1 = self._make_incident("INC000601", "Outbound mail bounce 1")
        inc2 = self._make_incident("INC000602", "Outbound mail bounce 2")

        r1 = self.client.post(f"/api/v1/problems/{prb1.id}/link-incident", json={"incident_id": str(inc1.id), "confirmed": True}, headers=self._headers(self.agent_a))
        r2 = self.client.post(f"/api/v1/problems/{prb1.id}/link-incident", json={"incident_id": str(inc2.id), "confirmed": True}, headers=self._headers(self.agent_a))
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)

        # Duplicate link to same Problem rejected
        dup_same = self.client.post(f"/api/v1/problems/{prb1.id}/link-incident", json={"incident_id": str(inc1.id), "confirmed": True}, headers=self._headers(self.agent_a))
        self.assertEqual(dup_same.status_code, 400)

        # Linking already-linked incident to a second Problem rejected (409)
        dup_other = self.client.post(f"/api/v1/problems/{prb2.id}/link-incident", json={"incident_id": str(inc1.id), "confirmed": True}, headers=self._headers(self.agent_a))
        self.assertEqual(dup_other.status_code, 409)

        prob_detail = self.client.get(f"/api/v1/problems/{prb1.id}", headers=self._headers(self.pm_user))
        self.assertEqual(prob_detail.status_code, 200)
        self.assertEqual(prob_detail.json()["linked_incidents_count"], 2)

    def test_03_closed_resolved_historical_and_unconfirmed_or_unrelated_blocking(self):
        """Scenarios 4, 5, 6, 11: Rejects closed/resolved linking, rejects unconfirmed, enforces customer isolation, blocks end users & unauthorized direct Problem creation."""
        prb_closed = self._make_problem("PRB000301", "Legacy Proxy Memory Leak", status="Closed")
        prb_resolved = self._make_problem("PRB000302", "Resolved DNS Issue", status="Resolved")
        prb_other_cust = self._make_problem("PRB000303", "Customer B Core Switch", status="Assess", customer=self.cust_b)
        prb_active_a = self._make_problem("PRB000304", "Customer A Database Lock", status="Fix in Progress")
        inc_a = self._make_incident("INC000701", "Proxy freeze")

        # Historical search separates active vs Resolved/Closed
        s = self.client.get(
            "/api/v1/problems/existing-search",
            params={"incident_id": str(inc_a.id), "include_historical": True},
            headers=self._headers(self.agent_a),
        )
        self.assertEqual(s.status_code, 200)
        s_body = s.json()
        self.assertEqual({p["problem_number"] for p in s_body["active_items"]}, {"PRB000304"})
        self.assertEqual({p["problem_number"] for p in s_body["historical_items"]}, {"PRB000301", "PRB000302"})
        self.assertTrue(all(not p["is_linkable"] for p in s_body["historical_items"]))

        # Agent cannot see Customer B problem in search or detail
        s_cross = self.client.get(
            "/api/v1/problems/existing-search",
            params={"customer_id": str(self.cust_b.id)},
            headers=self._headers(self.agent_a),
        )
        self.assertEqual(s_cross.status_code, 403)
        self.assertEqual(
            self.client.get(f"/api/v1/problems/{prb_other_cust.id}", headers=self._headers(self.agent_a)).status_code,
            403,
        )

        # Agent cannot link Customer B's Problem
        self.assertEqual(
            self.client.post(f"/api/v1/problems/{prb_other_cust.id}/link-incident", json={"incident_id": str(inc_a.id), "confirmed": True}, headers=self._headers(self.agent_a)).status_code,
            403,
        )

        # Agent cannot link Closed or Resolved Problem
        self.assertEqual(
            self.client.post(f"/api/v1/problems/{prb_closed.id}/link-incident", json={"incident_id": str(inc_a.id), "confirmed": True}, headers=self._headers(self.agent_a)).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(f"/api/v1/problems/{prb_resolved.id}/link-incident", json={"incident_id": str(inc_a.id), "confirmed": True}, headers=self._headers(self.agent_a)).status_code,
            400,
        )

        # Agent cannot link without confirmation
        self.assertEqual(
            self.client.post(f"/api/v1/problems/{prb_active_a.id}/link-incident", json={"incident_id": str(inc_a.id), "confirmed": False}, headers=self._headers(self.agent_a)).status_code,
            400,
        )

        # End user blocked from search & link; Agent blocked from directly creating an approved Problem
        self.assertEqual(
            self.client.get("/api/v1/problems/existing-search", headers=self._headers(self.end_user_a)).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/api/v1/problems/{prb_active_a.id}/link-incident", json={"incident_id": str(inc_a.id), "confirmed": True}, headers=self._headers(self.end_user_a)).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/problems",
                json={"title": "Unauthorized Problem", "description": "Test", "category": "Network", "priority": "P2 - High"},
                headers=self._headers(self.agent_a),
            ).status_code,
            403,
        )

    def test_04_pir_workflow_approve_new_problem_link_existing_and_reject(self):
        """Scenarios 2, 8, 9, 12: Raise PIR when no Problem matches; PM validates PIR (create new / link existing / reject)."""
        inc1 = self._make_incident("INC000801", "Recurring ERP deadlock")
        inc2 = self._make_incident("INC000802", "Second ERP deadlock")
        inc3 = self._make_incident("INC000803", "Single user typo")

        # 1. Agent raises PIR 1 -> PM approves & creates new Problem
        pir1_resp = self.client.post(
            "/api/v1/problems/investigation-requests",
            json={
                "title": "Investigation Request: Recurring ERP deadlock",
                "description": "Multiple timeouts on invoice posting",
                "category": "Application",
                "priority": "P2 - High",
                "source_incident_id": str(inc1.id),
                "customer_id": str(self.cust_a.id),
            },
            headers=self._headers(self.agent_a),
        )
        self.assertIn(pir1_resp.status_code, (200, 201), pir1_resp.text)
        pir1 = pir1_resp.json()
        self.assertEqual(pir1["status"], "Pending Review")

        approve_resp = self.client.post(
            f"/api/v1/problems/investigation-requests/{pir1['id']}/review",
            json={"action": "approve", "assignment_group_id": str(self.prob_group.id)},
            headers=self._headers(self.pm_user),
        )
        self.assertEqual(approve_resp.status_code, 200, approve_resp.text)
        created_prob_id = approve_resp.json()["linked_problem_id"]
        self.assertIsNotNone(created_prob_id)

        # 2. Agent raises PIR 2 -> PM links PIR 2 to existing created Problem
        pir2_resp = self.client.post(
            "/api/v1/problems/investigation-requests",
            json={
                "title": "Investigation Request: Second ERP deadlock",
                "description": "Same invoice lock symptom",
                "category": "Application",
                "priority": "P2 - High",
                "source_incident_id": str(inc2.id),
                "customer_id": str(self.cust_a.id),
            },
            headers=self._headers(self.agent_a),
        )
        self.assertIn(pir2_resp.status_code, (200, 201), pir2_resp.text)
        pir2 = pir2_resp.json()

        link_existing_resp = self.client.post(
            f"/api/v1/problems/investigation-requests/{pir2['id']}/review",
            json={
                "action": "link_existing",
                "linked_problem_id": created_prob_id,
                "relationship_type": "Duplicate / Same Underlying Issue",
                "linking_justification": "Same ERP deadlock root cause",
            },
            headers=self._headers(self.pm_user),
        )
        self.assertEqual(link_existing_resp.status_code, 200, link_existing_resp.text)
        self.assertEqual(link_existing_resp.json()["status"], "Linked to Existing Problem")

        prob_detail = self.client.get(f"/api/v1/problems/{created_prob_id}", headers=self._headers(self.pm_user))
        self.assertEqual(prob_detail.status_code, 200)
        self.assertEqual(prob_detail.json()["linked_incidents_count"], 2)

        # 3. Agent raises PIR 3 -> PM rejects with reason preserved
        pir3_resp = self.client.post(
            "/api/v1/problems/investigation-requests",
            json={
                "title": "Investigation Request: Single user typo",
                "description": "One-off user input issue",
                "category": "Application",
                "priority": "P4 - Low",
                "source_incident_id": str(inc3.id),
                "customer_id": str(self.cust_a.id),
            },
            headers=self._headers(self.agent_a),
        )
        self.assertIn(pir3_resp.status_code, (200, 201), pir3_resp.text)
        pir3 = pir3_resp.json()
        reject_resp = self.client.post(
            f"/api/v1/problems/investigation-requests/{pir3['id']}/review",
            json={"action": "reject", "rejection_reason": "Isolated user issue, not a systemic problem"},
            headers=self._headers(self.pm_user),
        )
        self.assertEqual(reject_resp.status_code, 200, reject_resp.text)
        self.assertEqual(reject_resp.json()["status"], "Rejected")
        self.assertEqual(reject_resp.json()["rejection_reason"], "Isolated user issue, not a systemic problem")


class TestExistingProblemPostgresConstraints(unittest.TestCase):
    """Verify uq_problem_incident_link and existing-search SQL against isolated PostgreSQL itsm_test."""

    def test_postgres_unique_problem_incident_constraint(self):
        pg_engine = get_isolated_test_engine(initialize_schema=True)
        PgSession = sessionmaker(bind=pg_engine)
        db = PgSession()
        try:
            uid = uuid4().hex[:6]
            msp = MSP(id=uuid4(), name=f"PGMSP {uid}", code=f"PM{uid}", domain=f"pg{uid}.local", is_active=True, status="active")
            cust = Customer(id=uuid4(), msp_id=msp.id, name=f"PGCust {uid}", code=f"PC{uid}", is_active=True)
            db.add_all([msp, cust])
            db.flush()

            prob = Problem(
                id=uuid4(),
                msp_id=msp.id,
                customer_id=cust.id,
                problem_number=f"PRBPG{uid}",
                title="PG Duplicate Link Constraint Test",
                description="Verify DB constraint",
                status="Assess",
                priority="P2 - High",
            )
            inc = Ticket(
                id=uuid4(),
                msp_id=msp.id,
                customer_id=cust.id,
                ticket_number=f"INCPG{uid}",
                title="PG Incident",
                description="Test",
                category="Network",
                priority="P2 - High",
                status="New",
            )
            db.add_all([prob, inc])
            db.commit()

            db.add(ProblemIncident(msp_id=msp.id, customer_id=cust.id, problem_id=prob.id, incident_id=inc.id))
            db.commit()

            # Raw duplicate insert hits PostgreSQL UniqueConstraint uq_problem_incident_link
            db.add(ProblemIncident(msp_id=msp.id, customer_id=cust.id, problem_id=prob.id, incident_id=inc.id))
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()
        finally:
            db.close()
            pg_engine.dispose()


if __name__ == "__main__":
    unittest.main()
