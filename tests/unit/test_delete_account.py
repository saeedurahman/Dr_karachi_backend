"""
Unit and integration tests for Patient Account Deletion (Google Play User Data policy).

Covers:
1. Happy path: anonymization, deactivation, soft delete, stock & slot release,
   cancellation of safe pending records, refresh token revocation, OTP invalidation,
   PII / cart removal, WhatsApp marketing opt-out, report access blocked.
2. Wrong password: 400 Bad Request (counted by rate limiter).
3. Staff role blocked: 403 Forbidden for staff / doctor / admin roles.
4. Active-order blocked: 409 Conflict if out_for_delivery or processing.
5. Active lab booking blocked: 409 Conflict if sample_collected.
6. Records retained: historical records remain in DB.
7. Re-registration with same phone works: original phone can register fresh account.
8. Tokens revoked: old refresh/access tokens rejected after deletion.
9. Admin lists don't crash: historical orders/bookings render with 'Deleted User'.
"""
from __future__ import annotations

import random
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.appointment import Appointment, AppointmentStatus
from app.models.branch import Branch
from app.models.cart import CartItem
from app.models.doctor import Doctor
from app.models.lab_booking import CollectionType, LabBooking, LabBookingStatus
from app.models.lab_report import LabReport, ReportFileType
from app.models.lab_test import LabTest
from app.models.order import Order, OrderItem, OrderStatus, PaymentMethod
from app.models.password_reset_otp import PasswordResetOtp
from app.models.product import BranchStock, Product
from app.models.refresh_token import RefreshToken
from app.models.user import User, UserRole
from app.models.whatsapp_broadcast import (
    BroadcastRecipientStatus,
    BroadcastStatus,
    WhatsAppBroadcast,
    WhatsAppBroadcastRecipient,
)
from app.models.whatsapp_consent import WhatsAppConsent
from app.utils.limiter import limiter
from app.utils.report_security import generate_report_access_token
from app.utils.security import (
    create_access_token,
    generate_refresh_token,
    hash_otp,
    hash_password,
)
from tests.conftest import create_user_helper


def _random_phone() -> str:
    return f"+92300{random.randint(1000000, 9999999)}"


@pytest.fixture(autouse=True)
def _reset_limiter():
    limiter.reset()
    yield
    limiter.reset()


async def _create_test_branch(db: AsyncSession, name: str = "Test Branch") -> Branch:
    branch = Branch(
        id=uuid.uuid4(),
        name=name,
        city="Karachi",
        address="123 Test St",
        phone="+923001112233",
        working_hours={"mon": "09:00-18:00"},
        services=["consultations", "pharmacy", "lab"],
        is_active=True,
    )
    db.add(branch)
    await db.flush()
    return branch


async def _create_test_product_with_stock(
    db: AsyncSession, branch_id: uuid.UUID, initial_stock: int = 10
) -> tuple[Product, BranchStock]:
    prod = Product(
        id=uuid.uuid4(),
        name="Panadol 500mg",
        sku=f"PAN-{uuid.uuid4().hex[:6]}",
        price=50.0,
        discount_percent=0.0,
        is_active=True,
    )
    db.add(prod)
    await db.flush()

    bs = BranchStock(
        id=uuid.uuid4(),
        product_id=prod.id,
        branch_id=branch_id,
        stock=initial_stock,
    )
    db.add(bs)
    await db.flush()
    return prod, bs


async def _create_test_doctor(db: AsyncSession) -> tuple[Doctor, User]:
    doc_user, _ = await create_user_helper(db, role=UserRole.doctor)
    doctor = Doctor(
        id=uuid.uuid4(),
        user_id=doc_user.id,
        specialization="General Physician",
        qualification="MBBS",
        consultation_fee=1500.0,
        is_active=True,
    )
    db.add(doctor)
    await db.flush()
    return doctor, doc_user


