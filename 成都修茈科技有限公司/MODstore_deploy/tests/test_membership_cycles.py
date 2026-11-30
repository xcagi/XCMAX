"""Real SQL and original fulfilment entry; synthetic money, no provider calls."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from modstore_server import models
from modstore_server.membership_contract import (
    membership_rights,
    quote_membership,
    revoke_membership,
)
from modstore_server.membership_wallet import (
    balances,
    charge_ai,
    preview_balances,
    refund_ai,
)
from modstore_server.payment_common import SignCheckoutBody, _resolve_checkout_fields
from modstore_server.payment_fulfilment import fulfill_order_atomic

AT = datetime(2026, 1, 1, 12)


def terms(level=2, price=1900):
    return dict(
        version="xcagi.membership.v1",
        approved=True,
        approval_ref="synthetic-approval",
        level=level,
        monthly_price_cents=price,
        period_days=30,
        allowance_multiplier=2,
    )


@pytest.fixture
def db(tmp_path):
    engine = create_engine(
        "sqlite:///" + str(tmp_path / "member.db"), connect_args={"timeout": 30}
    )
    models.Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    with sf.begin() as session:
        session.add_all(
            [
                models.User(id=991, username="member-test", password_hash="unused"),
                models.User(id=992, username="other-member", password_hash="unused"),
                models.Wallet(user_id=991, balance=Decimal("100")),
                models.PlanTemplate(
                    id="test_l2",
                    name="Approved test only",
                    price=Decimal("19"),
                    membership_contract_json=json.dumps(terms()),
                ),
                models.PlanTemplate(
                    id="test_l3",
                    name="Approved test only",
                    price=Decimal("49"),
                    membership_contract_json=json.dumps(terms(3, 4900)),
                ),
                models.PlanTemplate(
                    id="plan_basic", name="Original VIP", price=Decimal("9.90")
                ),
            ]
        )
    yield sf
    engine.dispose()


def order(sf, number, plan="test_l2", at=AT):
    with sf() as session:
        template = session.get(models.PlanTemplate, plan)
        contract = quote_membership(session, 991, template, now=at)
        result = dict(
            status="paid",
            user_id=991,
            plan_id=plan,
            order_kind="plan",
            total_amount=str(
                Decimal(contract["charged_cents"]) / 100 if contract else template.price
            ),
        )
        if contract:
            result["membership_contract"] = contract
        return result


def pay(sf, number, plan="test_l2", at=AT):
    body = order(sf, number, plan, at)
    with patch("modstore_server.payment_fulfilment.datetime") as clock:
        clock.now.return_value = at
        fulfill_order_atomic(number, body, sf)
    return body


def test_approved_period_grant_never_enters_cash_and_replay_is_once(db):
    body = pay(db, "first")
    fulfill_order_atomic("first", body, db)
    with db.begin() as session:
        assert balances(session, 991, AT) == {
            "cash": Decimal(100),
            "membership": Decimal(38),
            "ai_available": Decimal(138),
        }
        assert session.query(models.UserPlan).count() == 1
        assert (
            session.query(models.Transaction)
            .filter_by(txn_type="membership_allowance")
            .count()
            == 1
        )
        period = session.query(models.UserPlan).one()
        assert period.expires_at == AT + timedelta(days=30)
        assert not period.auto_renew


def test_legacy_contract_retains_original_credit_and_expiry(db):
    pay(db, "legacy", "plan_basic")
    with db.begin() as session:
        assert balances(session, 991, AT)["cash"] == Decimal("110")
        assert balances(session, 991, AT)["membership"] == 0
        assert session.query(models.UserPlan).one().expires_at == AT + timedelta(
            days=30
        )
        with pytest.raises(ValueError, match="legacy"):
            quote_membership(
                session, 991, session.get(models.PlanTemplate, "test_l2"), now=AT
            )


def test_early_same_level_renewal_keeps_current_grant_then_starts_next_cycle(db):
    pay(db, "first")
    pay(db, "renew", at=AT + timedelta(days=10))
    with db.begin() as session:
        assert balances(session, 991, AT + timedelta(days=10))["membership"] == 38
        periods = (
            session.query(models.UserPlan).order_by(models.UserPlan.started_at).all()
        )
        assert periods[1].started_at == AT + timedelta(days=30)
        assert periods[1].expires_at == AT + timedelta(days=60)
        assert balances(session, 991, AT + timedelta(days=30))["membership"] == 38
        assert balances(session, 991, AT + timedelta(days=60))["membership"] == 0
        assert balances(session, 991, AT + timedelta(days=60))["cash"] == 100


def test_upgrade_resets_thirty_days_grants_full_new_price_and_preserves_cash(db):
    pay(db, "first")
    with db.begin() as session:
        charge_ai(session, 991, "8", request_id="spent", now=AT)
    body = pay(db, "upgrade", "test_l3", AT + timedelta(days=10))
    assert body["total_amount"] == "30"
    with db.begin() as session:
        assert balances(session, 991, AT + timedelta(days=10))["membership"] == 98
        assert balances(session, 991, AT + timedelta(days=10))["cash"] == 100
        period = (
            session.query(models.UserPlan).filter_by(source_order_id="upgrade").one()
        )
        assert period.expires_at == AT + timedelta(days=40)
        with pytest.raises(ValueError, match="downgraded"):
            quote_membership(
                session,
                991,
                session.get(models.PlanTemplate, "test_l2"),
                now=AT + timedelta(days=11),
            )


def test_prepaid_upgrade_never_guesses_unconfirmed_proration(db):
    pay(db, "first")
    pay(db, "renew", at=AT + timedelta(days=1))
    with db() as session:
        with pytest.raises(ValueError, match="prepaid"):
            quote_membership(
                session,
                991,
                session.get(models.PlanTemplate, "test_l3"),
                now=AT + timedelta(days=2),
            )


def test_charge_uses_allowance_first_and_refund_returns_original_source(db):
    pay(db, "first")
    with db.begin() as session:
        debit = charge_ai(session, 991, "43", request_id="hold", now=AT)
        assert balances(session, 991, AT)["cash"] == 95
        assert charge_ai(session, 991, "43", request_id="hold", now=AT).id == debit.id
        refund_ai(session, 991, debit.id, "8", request_id="release", now=AT)
        assert balances(session, 991, AT)["cash"] == 100
        assert balances(session, 991, AT)["membership"] == 3
        refund_ai(session, 991, debit.id, "8", request_id="release", now=AT)
        assert balances(session, 991, AT)["membership"] == 3
        with pytest.raises(ValueError, match="conflict"):
            charge_ai(session, 991, "44", request_id="hold", now=AT)
        with pytest.raises(ValueError, match="original allocation"):
            refund_ai(session, 992, debit.id, "1", request_id="other", now=AT)


def test_expired_inflight_grant_release_cannot_turn_into_permanent_cash(db):
    pay(db, "first")
    with db.begin() as session:
        debit = charge_ai(session, 991, "40", request_id="late", now=AT)
        refund_ai(
            session,
            991,
            debit.id,
            "40",
            request_id="late-release",
            now=AT + timedelta(days=31),
        )
        assert balances(session, 991, AT + timedelta(days=31))["cash"] == 100
        assert balances(session, 991, AT + timedelta(days=31))["membership"] == 0


def test_membership_refund_only_revokes_its_unspent_grant(db):
    pay(db, "first")
    with db.begin() as session:
        charge_ai(session, 991, "20", request_id="use", now=AT)
        assert revoke_membership(session, 991, "first", AT + timedelta(days=1))
        assert revoke_membership(session, 991, "first", AT + timedelta(days=1))
        assert balances(session, 991, AT + timedelta(days=1)) == {
            "cash": Decimal(100),
            "membership": Decimal(0),
            "ai_available": Decimal(100),
        }


def test_order_snapshot_survives_catalog_change_and_rejects_payload_reuse(db):
    body = order(db, "frozen")
    with db.begin() as session:
        plan = session.get(models.PlanTemplate, "test_l2")
        plan.price = 999
        plan.membership_contract_json = json.dumps(terms(2, 99900))
    with patch("modstore_server.payment_fulfilment.datetime") as clock:
        clock.now.return_value = AT
        fulfill_order_atomic("frozen", body, db)
    with db.begin() as session:
        assert balances(session, 991, AT)["membership"] == 38
    body["membership_contract"]["approval_ref"] = "changed"
    with pytest.raises(ValueError, match="different payload"):
        fulfill_order_atomic("frozen", body, db)


def test_commit_failure_rolls_back_period_grant_and_receipt(db):
    body = order(db, "rollback")

    class Failing(Session):
        def commit(self):
            self.flush()
            raise RuntimeError("synthetic failure")

    with pytest.raises(RuntimeError, match="synthetic"):
        fulfill_order_atomic(
            "rollback", body, sessionmaker(bind=db.kw["bind"], class_=Failing)
        )
    with db() as session:
        assert session.query(models.UserPlan).count() == 0
        assert session.query(models.Transaction).count() == 0
        assert session.query(models.PaymentFulfilmentReceipt).count() == 0


def test_concurrent_paid_callbacks_only_grant_one_period(db):
    body = order(db, "concurrent")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: fulfill_order_atomic("concurrent", body, db), range(2)))
    with db() as session:
        assert session.query(models.UserPlan).count() == 1
        assert (
            session.query(models.Transaction)
            .filter_by(txn_type="membership_allowance")
            .count()
            == 1
        )


def test_reordered_json_replay_keeps_original_receipt(db):
    body = pay(db, "reordered")
    body["membership_contract"] = dict(
        reversed(list(body["membership_contract"].items()))
    )
    fulfill_order_atomic("reordered", body, db)
    with db() as session:
        assert session.query(models.PaymentFulfilmentReceipt).count() == 1


def test_rights_require_current_owner_period_and_matching_entitlement(db):
    pay(db, "first")
    pay(db, "renew", at=AT + timedelta(days=10))
    with db.begin() as session:
        current = (
            session.query(models.UserPlan).filter_by(source_order_id="first").one()
        )
        future = session.query(models.UserPlan).filter_by(source_order_id="renew").one()
        verified = membership_rights(session, 991, current, now=AT)
        assert verified == dict(
            subscription_level=2,
            contract_version="xcagi.membership.v1",
            authorization_status="active",
            owner_user_id=991,
            source_order_id="first",
            valid_from="2026-01-01T12:00:00Z",
            valid_until="2026-01-31T12:00:00Z",
        )
        assert (
            membership_rights(session, 992, current, now=AT)["subscription_level"]
            is None
        )
        assert (
            membership_rights(session, 991, future, now=AT)["subscription_level"]
            is None
        )
        assert (
            membership_rights(session, 991, current, now=AT + timedelta(days=30))[
                "subscription_level"
            ]
            is None
        )
        entitlement = (
            session.query(models.Entitlement).filter_by(source_order_id="first").one()
        )
        entitlement.is_active = False
        assert (
            membership_rights(session, 991, current, now=AT)["authorization_status"]
            == "unverified"
        )


def test_legacy_name_never_assigns_a_subscription_level(db):
    pay(db, "legacy", "plan_basic")
    with db() as session:
        row = session.query(models.UserPlan).one()
        assert (
            membership_rights(session, 991, row, now=AT)["authorization_status"]
            == "legacy"
        )
        assert (
            membership_rights(session, 991, row, now=AT)["subscription_level"] is None
        )


def test_revoked_inflight_allowance_cannot_be_restored(db):
    pay(db, "first")
    with db.begin() as session:
        debit = charge_ai(session, 991, "40", request_id="held", now=AT)
        session.query(models.UserPlan).filter_by(
            source_order_id="first"
        ).one().is_active = False
        refund_ai(
            session,
            991,
            debit.id,
            "40",
            request_id="release",
            now=AT + timedelta(days=1),
        )
        assert balances(session, 991, AT + timedelta(days=1))["cash"] == 100
        assert balances(session, 991, AT + timedelta(days=1))["membership"] == 0


def test_client_terms_cannot_override_server_approved_catalog(db):
    forged = SignCheckoutBody(
        plan_id="test_l2",
        total_amount="0.01",
        approved=True,
        level=6,
        membership_contract=terms(6, 1),
    )
    assert "membership_contract" not in forged.model_dump()
    with db() as session:
        fields = _resolve_checkout_fields(session, forged, user_id=991)
        assert Decimal(str(fields[1])) == 19
        contract = quote_membership(
            session, 991, session.get(models.PlanTemplate, "test_l2"), now=AT
        )
        assert contract["level"] == 2
        assert contract["charged_cents"] == 1900


def test_concurrent_consumption_and_refund_serialize_original_sources(db):
    pay(db, "first")

    def consume():
        with db.begin() as session:
            charge_ai(session, 991, "10", request_id="concurrent-use", now=AT)

    def revoke():
        with db.begin() as session:
            revoke_membership(session, 991, "first", AT)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for result in [pool.submit(consume), pool.submit(revoke)]:
            result.result()
    with db.begin() as session:
        actual = balances(session, 991, AT)
        assert actual["membership"] == 0
        assert actual["cash"] in {Decimal(90), Decimal(100)}
        assert (
            session.query(models.Transaction)
            .filter_by(txn_type="llm_wallet_charge")
            .count()
            == 1
        )


def test_versioned_period_cannot_enter_unapproved_automatic_debit(db, monkeypatch):
    from fastapi import HTTPException
    from modstore_server import subscription_renewer as renewer

    pay(db, "first")
    monkeypatch.setattr(renewer, "get_session_factory", lambda: db)
    with db() as session:
        user = session.get(models.User, 991)
        period = session.query(models.UserPlan).one()
        with pytest.raises(HTTPException) as rejected:
            renewer.patch_auto_renew(renewer.AutoRenewDTO(auto_renew=True), user)
        assert rejected.value.status_code == 409
        with pytest.raises(ValueError, match="explicit checkout"):
            renewer._renew_one(session, period, AT)
        assert session.query(models.Wallet).one().balance == 100


def test_refund_projection_failure_replays_committed_ledger_once(db, monkeypatch):
    from modstore_server.api import payment_account_routes as routes
    from modstore_server.payment_common import RefundDTO

    body = pay(db, "refundable")
    monkeypatch.setattr(routes, "get_session_factory", lambda: db)
    monkeypatch.setattr(routes.payment_orders, "find", lambda _: body)
    updates = []

    def project(*args, **kwargs):
        updates.append(kwargs)
        if len(updates) == 1:
            raise OSError("synthetic projection failure")

    monkeypatch.setattr(routes.payment_orders, "merge_fields", project)
    admin = models.User(id=1000, username="admin", is_admin=True)
    with pytest.raises(OSError, match="projection"):
        routes.api_payment_refund(RefundDTO(out_trade_no="refundable"), admin)
    assert routes.api_payment_refund(RefundDTO(out_trade_no="refundable"), admin) == {
        "ok": True
    }
    with db() as session:
        assert session.query(models.Wallet).one().balance == 100
        refunds = session.query(models.Transaction).filter_by(txn_type="refund").all()
        assert len(refunds) == 1
        assert refunds[0].amount == 0
        assert not session.query(models.UserPlan).one().is_active


@pytest.mark.parametrize(
    "change",
    [
        {"approved": False},
        {"level": True},
        {"monthly_price_cents": 19.5},
        {"period_days": 31},
        {"allowance_multiplier": 1},
        {"approval_ref": ""},
    ],
)
def test_unapproved_or_unsupported_terms_cannot_create_checkout(db, change):
    with db.begin() as session:
        plan = session.get(models.PlanTemplate, "test_l2")
        plan.membership_contract_json = json.dumps({**terms(), **change})
        with pytest.raises(Exception, match="unsupported"):
            _resolve_checkout_fields(
                session, SignCheckoutBody(plan_id="test_l2"), user_id=991
            )


def _original_admin_credit(db, monkeypatch):
    from modstore_server.api import market_routes, market_routes_merged

    monkeypatch.delenv("PAYMENT_BACKEND", raising=False)
    monkeypatch.setattr(market_routes, "get_session_factory", lambda: db)
    return lambda: market_routes_merged.api_admin_credit_user_wallet(
        991,
        market_routes_merged.AdminSelfCreditDTO(amount=50),
        models.User(id=1000, username="synthetic-admin", is_admin=True),
    )


def test_original_admin_credit_is_not_overwritten_by_cached_wallet(db, monkeypatch):
    credit = _original_admin_credit(db, monkeypatch)
    with db() as session:
        cached = session.query(models.Wallet).filter_by(user_id=991).one()
        assert cached.balance == 100
        assert credit()["balance"] == "150.00"
        charge_ai(session, 991, "10", request_id="after-admin-credit", now=AT)
        session.commit()
    with db() as session:
        assert session.query(models.Wallet).one().balance == 140
        assert {row.txn_type for row in session.query(models.Transaction)} == {
            "admin_credit",
            "llm_wallet_charge",
        }


def test_preflight_projects_next_cycle_without_minting_or_mutating_it(db):
    pay(db, "first")
    pay(db, "renew", at=AT + timedelta(days=10))
    with db() as session:
        expected = {
            "cash": Decimal(100),
            "membership": Decimal(38),
            "ai_available": Decimal(138),
        }
        assert preview_balances(session, 991, AT + timedelta(days=31)) == expected
        assert not session.new and not session.dirty
        assert (
            session.query(models.Transaction)
            .filter_by(txn_type="membership_allowance")
            .count()
            == 1
        )
        assert balances(session, 991, AT + timedelta(days=31)) == expected


@pytest.mark.asyncio
async def test_original_llm_wait_does_not_lock_recharge_or_flush_caller_work(
    db, monkeypatch
):
    from modstore_server import llm_chat_proxy, llm_key_resolver
    from modstore_server.services.llm import chat_dispatch_via_session

    credit = _original_admin_credit(db, monkeypatch)
    monkeypatch.setattr(
        llm_key_resolver, "resolve_api_key", lambda *_: ("synthetic", "test")
    )
    entered, release = asyncio.Event(), asyncio.Event()
    statements = []

    def observe(_conn, _cursor, statement, *_args):
        statements.append(statement)

    async def model(*_args, **_kwargs):
        entered.set()
        await release.wait()
        return {"ok": False, "error": "synthetic model cancellation"}

    monkeypatch.setattr(llm_chat_proxy, "chat_dispatch", model)
    engine = db.kw["bind"]
    event.listen(engine, "before_cursor_execute", observe)
    try:
        with db() as session:
            pending = models.User(
                id=993, username="uncommitted-business", password_hash="unused"
            )
            session.add(pending)
            call = asyncio.create_task(
                chat_dispatch_via_session(session, 991, "synthetic", "test", [])
            )
            recharge = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                assert all(
                    not sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                    for sql in statements
                )
                assert pending in session.new
                recharge = asyncio.create_task(asyncio.to_thread(credit))
                assert (await asyncio.wait_for(asyncio.shield(recharge), 2))[
                    "balance"
                ] == "150.00"
                assert not call.done()
                with db() as verifier:
                    assert verifier.get(models.User, 993) is None
                assert pending in session.new
            finally:
                release.set()
                await call
                session.rollback()
                if recharge is not None:
                    await asyncio.wait_for(recharge, 5)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
