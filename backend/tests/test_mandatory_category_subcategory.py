import unittest
import uuid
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
from app.models.assignment_group import AssignmentGroup
from app.models.category import Category, SubCategory
from app.models.customer import Customer
from app.models.msp import MSP
from app.models.routing_rule import AssignmentRoutingRule
from app.models.sla import SLA
from app.models.ticket import Ticket
from app.models.user import User
from app.modules.category.api import router as category_router
from app.modules.incident.api import router as incident_router
from app.modules.incident.service import incident_service
from app.modules.incident_form_config.service import incident_form_config_service
from app.modules.integration.api import router as integration_router
from app.modules.integration.models import Integration, IntegrationCredential
from app.modules.integration.security import generate_api_key
from app.modules.routing_engine.api import router as routing_router


class TestMandatoryCategorySubcategory(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            echo=False,
        )

        @event.listens_for(self.engine, "connect")
        def _sqlite_now(dbapi_connection, _connection_record):
            dbapi_connection.create_function("now", 0, lambda: "2026-12-08 00:00:00")

        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(bind=self.engine, autocommit=False, autoflush=False)
        self.db = self.Session()

        self.msp_id = uuid.uuid4()
        self.cust_a_id = uuid.uuid4()
        self.cust_b_id = uuid.uuid4()

        self.db.add(MSP(id=self.msp_id, name="Alpha MSP", code="AMSP", domain="alpha.test", is_active=True))
        self.db.add_all([
            Customer(
                id=self.cust_a_id,
                msp_id=self.msp_id,
                name="Acme Corp",
                code="ACME",
                support_team_available=True,
                sla_contract="Gold",
                is_active=True,
            ),
            Customer(
                id=self.cust_b_id,
                msp_id=self.msp_id,
                name="Beta Ltd",
                code="BETA",
                support_team_available=True,
                sla_contract="Gold",
                is_active=True,
            ),
        ])
        self.db.add(
            AdminSystemConfig(
                id=uuid.uuid4(),
                msp_id=self.msp_id,
                support_team_available=True,
                internal_sla_tier="None",
            )
        )
        self.db.add(
            SLA(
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
        )

        self.grp_net = AssignmentGroup(
            id=uuid.uuid4(),
            name="Network Team",
            owner_type="CUSTOMER",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            assignment_method="Manual Claim",
            is_active=True,
        )
        self.grp_db = AssignmentGroup(
            id=uuid.uuid4(),
            name="Database Team",
            owner_type="CUSTOMER",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            assignment_method="Manual Claim",
            is_active=True,
        )
        self.db.add_all([self.grp_net, self.grp_db])

        self.admin_a = User(
            id=uuid.uuid4(),
            email="admin@acme.test",
            full_name="Acme Admin",
            hashed_password="x",
            role="customer_admin",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.agent_a = User(
            id=uuid.uuid4(),
            email="agent@acme.test",
            full_name="Acme Agent",
            hashed_password="x",
            role="agent",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            assignment_group_id=self.grp_net.id,
            is_active=True,
        )
        self.portal_user_a = User(
            id=uuid.uuid4(),
            email="portal@acme.test",
            full_name="Acme EndUser",
            hashed_password="x",
            role="user",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.admin_b = User(
            id=uuid.uuid4(),
            email="admin@beta.test",
            full_name="Beta Admin",
            hashed_password="x",
            role="customer_admin",
            customer_id=self.cust_b_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.db.add_all([self.admin_a, self.agent_a, self.portal_user_a, self.admin_b])

        # Seed Customer A taxonomy: Network -> [VPN (active), Legacy Dialup (inactive)], Database -> [Postgres (active)]
        self.cat_net = Category(
            id=uuid.uuid4(),
            name="Network",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.cat_db = Category(
            id=uuid.uuid4(),
            name="Database",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.cat_inactive = Category(
            id=uuid.uuid4(),
            name="Deprecated",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=False,
        )
        self.cat_b = Category(
            id=uuid.uuid4(),
            name="Beta Cloud",
            customer_id=self.cust_b_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.db.add_all([self.cat_net, self.cat_db, self.cat_inactive, self.cat_b])
        self.db.flush()

        self.sub_vpn = SubCategory(
            id=uuid.uuid4(),
            category_id=self.cat_net.id,
            name="VPN",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.sub_net_inactive = SubCategory(
            id=uuid.uuid4(),
            category_id=self.cat_net.id,
            name="Legacy Dialup",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=False,
        )
        self.sub_pg = SubCategory(
            id=uuid.uuid4(),
            category_id=self.cat_db.id,
            name="Postgres",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.sub_dep = SubCategory(
            id=uuid.uuid4(),
            category_id=self.cat_inactive.id,
            name="Old Tool",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.sub_b = SubCategory(
            id=uuid.uuid4(),
            category_id=self.cat_b.id,
            name="S3",
            customer_id=self.cust_b_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.db.add_all([self.sub_vpn, self.sub_net_inactive, self.sub_pg, self.sub_dep, self.sub_b])

        self.rule_net = AssignmentRoutingRule(
            id=uuid.uuid4(),
            rule_name="Net VPN Route",
            category_id=self.cat_net.id,
            category_name="Network",
            subcategory_id=self.sub_vpn.id,
            subcategory_name="VPN",
            target_assignment_group_id=self.grp_net.id,
            target_assignment_group_name=self.grp_net.name,
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.db.add(self.rule_net)

        # Integration without defaults + integration with valid defaults
        self.raw_key, kp, kh = generate_api_key()
        self.integ_no_defaults = Integration(
            id=uuid.uuid4(),
            name="Webhook Monitor",
            source_name="Prometheus",
            integration_type="monitoring",
            status="active",
            scopes=["incidents:read", "incidents:create", "incidents:update"],
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
        )
        self.cred = IntegrationCredential(
            id=uuid.uuid4(),
            integration_id=self.integ_no_defaults.id,
            name="Prom Key",
            key_prefix=kp,
            hashed_secret=kh,
            scopes=["incidents:read", "incidents:create", "incidents:update"],
            is_revoked=False,
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
        )
        self.db.add_all([self.integ_no_defaults, self.cred])
        self.db.commit()

        self._seq = 0

        def _fake_num(db, msp_id=None, ticket_type="incident"):
            self._seq += 1
            return f"INC{self._seq:06d}"

        p_num = patch.object(incident_service, "_generate_ticket_number", side_effect=_fake_num)
        p_num.start()
        self.addCleanup(p_num.stop)

        self.current_user = self.portal_user_a
        self.app = FastAPI()

        def _override_db():
            yield self.db

        def _override_user():
            return self.current_user

        def _override_opt_user():
            return self.current_user

        self.app.dependency_overrides[get_db] = _override_db
        self.app.dependency_overrides[get_current_active_user] = _override_user
        self.app.dependency_overrides[get_current_user_optional] = _override_opt_user
        self.app.include_router(category_router, prefix="/api/v1")
        self.app.include_router(incident_router, prefix="/api/v1/incidents")
        self.app.include_router(integration_router, prefix="/api/v1/integrations")
        self.app.include_router(routing_router, prefix="/api/v1/routing-rules")
        self.client = TestClient(self.app)

    def tearDown(self):
        self.db.close()

    def test_portal_agent_and_external_create_require_valid_active_category_and_subcategory(self):
        """Missing, invalid, inactive, mismatched, or cross-tenant category/subcategory must fail across portal, agent, and external API."""
        # 1) Portal End User attempts invalid payloads
        self.current_user = self.portal_user_a
        invalid_payloads = [
            {"title": "Missing both", "description": "desc", "priority": "P3 - Moderate"},
            {"title": "Missing sub", "description": "desc", "category": "Network"},
            {"title": "Empty sub", "description": "desc", "category": "Network", "subcategory": "   "},
            {"title": "Missing cat", "description": "desc", "subcategory": "VPN"},
            {"title": "Nonexistent cat", "description": "desc", "category": "NonExistent", "subcategory": "VPN"},
            {"title": "Wrong sub for cat", "description": "desc", "category": "Network", "subcategory": "Postgres"},
            {"title": "Inactive sub", "description": "desc", "category": "Network", "subcategory": "Legacy Dialup"},
            {"title": "Inactive cat", "description": "desc", "category": "Deprecated", "subcategory": "Old Tool"},
        ]
        for body in invalid_payloads:
            with patch("app.services.notification_engine.notification_engine.dispatch_event"):
                r = self.client.post("/api/v1/incidents", json=body)
            self.assertIn(r.status_code, (400, 404, 422), f"Expected rejection for {body}, got {r.status_code}: {r.text}")

        # Cross-tenant category_id / subcategory_id rejected (403)
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            r_cross = self.client.post(
                "/api/v1/incidents",
                json={
                    "title": "Cross tenant",
                    "description": "desc",
                    "category_id": str(self.cat_b.id),
                    "subcategory_id": str(self.sub_b.id),
                },
            )
        self.assertEqual(r_cross.status_code, 403, r_cross.text)

        # Valid portal create succeeds & binds canonical IDs
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            r_portal_ok = self.client.post(
                "/api/v1/incidents",
                json={
                    "title": "Portal VPN ticket",
                    "description": "VPN fails",
                    "category_id": str(self.cat_net.id),
                    "subcategory_id": str(self.sub_vpn.id),
                    "priority": "P3 - Moderate",
                },
            )
        self.assertEqual(r_portal_ok.status_code, 200, r_portal_ok.text)
        pdata = r_portal_ok.json()
        self.assertEqual(pdata["category"], "Network")
        self.assertEqual(pdata["subcategory"], "VPN")
        self.assertEqual(pdata["category_id"], str(self.cat_net.id))
        self.assertEqual(pdata["subcategory_id"], str(self.sub_vpn.id))

        # 2) Agent create missing subcategory fails; valid create succeeds
        self.current_user = self.agent_a
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            r_agent_bad = self.client.post(
                "/api/v1/incidents",
                json={"title": "Agent ticket", "description": "desc", "category": "Database"},
            )
            r_agent_ok = self.client.post(
                "/api/v1/incidents",
                json={"title": "Agent ticket", "description": "desc", "category": "Database", "subcategory": "Postgres"},
            )
        self.assertIn(r_agent_bad.status_code, (400, 422))
        self.assertEqual(r_agent_ok.status_code, 200, r_agent_ok.text)

        # 3) External API create without category/subcategory or with inactive/mismatched rejects with 400
        self.current_user = None
        for ext_body in [
            {"title": "Missing cat & sub", "description": "alert", "external_event_id": "E-1"},
            {"title": "Missing sub", "description": "alert", "category": "Network", "external_event_id": "E-2"},
            {"title": "Inactive sub", "description": "alert", "category": "Network", "subcategory": "Legacy Dialup", "external_event_id": "E-3"},
            {"title": "Mismatched sub", "description": "alert", "category": "Database", "subcategory": "VPN", "external_event_id": "E-4"},
        ]:
            with patch("app.services.notification_engine.notification_engine.dispatch_event"):
                r_ext = self.client.post(
                    f"/api/v1/integrations/{self.integ_no_defaults.id}/events",
                    json=ext_body,
                    headers={"X-API-Key": self.raw_key},
                )
            self.assertEqual(r_ext.status_code, 400, f"Expected 400 for external {ext_body}, got {r_ext.status_code}: {r_ext.text}")

        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            r_ext_ok = self.client.post(
                f"/api/v1/integrations/{self.integ_no_defaults.id}/events",
                json={
                    "title": "Valid external alert",
                    "description": "VPN link down",
                    "category": "Network",
                    "subcategory": "VPN",
                    "external_event_id": "E-VALID-1",
                },
                headers={"X-API-Key": self.raw_key},
            )
        self.assertEqual(r_ext_ok.status_code, 200, r_ext_ok.text)
        ext_ticket = self.db.query(Ticket).filter(Ticket.id == uuid.UUID(r_ext_ok.json()["incident_id"])).one()
        self.assertEqual(ext_ticket.category_id, self.cat_net.id)
        self.assertEqual(ext_ticket.subcategory_id, self.sub_vpn.id)
        self.assertEqual(ext_ticket.assignment_group_id, self.grp_net.id)

    def test_update_prevents_invalid_or_missing_and_preserves_existing_references(self):
        """Updates block missing/invalid/un-reset subcategory changes while preserving existing references on unrelated or rename operations."""
        self.current_user = self.agent_a
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            created = self.client.post(
                "/api/v1/incidents",
                json={"title": "Update test", "description": "Initial", "category": "Network", "subcategory": "VPN"},
            ).json()
        tid = created["id"]

        # Cannot change Category without re-selecting matching Subcategory
        r_no_reset = self.client.put(f"/api/v1/incidents/{tid}", json={"category": "Database"})
        self.assertEqual(r_no_reset.status_code, 400, r_no_reset.text)

        # Cannot supply subcategory from old category
        r_mismatch = self.client.put(f"/api/v1/incidents/{tid}", json={"category": "Database", "subcategory": "VPN"})
        self.assertEqual(r_mismatch.status_code, 400, r_mismatch.text)

        # Cannot clear subcategory or category
        r_clear = self.client.put(f"/api/v1/incidents/{tid}", json={"subcategory": ""})
        self.assertIn(r_clear.status_code, (400, 422))

        # Cannot select inactive subcategory
        r_inact = self.client.put(f"/api/v1/incidents/{tid}", json={"category": "Network", "subcategory": "Legacy Dialup"})
        self.assertEqual(r_inact.status_code, 400)

        # External PATCH enforces the exact same rule
        self.current_user = None
        # First associate correlation via external event or update same ticket using external key if correlated:
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            r_ext_c = self.client.post(
                f"/api/v1/integrations/{self.integ_no_defaults.id}/events",
                json={"title": "Ext Patch Test", "description": "d", "category": "Network", "subcategory": "VPN", "external_event_id": "EXT-UPD-1"},
                headers={"X-API-Key": self.raw_key},
            )
        ext_num = r_ext_c.json()["ticket_number"]
        r_ext_bad = self.client.patch(
            f"/api/v1/incidents/{ext_num}",
            json={"category": "Database"},
            headers={"X-API-Key": self.raw_key},
        )
        self.assertEqual(r_ext_bad.status_code, 400, r_ext_bad.text)

        # Admin renames Network -> Core Network: preserves category_id, subcategories, routing rules, and existing incident references
        self.current_user = self.admin_a
        r_rename = self.client.put(f"/api/v1/categories/{self.cat_net.id}", json={"name": "Core Network"})
        self.assertEqual(r_rename.status_code, 200, r_rename.text)
        self.assertEqual(r_rename.json()["id"], str(self.cat_net.id))
        self.db.refresh(self.sub_vpn)
        self.db.refresh(self.rule_net)
        self.assertEqual(self.sub_vpn.category_id, self.cat_net.id)
        self.assertEqual(self.rule_net.category_id, self.cat_net.id)
        self.assertEqual(self.rule_net.category_name, "Core Network")

        # Cannot deactivate category or subcategory while active incidents reference it
        cats_with_counts = self.client.get("/api/v1/categories?include_inactive=true").json()
        core_net_item = next(c for c in cats_with_counts if c["id"] == str(self.cat_net.id))
        self.assertEqual(core_net_item["active_incidents_count"], 2)

        r_deact_blocked = self.client.patch(f"/api/v1/categories/{self.cat_net.id}/status", json={"is_active": False})
        self.assertEqual(r_deact_blocked.status_code, 400, r_deact_blocked.text)
        self.assertIn("active incident", r_deact_blocked.json()["message"].lower())

        r_deact_sub_blocked = self.client.patch(f"/api/v1/categories/subcategories/{self.sub_vpn.id}/status", json={"is_active": False})
        self.assertEqual(r_deact_sub_blocked.status_code, 400, r_deact_sub_blocked.text)

        # Close/Resolve all active incidents under Core Network -> now deactivation is allowed
        for t_ref in self.db.query(Ticket).filter(Ticket.category_id == self.cat_net.id).all():
            t_ref.status = "Resolved"
        self.db.commit()

        r_deact_cat = self.client.patch(f"/api/v1/categories/{self.cat_net.id}/status", json={"is_active": False})
        self.assertEqual(r_deact_cat.status_code, 200, r_deact_cat.text)

        # Unrelated update (e.g. description/priority) on existing incident STILL retains its original category_id & subcategory_id!
        self.current_user = self.agent_a
        with patch("app.services.notification_engine.notification_engine.dispatch_event"), \
             patch("app.services.notification_engine.notification_engine.dispatch_outbound_webhook"):
            r_unrel = self.client.put(
                f"/api/v1/incidents/{tid}",
                json={
                    "description": "Updated notes after category retired",
                    "category": "Core Network",
                    "subcategory": "VPN",
                },
            )
        self.assertEqual(r_unrel.status_code, 200, r_unrel.text)
        udata = r_unrel.json()
        self.assertEqual(udata["category"], "Core Network")
        self.assertEqual(udata["category_id"], str(self.cat_net.id))
        self.assertEqual(udata["subcategory"], "VPN")
        self.assertEqual(udata["subcategory_id"], str(self.sub_vpn.id))

    def test_active_category_requires_at_least_one_active_subcategory_and_active_only_dropdowns(self):
        """Admin endpoints enforce >=1 active subcategory per active category and hide inactive subcategories when include_inactive=false."""
        self.current_user = self.admin_a

        # 1) Creating an active category with 0 subcategories fails (400)
        r_empty_cat = self.client.post("/api/v1/categories", json={"name": "Empty Cat", "is_active": True})
        self.assertEqual(r_empty_cat.status_code, 400, r_empty_cat.text)

        # 2) Creating inactive category succeeds, activating without subcategories fails, adding active sub then activating succeeds
        r_inact_cat = self.client.post("/api/v1/categories", json={"name": "Storage", "is_active": False})
        self.assertEqual(r_inact_cat.status_code, 201, r_inact_cat.text)
        storage_id = r_inact_cat.json()["id"]

        r_act_fail = self.client.patch(f"/api/v1/categories/{storage_id}/status", json={"is_active": True})
        self.assertEqual(r_act_fail.status_code, 400, r_act_fail.text)

        r_add_sub = self.client.post(f"/api/v1/categories/{storage_id}/subcategories", json={"name": "SAN"})
        self.assertEqual(r_add_sub.status_code, 201, r_add_sub.text)
        san_id = r_add_sub.json()["id"]

        r_act_ok = self.client.patch(f"/api/v1/categories/{storage_id}/status", json={"is_active": True})
        self.assertEqual(r_act_ok.status_code, 200, r_act_ok.text)
        self.assertTrue(r_act_ok.json()["is_active"])

        # 3) Cannot deactivate or delete the ONLY active subcategory of an active category
        r_deact_last = self.client.patch(f"/api/v1/categories/subcategories/{san_id}/status", json={"is_active": False})
        self.assertEqual(r_deact_last.status_code, 400, r_deact_last.text)

        r_del_last = self.client.delete(f"/api/v1/categories/subcategories/{san_id}")
        self.assertEqual(r_del_last.status_code, 400, r_del_last.text)

        # 4) Once a second active subcategory exists, first one CAN be deactivated and is excluded when include_inactive=false (even for Admin!)
        r_add_sub2 = self.client.post(f"/api/v1/categories/{storage_id}/subcategories", json={"name": "NAS"})
        self.assertEqual(r_add_sub2.status_code, 201)
        r_deact_ok = self.client.patch(f"/api/v1/categories/subcategories/{san_id}/status", json={"is_active": False})
        self.assertEqual(r_deact_ok.status_code, 200, r_deact_ok.text)

        subs_active_only = self.client.get(f"/api/v1/categories/{storage_id}/subcategories?include_inactive=false").json()
        self.assertEqual([s["name"] for s in subs_active_only], ["NAS"])

        # 5) Incident Form Config always marks category & subcategory visible and mandatory
        from fastapi import HTTPException
        bundle = incident_form_config_service.get_full_config(self.db, msp_id=self.msp_id, customer_id=self.cust_a_id)
        by_name = {f.field_name: f for f in bundle["fields"]}
        self.assertTrue(by_name["category"].is_visible and by_name["category"].is_required)
        self.assertTrue(by_name["subcategory"].is_visible and by_name["subcategory"].is_required)
        with self.assertRaises(HTTPException) as ctx:
            incident_form_config_service.update_field(
                self.db,
                by_name["subcategory"].id,
                {"is_required": False},
                msp_id=self.msp_id,
                customer_id=self.cust_a_id,
            )
        self.assertEqual(ctx.exception.status_code, 400)

        # 6) Even if a legacy active category has 0 active subcategories in DB, incident creation under it is blocked (400)
        cat_empty_legacy = Category(
            id=uuid.uuid4(),
            name="Legacy NoSubs",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        self.db.add(cat_empty_legacy)
        self.db.commit()

        self.current_user = self.portal_user_a
        r_empty_sub = self.client.post(
            "/api/v1/incidents",
            json={"title": "Blocked", "description": "desc", "category_id": str(cat_empty_legacy.id), "subcategory": "Anything"},
        )
        self.assertEqual(r_empty_sub.status_code, 400, r_empty_sub.text)

        self.current_user = None
        r_ext_empty = self.client.post(
            f"/api/v1/integrations/{self.integ_no_defaults.id}/events",
            json={
                "title": "Ext Blocked",
                "description": "alert",
                "category": "Legacy NoSubs",
                "subcategory": "Anything",
                "external_event_id": "E-LEGACY-EMPTY-1",
            },
            headers={"X-API-Key": self.raw_key},
        )
        self.assertEqual(r_ext_empty.status_code, 400, r_ext_empty.text)

    def test_routing_rules_with_subcategory_specificity_and_api_crud(self):
        """Routing rules created/updated with subcategories route specific subcategories before wildcard rules."""
        self.current_user = self.admin_a
        # Add another active subcategory under Database ("MySQL") and an inactive wildcard rule for Database -> grp_net
        sub_mysql = SubCategory(
            id=uuid.uuid4(),
            category_id=self.cat_db.id,
            name="MySQL",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            is_active=True,
        )
        grp_pg = AssignmentGroup(
            id=uuid.uuid4(),
            name="Postgres Specialists",
            owner_type="CUSTOMER",
            customer_id=self.cust_a_id,
            msp_id=self.msp_id,
            assignment_method="Manual Claim",
            is_active=True,
        )
        self.db.add_all([sub_mysql, grp_pg])
        self.db.commit()

        # General Database (*) -> Database Team, Specific Database + Postgres -> Postgres Specialists
        with patch("app.modules.routing_engine.service.routing_engine_service.log_audit"):
            r_gen = self.client.post(
                "/api/v1/routing-rules",
                json={
                    "rule_name": "DB General",
                    "category_id": str(self.cat_db.id),
                    "category_ids": [str(self.cat_db.id)],
                    "category_name": "Database",
                    "subcategory_name": "*",
                    "target_assignment_group_id": str(self.grp_db.id),
                    "target_assignment_group_name": self.grp_db.name,
                    "priority_order": 1,
                    "is_active": True,
                },
            )
            r_spec = self.client.post(
                "/api/v1/routing-rules",
                json={
                    "rule_name": "DB Postgres Specific",
                    "category_id": str(self.cat_db.id),
                    "category_ids": [str(self.cat_db.id)],
                    "category_name": "Database",
                    "subcategory_id": str(self.sub_pg.id),
                    "subcategory_ids": [str(self.sub_pg.id)],
                    "subcategory_name": "Postgres",
                    "target_assignment_group_id": str(grp_pg.id),
                    "target_assignment_group_name": grp_pg.name,
                    "priority_order": 2,
                    "is_active": True,
                },
            )
        self.assertEqual(r_gen.status_code, 200, r_gen.text)
        self.assertEqual(r_spec.status_code, 200, r_spec.text)
        self.assertEqual(r_spec.json()["subcategory_id"], str(self.sub_pg.id))
        self.assertEqual(r_spec.json()["subcategory_name"], "Postgres")

        # Database + Postgres matches DB Postgres Specific (specificity beats priority_order 1 on wildcard)
        self.current_user = self.portal_user_a
        with patch("app.services.notification_engine.notification_engine.dispatch_event"):
            t_pg = self.client.post(
                "/api/v1/incidents",
                json={"title": "PG deadlock", "description": "d", "category": "Database", "subcategory": "Postgres"},
            ).json()
            t_mysql = self.client.post(
                "/api/v1/incidents",
                json={"title": "MySQL slow", "description": "d", "category": "Database", "subcategory": "MySQL"},
            ).json()
        self.assertEqual(t_pg["assignment_group_id"], str(grp_pg.id))
        self.assertEqual(t_mysql["assignment_group_id"], str(self.grp_db.id))


if __name__ == "__main__":
    unittest.main()