async def _create_test_lab_test(db: AsyncSession, branch_id: uuid.UUID) -> LabTest:
    lab_test = LabTest(
        id=uuid.uuid4(),
        name="Complete Blood Count",
        code=f"CBC-{uuid.uuid4().hex[:6]}",
        price=Decimal("1200.00"),
        branch_id=branch_id,
        is_active=True,
    )
    db.add(lab_test)
    await db.flush()
    return lab_test


# ── 1. Happy Path ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_delete_account_happy_path(
    async_client: AsyncClient, db_session: AsyncSession
):
    """Happy path: deletes account, anonymizes PII, cancels pending records, releases stock & slot."""
    branch = await _create_test_branch(db_session, name="Happy Branch")
    product, bs = await _create_test_product_with_stock(db_session, branch.id, initial_stock=5)
    doctor, _ = await _create_test_doctor(db_session)
    lab_test = await _create_test_lab_test(db_session, branch.id)

    # 1. Create Patient
    plain_password = "StrongPassword123!"
    patient_id = uuid.uuid4()
    patient_phone = _random_phone()
    patient_email = f"patient_{uuid.uuid4().hex[:6]}@example.com"
    patient = User(
        id=patient_id,
        full_name="Original Patient Name",
        phone=patient_phone,
        email=patient_email,
        hashed_password=hash_password(plain_password),
        role=UserRole.patient,
        branch_id=branch.id,
        is_active=True,
    )
    db_session.add(patient)
    await db_session.flush()

    access_token, _ = create_access_token(str(patient.id), patient.role.value)
    raw_refresh, refresh_hash = generate_refresh_token()
    refresh_rec = RefreshToken(
        id=uuid.uuid4(),
        user_id=patient.id,
        token_hash=refresh_hash,
        expires_at=datetime.now(UTC) + timedelta(days=7),
    )
    db_session.add(refresh_rec)

    # 2. Add pending order (stock decremented to 3, so when cancelled it should return to 5)
    bs.stock = 3
    order = Order(
        id=uuid.uuid4(),
        patient_id=patient.id,
        branch_id=branch.id,
        subtotal=100.0,
        discount_amount=0.0,
        platform_fee=0.0,
        delivery_charges=0.0,
        grand_total=100.0,
        status=OrderStatus.pending,
        payment_method=PaymentMethod.cod,
    )
    db_session.add(order)
    await db_session.flush()

    order_item = OrderItem(
        id=uuid.uuid4(),
        order_id=order.id,
        product_id=product.id,
        product_name_snapshot=product.name,
        sku_snapshot=product.sku,
        price_snapshot=product.price,
        quantity=2,
    )
    db_session.add(order_item)

    # 3. Add pending lab booking
    booking = LabBooking(
        id=uuid.uuid4(),
        patient_id=patient.id,
        test_id=lab_test.id,
        branch_id=branch.id,
        collection_type=CollectionType.clinic_visit,
        preferred_date=date.today() + timedelta(days=2),
        time_slot="10:00-11:00",
        status=LabBookingStatus.pending,
        total_price=Decimal("1200.00"),
    )
    db_session.add(booking)

    # 4. Add pending appointment
    appt_slot = datetime.now(UTC) + timedelta(days=1)
    appointment = Appointment(
        id=uuid.uuid4(),
        patient_id=patient.id,
        doctor_id=doctor.id,
        branch_id=branch.id,
        slot_datetime=appt_slot,
        status=AppointmentStatus.pending,
    )
    db_session.add(appointment)

    # 5. Add Cart Item
    cart_item = CartItem(
        id=uuid.uuid4(),
        user_id=patient.id,
        product_id=product.id,
        quantity=1,
    )
    db_session.add(cart_item)

    # 6. Add Password Reset OTP
    otp_rec = PasswordResetOtp(
        id=uuid.uuid4(),
        user_id=patient.id,
        phone=patient_phone,
        otp_hash=hash_otp("123456"),
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    db_session.add(otp_rec)

    # 7. Add WhatsApp Consent & Broadcast Recipient
    consent = WhatsAppConsent(
        phone=patient_phone.replace("+", ""),
        user_id=patient.id,
        transactional_opt_in=True,
        marketing_opt_in=True,
    )
    db_session.add(consent)

    broadcast = WhatsAppBroadcast(
        id=uuid.uuid4(),
        name="Test Campaign",
        template_key="promo_template",
        created_by=patient.id,
        status=BroadcastStatus.draft,
    )
    db_session.add(broadcast)
    await db_session.flush()

    recipient = WhatsAppBroadcastRecipient(
        id=uuid.uuid4(),
        broadcast_id=broadcast.id,
        phone=patient_phone.replace("+", ""),
        user_id=patient.id,
        status=BroadcastRecipientStatus.pending,
    )
    db_session.add(recipient)

    # 8. Add Lab Report
    report = LabReport(
        id=uuid.uuid4(),
        patient_id=patient.id,
        test_id=lab_test.id,
        file_path="reports/test.pdf",
        file_type=ReportFileType.pdf,
        file_name="test.pdf",
        is_visible=True,
    )
    db_session.add(report)

    await db_session.commit()

    # Call delete account endpoint
    headers = {"Authorization": f"Bearer {access_token}"}
    response = await async_client.post(
        "/api/v1/auth/delete-account",
        headers=headers,
        json={"password": plain_password},
    )

    assert response.status_code == 200
    assert response.json() == {"message": "Account deleted successfully."}

    # Verify Database state
    await db_session.refresh(patient)
    await db_session.refresh(bs)
    await db_session.refresh(order)
    await db_session.refresh(booking)
    await db_session.refresh(appointment)
    await db_session.refresh(refresh_rec)
    await db_session.refresh(otp_rec)
    await db_session.refresh(consent)
    await db_session.refresh(report)

    # User anonymized & deactivated
    assert patient.full_name == "Deleted User"
    assert patient.email is None
    assert patient.phone.startswith("del_")
    assert len(patient.phone) <= 20
    assert patient.is_active is False
    assert patient.deleted_at is not None
    assert patient.branch_id is None

    # Cart cleared
    cart_items = (
        await db_session.execute(select(CartItem).where(CartItem.user_id == patient.id))
    ).scalars().all()
    assert len(cart_items) == 0

    # Stock released
    assert bs.stock == 5  # Restored from 3 to 5 (quantity 2)

    # Order cancelled
    assert order.status == OrderStatus.cancelled
    assert "Cancelled" in (order.notes or "")

    # Lab booking cancelled
    assert booking.status == LabBookingStatus.cancelled

    # Appointment cancelled & slot released
    assert appointment.status == AppointmentStatus.cancelled
    assert appointment.cancellation_reason == "Account deleted by patient"

    # Refresh tokens revoked
    assert refresh_rec.is_revoked is True
    assert refresh_rec.revoked_at is not None

    # Password reset OTP invalidated
    assert otp_rec.used_at is not None

    # WhatsApp consent marketing_opt_in=False
    assert consent.marketing_opt_in is False
    assert consent.transactional_opt_in is False
    assert consent.opt_out_at is not None

    # Broadcast queue recipient deleted
    updated_recipients = (
        await db_session.execute(
            select(WhatsAppBroadcastRecipient).where(WhatsAppBroadcastRecipient.id == recipient.id)
        )
    ).scalars().all()
    assert len(updated_recipients) == 0

    # Lab report is_visible is False
    assert report.is_visible is False


# ── 2. Wrong Password ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_delete_account_wrong_password(
    async_client: AsyncClient, db_session: AsyncSession
):
    """Wrong password returns 400 Bad Request with generic mismatch message."""
    user, headers = await create_user_helper(db_session, role=UserRole.patient)

    res = await async_client.post(
        "/api/v1/auth/delete-account",
        headers=headers,
        json={"password": "CompletelyWrongPassword!"},
    )

    assert res.status_code == 400
    assert res.json()["detail"] == "Incorrect password."

    # Verify user remains untouched & active
    await db_session.refresh(user)
    assert user.is_active is True
    assert user.deleted_at is None
    assert user.full_name != "Deleted User"


