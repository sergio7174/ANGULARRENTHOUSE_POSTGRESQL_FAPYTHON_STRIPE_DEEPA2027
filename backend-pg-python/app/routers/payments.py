# backend-pg-python/app/routers/payments.py
from datetime import datetime, timezone
import os
from typing import Any

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import cast, or_, select, String, text
from sqlalchemy.orm import Session
import stripe
from stripe import SignatureVerificationError

from app.db.db import get_db
from app.models.models import House

load_dotenv()

router = APIRouter(prefix="/api/payments", tags=["payments"])

STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "").strip()
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
CLIENT_URL = os.getenv("CLIENT_URL", "http://localhost:4200").rstrip("/")

if STRIPE_SECRET_KEY:
    stripe.api_key = STRIPE_SECRET_KEY


class CreateCheckoutSessionPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    bookingId: str | int | None = None


def parse_positive_int_id(raw_id: Any) -> int | None:
    if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
        return None
    trimmed = str(raw_id).strip()
    if not trimmed.isdigit():
        return None
    parsed = int(trimmed)
    return parsed if parsed > 0 else None


def _build_payment_record(session_id: str, timestamp: datetime) -> dict[str, Any]:
    return {
        "stripe_session_id": session_id,
        "last_payment_status": "Completed",
        "payment_status": "paid",
        "last_payment_date": timestamp,
        "paid_at": timestamp,
        "updated_at": timestamp,
    }


def _update_booking_payment_record(
    db: Session,
    session_id: str,
    booking_id_raw: Any = None,
    timestamp: datetime | None = None,
) -> int:
    paid_ts = timestamp or datetime.now(timezone.utc)
    record = _build_payment_record(session_id=session_id, timestamp=paid_ts)
    parsed_booking_id = parse_positive_int_id(booking_id_raw)

    print("Im at routes/payments - line 67 -  _update_booking_payment_record - paid_ts: ",{paid_ts} )
    print("Im at routes/payments - line 68 -  _update_booking_payment_record - parsed_booking_id : ",{parsed_booking_id} )
    

    if parsed_booking_id is not None:
        print("Im at routes/payments - line 72 -  if parsed_booking_id is not None: ",{parsed_booking_id} )
        updated_by_id = db.execute(
            text(
                """
                UPDATE booking_details
                SET stripe_session_id = :stripe_session_id,
                    last_payment_status = CAST(:last_payment_status AS last_payment_status),
                    payment_status = CAST(:payment_status AS payment_status),
                    last_payment_date = :last_payment_date,
                    paid_at = :paid_at,
                    updated_at = :updated_at
                WHERE id = :booking_id
                RETURNING id
                """
            ),
            {**record, "booking_id": parsed_booking_id},
        ).fetchall()
        if len(updated_by_id) > 0:
            return len(updated_by_id)

    updated_by_session = db.execute(
        
        text(
            """
            UPDATE booking_details
            SET stripe_session_id = :stripe_session_id,
                last_payment_status = CAST(:last_payment_status AS last_payment_status),
                payment_status = CAST(:payment_status AS payment_status),
                last_payment_date = :last_payment_date,
                paid_at = :paid_at,
                updated_at = :updated_at
            WHERE stripe_session_id = :stripe_session_id
            RETURNING id
            """
        ),
        record,
    ).fetchall()
    print("Im at routes/payments - line 110 -  len(updated_by_session)  ",{len(updated_by_session) } )
    return len(updated_by_session)
    