# ── 3. Staff Role Blocked ─────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role",
    [
        UserRole.pharmacy_staff,
        UserRole.lab_staff,
        UserRole.doctor,
        UserRole.branch_manager,
        UserRole.super_admin,
    ],
)
async def test_delete_account_staff_role_blocked(
    async_client: AsyncClient, db_session: AsyncSession, role: UserRole
):
    """Staff/doctor/admin roles get 403 Forbidden with clear message."""
    staff_user, headers = await create_user_helper(db_session, role=role)

    res = await async_client.post(
        "/api/v1/auth/delete-account",
        headers=headers,
        json={"password": "Password123!"},
    )

    assert res.status_code == 403
    assert "Only patient accounts can be deleted" in res.json()["detail"]

    # Verify account remains active
    await db_session.refresh(staff_user)
    assert staff_user.is_active is True
    assert staff_user.deleted_at is None


# ── 4. Active Order Blocked ───────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order_status",
    [OrderStatus.out_for_delivery, OrderStatus.processing],
)
async def test_delete_account_active_order_blocked(
    async_client: AsyncClient, db_session: AsyncSession, order_status: OrderStatus
):
    """Users with orders in out_for_delivery or processing are blocked with 409."""
    patient, headers = await create_user_helper(db_session, role=UserRole.patient)

    order = Order(
        id=uuid.uuid4(),
        patient_id=patient.id,
        subtotal=500.0,
        discount_amount=0.0,
        platform_fee=0.0,
        delivery_charges=0.0,
        grand_total=500.0,
        status=order_status,
        payment_method=PaymentMethod.cod,
    )
    db_session.add(order)
    await db_session.commit()

    res = await async_client.post(
        "/api/v1/auth/delete-account",
        headers=headers,
        json={"password": "Password123!"},
    )

    assert res.status_code == 409
    assert "in progress" in res.json()["detail"].lower()

    # Verify user remains active
    await db_session.refresh(patient)
    assert patient.is_active is True
    assert patient.deleted_at is None


# ── 5. Active Lab Booking Blocked ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_delete_account_active_lab_booking_blocked(
    async_client: AsyncClient, db_session: AsyncSession
):
    """Users with a lab booking with sample_collected (already being processed) are blocked with 409."""
    branch = await _create_test_branch(db_session, name="Lab Branch")
    lab_test = await _create_test_lab_test(db_session, branch.id)
    patient, headers = await create_user_helper(db_session, role=UserRole.patient)

    booking = LabBooking(
        id=uuid.uuid4(),
        patient_id=patient.id,
        test_id=lab_test.id,
        branch_id=branch.id,
        collection_type=CollectionType.home_sampling,
        preferred_date=date.today(),
        time_slot="09:00-10:00",
        status=LabBookingStatus.sample_collected,
        total_price=Decimal("1500.00"),
    )
    db_session.add(booking)
    await db_session.commit()

    res = await async_client.post(
        "/api/v1/auth/delete-account",
        headers=headers,
        json={"password": "Password123!"},
    )

    assert res.status_code == 409
    assert "already being processed" in res.json()["detail"].lower()

    # Verify user remains active
    await db_session.refresh(patient)
    assert patient.is_active is True
    assert patient.deleted_at is None


# ── 6. Records Retained & Admin Lists Don't Crash ──────────────────────────────