# Create Stripe Checkout Session for a tenant's booking
@router.post("/create-checkout-session")
async def create_checkout_session(
    payload: CreateCheckoutSessionPayload, db: Session = Depends(get_db)
):
    try:
        if not STRIPE_SECRET_KEY:
            return JSONResponse(
                status_code=500,
                content={"message": "STRIPE_SECRET_KEY is not configured"},
            )

        booking_id = payload.bookingId
        if booking_id is None or booking_id == "":
            return JSONResponse(
                status_code=400,
                content={"message": "bookingId is required"},
            )

        requested_id = parse_positive_int_id(booking_id)
        if not requested_id:
            return JSONResponse(
                status_code=400,
                content={"message": "bookingId must be a valid positive integer"},
            )

        target_booking = (
            db.execute(
                text(
                    """
                    SELECT *
                    FROM booking_details
                    WHERE id = :booking_id
                    LIMIT 1
                    """
                ),
                {"booking_id": requested_id},
            )
            .mappings()
            .first()
        )

        if target_booking is None:
            target_booking = (
                db.execute(
                    text(
                        """
                        SELECT *
                        FROM booking_details
                        WHERE tenant_id = :tenant_id
                        ORDER BY booked_at DESC
                        LIMIT 1
                        """
                    ),
                    {"tenant_id": requested_id},
                )
                .mappings()
                .first()
            )

        if target_booking is None:
            return JSONResponse(
                status_code=404,
                content={"message": "Booking not found"},
            )

        target_booking = dict(target_booking)

        house: House | None = None
        if target_booking.get("house_id") is not None:
            house = db.scalars(
                select(House).where(House.id == target_booking["house_id"]).limit(1)
            ).first()

        nightly_rate = (
            (house.rent_price if house and house.rent_price is not None else None)
            or target_booking.get("rent_price")
            or target_booking.get("initial_amount_to_pay")
            or 100
        )

        unit_amount_cents = round(float(nightly_rate) * 100)

        house_label = (
            (house.house_code if house and house.house_code else None)
            or target_booking.get("house_code")
            or target_booking.get("house_id")
            or target_booking["id"]
        )

        session = stripe.checkout.Session.create(
            mode="payment",
            line_items=[
                {
                    "price_data": {
                        "currency": "usd",
                        "product_data": {
                            "name": f"House Booking ({house_label})",
                        },
                        "unit_amount": unit_amount_cents,
                    },
                    "quantity": 1,
                }
            ],
            metadata={
                "bookingId": str(target_booking["id"]),
            },
            success_url=f"{CLIENT_URL}/booking/success?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{CLIENT_URL}/booking/cancel?booking_id={target_booking['id']}",
        )

        now_utc = datetime.now(timezone.utc)
        db.execute(
            text(
                """
                UPDATE booking_details
                SET stripe_session_id = :stripe_session_id,
                    last_payment_status = CAST(:last_payment_status AS last_payment_status),
                    payment_status = CAST(:payment_status AS payment_status),
                    paid_at = NULL,
                    updated_at = :updated_at
                WHERE id = :booking_id
                """
            ),
            {
                "stripe_session_id": session.id,
                "last_payment_status": "Pending",
                "payment_status": "unpaid",
                "updated_at": now_utc,
                "booking_id": target_booking["id"],
            },
        )
        db.commit()

        print(
            f"Stripe checkout session created: bookingId={target_booking['id']}, "
            f"tenantId={target_booking.get('tenant_id')}, sessionId={session.id}, "
            f"unitAmountCents={unit_amount_cents}"
        )

        return JSONResponse(
            status_code=200,
            content={"url": session.url, "sessionId": session.id},
        )
    except Exception as exc:
        db.rollback()
        print(f"Stripe checkout error: {exc}")
        return JSONResponse(
            status_code=500,
            content={"message": "Failed to create checkout session"},
        )


@router.post("/webhook")
async def stripe_webhook(
    request: Request,
    db: Session = Depends(get_db),
    stripe_signature: str | None = Header(default=None, alias="Stripe-Signature"),
):
    if not STRIPE_WEBHOOK_SECRET:
        return JSONResponse(
            status_code=500,
            content={"message": "STRIPE_WEBHOOK_SECRET is not configured"},
        )

    raw_body = await request.body()

    try:
        event = stripe.Webhook.construct_event(
            payload=raw_body,
            sig_header=stripe_signature,
            secret=STRIPE_WEBHOOK_SECRET,
        )
    except ValueError:
        return JSONResponse(status_code=400, content={"message": "Invalid payload"})
    except SignatureVerificationError:
        return JSONResponse(status_code=400, content={"message": "Invalid signature"})

    event_type = event["type"]
    session_obj = event["data"]["object"]

    if event_type in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        if (
            event_type == "checkout.session.async_payment_succeeded"
            or getattr(session_obj, "payment_status", None) == "paid"
        ):
            metadata = getattr(session_obj, "metadata", None)
            session_id = session_obj["id"]
            try:
                updated_rows = _update_booking_payment_record(
                    db=db,
                    session_id=session_id,
                    booking_id_raw=getattr(metadata, "bookingId", None),
                )
                db.commit()
                print(
                    f"[Stripe] Webhook {event_type} updated {updated_rows} row(s) "
                    f"for session={session_id}"
                )
            except Exception as exc:
                db.rollback()
                print(f"Webhook booking update error: {exc}")
                return JSONResponse(
                    status_code=500,
                    content={"message": "Failed to update booking on webhook"},
                )

    return JSONResponse(status_code=200, content={"received": True})


@router.get("/verify-session")
async def verify_session(
    session_id: str = Query(..., min_length=1),
    db: Session = Depends(get_db),
):
    try:
        if not STRIPE_SECRET_KEY:
            return JSONResponse(
                status_code=500,
                content={"message": "STRIPE_SECRET_KEY is not configured"},
            )

        session = stripe.checkout.Session.retrieve(session_id.strip())
        payment_status = getattr(session, "payment_status", None)
        metadata = getattr(session, "metadata", None)

        if payment_status == "paid":
            print("Im at routes/payments - line 333 payment_status == 'paid': ", {payment_status})
            updated_rows = _update_booking_payment_record(
                db=db,
                session_id=session.id,
                booking_id_raw=getattr(metadata, "bookingId", None),
            )
            db.commit()
            return JSONResponse(
                status_code=200,
                content={
                    "paid": True,
                    "paymentStatus": payment_status,
                    "sessionId": session.id,
                    "updatedRows": updated_rows,
                },
            )
        print("Im at routes/payments - line 349 - JSONResponse: status_code ", {payment_status})
        return JSONResponse(
            status_code=200,
            content={
                "paid": False,
                "paymentStatus": payment_status,
                "sessionId": session.id,
            },
        )
    except Exception as exc:
        db.rollback()
        print(f"Stripe verify-session error: {exc}")
        return JSONResponse(
            status_code=500,
            content={"message": "Failed to verify checkout session"},
        )