@pytest.mark.asyncio
async def test_records_retained_and_admin_lists_render(
    async_client: AsyncClient, db_session: AsyncSession
):
    """Historical records (delivered orders, completed bookings, reports) are retained and admin lists show 'Deleted User'."""
    branch = await _create_test_branch(db_session, name="History Branch")
    product, _ = await _create_test_product_with_stock(db_session, branch.id)
    lab_test = await _create_test_lab_test(db_session, branch.id)
    doctor, _ = await _create_test_doctor(db_session)
    admin_user, admin_headers = await create_user_helper(db_session, role=UserRole.super_admin)

    # Patient with historical records
    patient, patient_headers = await create_user_helper(db_session, role=UserRole.patient)

    # 1. Delivered order
    order = Order(
        id=uuid.uuid4(),
        patient_id=patient.id,
        branch_id=branch.id,
        subtotal=200.0,
        discount_amount=0.0,
        platform_fee=0.0,
        delivery_charges=0.0,
        grand_total=200.0,
        status=OrderStatus.delivered,
        payment_method=PaymentMethod.cod,
    )
    db_session.add(order)
    await db_session.flush()

    order_item = OrderItem(
        id=uuid.uuid4(),
        order_id=order.id,
        product_id=product.id,
        product_name_snapshot=product.name,
        sku_snapshot=product.sku,
        price_snapshot=product.price,
        quantity=1,
    )
    db_session.add(order_item)

    # 2. Completed lab booking
    booking = LabBooking(
        id=uuid.uuid4(),
        patient_id=patient.id,
        test_id=lab_test.id,
        branch_id=branch.id,
        collection_type=CollectionType.clinic_visit,
        preferred_date=date.today() - timedelta(days=5),
        time_slot="10:00-11:00",
        status=LabBookingStatus.completed,
        total_price=Decimal("1200.00"),
    )
    db_session.add(booking)

    # 3. Completed appointment
    appointment = Appointment(
        id=uuid.uuid4(),
        patient_id=patient.id,
        doctor_id=doctor.id,
        branch_id=branch.id,
        slot_datetime=datetime.now(UTC) - timedelta(days=2),
        status=AppointmentStatus.completed,
    )
    db_session.add(appointment)

    # 4. Lab report
    report = LabReport(
        id=uuid.uuid4(),
        patient_id=patient.id,
        test_id=lab_test.id,
        file_path="reports/history.pdf",
        file_type=ReportFileType.pdf,
        file_name="history.pdf",
        is_visible=True,
    )
    db_session.add(report)
    await db_session.commit()

    # Delete the patient account
    res = await async_client.post(
        "/api/v1/auth/delete-account",
        headers=patient_headers,
        json={"password": "Password123!"},
    )
    assert res.status_code == 200

    # Verify records remain in DB
    await db_session.refresh(order)
    await db_session.refresh(booking)
    await db_session.refresh(appointment)
    await db_session.refresh(report)

    assert order is not None
    assert booking is not None
    assert appointment is not None
    assert report is not None

    # Test Admin Endpoints render without crashing and display "Deleted User"
    # Admin Orders List
    orders_res = await async_client.get("/api/v1/pharmacy/orders/", headers=admin_headers)
    assert orders_res.status_code == 200
    orders_data = orders_res.json()["items"]
    matched_order = next((o for o in orders_data if o["id"] == str(order.id)), None)
    assert matched_order is not None
    assert matched_order["patient_name"] == "Deleted User"

    # Admin Lab Bookings List
    bookings_res = await async_client.get(
        "/api/v1/lab-tests/bookings", headers=admin_headers
    )
    assert bookings_res.status_code == 200
    bookings_data = bookings_res.json()["items"]
    matched_booking = next((b for b in bookings_data if b["id"] == str(booking.id)), None)
    assert matched_booking is not None
    assert matched_booking["patient_name"] == "Deleted User"

    # Admin Appointments List
    appts_res = await async_client.get(
        "/api/v1/appointments", headers=admin_headers
    )
    assert appts_res.status_code == 200
    appts_data = appts_res.json()["items"]
    matched_appt = next((a for a in appts_data if a["id"] == str(appointment.id)), None)
    assert matched_appt is not None
    assert matched_appt["patient"]["full_name"] == "Deleted User"

    # Admin Lab Reports List
    reports_res = await async_client.get(
        "/api/v1/lab-reports/admin", headers=admin_headers
    )
    assert reports_res.status_code == 200
    reports_data = reports_res.json()["items"]
    matched_report = next((r for r in reports_data if r["id"] == str(report.id)), None)
    assert matched_report is not None
    assert matched_report["patient_name"] == "Deleted User"


# ── 7. Re-Registration With Same Phone & Old Phone Login Fails ─────────────────

@pytest.mark.asyncio
async def test_re_registration_with_same_phone_and_login_fails(
    async_client: AsyncClient, db_session: AsyncSession
):
    """Old phone fails login with 401 generic, but can re-register a new account."""
    phone = _random_phone()
    initial_password = "OldPassword123!"

    # 1. Register initial patient
    reg_res = await async_client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Old Account Holder",
            "phone": phone,
            "password": initial_password,
        },
    )
    assert reg_res.status_code == 201
    auth_token = reg_res.json()["access_token"]

    # 2. Delete initial patient
    del_res = await async_client.post(
        "/api/v1/auth/delete-account",
        headers={"Authorization": f"Bearer {auth_token}"},
        json={"password": initial_password},
    )
    assert del_res.status_code == 200

    # 3. Login with old phone must fail with generic 401
    login_res = await async_client.post(
        "/api/v1/auth/login",
        json={"phone": phone, "password": initial_password},
    )
    assert login_res.status_code == 401
    assert login_res.json()["detail"] == "Incorrect phone number or password."

    # 4. Re-register with the exact same phone number
    new_password = "BrandNewPassword123!"
    re_reg_res = await async_client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "New Account Holder",
            "phone": phone,
            "password": new_password,
        },
    )
    assert re_reg_res.status_code == 201
    new_user_data = re_reg_res.json()["user"]
    assert new_user_data["full_name"] == "New Account Holder"
    assert new_user_data["phone"] == phone

    # 5. Login with new credentials succeeds
    new_login_res = await async_client.post(
        "/api/v1/auth/login",
        json={"phone": phone, "password": new_password},
    )
    assert new_login_res.status_code == 200
    assert "access_token" in new_login_res.json()


# ── 8. Tokens Revoked & Report Access Blocked ─────────────────────────────────

@pytest.mark.asyncio
async def test_tokens_revoked_and_report_access_blocked(
    async_client: AsyncClient, db_session: AsyncSession
):
    """Old access and refresh tokens are revoked; public report link is blocked."""
    branch = await _create_test_branch(db_session)
    lab_test = await _create_test_lab_test(db_session, branch.id)

    phone = _random_phone()
    password = "MyPassword123!"

    reg_res = await async_client.post(
        "/api/v1/auth/register",
        json={"full_name": "Report User", "phone": phone, "password": password},
    )
    assert reg_res.status_code == 201
    access_token = reg_res.json()["access_token"]
    refresh_token = reg_res.json()["refresh_token"]
    user_id = uuid.UUID(reg_res.json()["user"]["id"])

    # Create a report for this user and generate a public token
    report = LabReport(
        id=uuid.uuid4(),
        patient_id=user_id,
        test_id=lab_test.id,
        file_path="reports/secure.pdf",
        file_type=ReportFileType.pdf,
        file_name="secure.pdf",
        is_visible=True,
    )
    db_session.add(report)
    await db_session.commit()

    report_token = generate_report_access_token(report.id, user_id, ttl_hours=24)

    # Delete the account
    del_res = await async_client.post(
        "/api/v1/auth/delete-account",
        headers={"Authorization": f"Bearer {access_token}"},
        json={"password": password},
    )
    assert del_res.status_code == 200

    # 1. Calling /refresh with old refresh_token must fail
    refresh_res = await async_client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": refresh_token},
    )
    assert refresh_res.status_code == 401

    # 2. Calling /me with old access_token must fail
    me_res = await async_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert me_res.status_code == 401

    # 3. Accessing lab report public link must return 404
    link_res = await async_client.get(
        f"/api/v1/lab-reports/access/{report_token}",
        follow_redirects=False,
    )
    assert link_res.status_code == 404
