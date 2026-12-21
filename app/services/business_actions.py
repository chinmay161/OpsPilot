"""Deterministic business action engine backed by BusinessConfig and SQLAlchemy."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
from typing import Any, Optional, Union
from urllib.parse import quote_plus
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import BusinessConfig, CatalogueItem, load_business_config
from app.db.models import Appointment, Quotation
from app.db.session import normalize_phone
from app.services.catalog_service import get_active_business_config

_TWO_PLACES = Decimal("0.01")
_GST_RATE = Decimal("0.18")
_HUNDRED = Decimal("100")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


class BusinessActionsService:
    """Deterministic business action methods for inventory, quotes, appointments, orders, and payments."""

    def __init__(
        self, db: Session, business_config: Optional[BusinessConfig] = None
    ) -> None:
        self.db = db
        self._explicit_config = business_config is not None
        self.config = get_active_business_config(business_config=business_config)

    def _current_catalogue(self) -> list[CatalogueItem]:
        if self._explicit_config:
            return list(self.config.catalogue)
        self.config = get_active_business_config()
        return list(self.config.catalogue)

    def lookup_inventory(self, query: str) -> list[dict[str, Any]]:
        q = (query or "").strip().lower()
        results: list[dict[str, Any]] = []
        for item in self._current_catalogue():
            if (
                not q
                or q in item.sku.lower()
                or q in item.name.lower()
                or q in item.category.lower()
            ):
                results.append(
                    {
                        "sku": item.sku,
                        "name": item.name,
                        "category": item.category,
                        "unit_price_inr": item.unit_price_inr,
                        "stock_qty": item.stock_qty,
                        "bulk_min_qty": item.bulk_min_qty,
                        "bulk_discount_pct": item.bulk_discount_pct,
                        "lead_time_days": item.lead_time_days,
                        "in_stock": item.stock_qty > 0,
                    }
                )
        return results

    def generate_quotation(
        self,
        phone: str,
        sku: str,
        quantity: int,
        requested_discount_pct: float = 0.0,
    ) -> dict[str, Any]:
        if isinstance(quantity, bool) or quantity <= 0:
            raise ValueError("quantity must be greater than 0")
        if requested_discount_pct < 0.0 or requested_discount_pct > 100.0:
            raise ValueError("requested_discount_pct must be between 0.0 and 100.0")

        norm_phone = normalize_phone(phone)
        target_sku = (sku or "").strip().lower()
        item = next(
            (entry for entry in self._current_catalogue() if entry.sku.lower() == target_sku),
            None,
        )
        if item is None:
            raise ValueError(f"Unknown SKU: {sku!r}")

        # GAP-15: Never penalize bulk buyers who request less than their eligible bulk tier
        req_discount_dec = Decimal(str(requested_discount_pct))
        if quantity >= item.bulk_min_qty:
            bulk_discount_dec = Decimal(str(item.bulk_discount_pct))
            applied_discount_pct = max(req_discount_dec, bulk_discount_dec)
        else:
            applied_discount_pct = req_discount_dec

        requires_approval = applied_discount_pct > Decimal(
            str(self.config.max_auto_discount_pct)
        )
        status = "PENDING_APPROVAL" if requires_approval else "ISSUED"

        unit_price_inr = _q2(Decimal(str(item.unit_price_inr)))
        subtotal_inr = _q2(unit_price_inr * Decimal(quantity))
        discount_pct = _q2(applied_discount_pct)
        discount_inr = _q2(subtotal_inr * discount_pct / _HUNDRED)
        taxable_inr = _q2(subtotal_inr - discount_inr)
        gst_inr = _q2(taxable_inr * _GST_RATE)
        total_inr = _q2(taxable_inr + gst_inr)

        in_stock = quantity <= item.stock_qty
        available_stock = item.stock_qty
        backorder_qty = max(0, quantity - item.stock_qty)
        estimated_dispatch_days = 2 if in_stock else item.lead_time_days

        quote_id = f"QT-{uuid4().hex[:8].upper()}"
        items_payload = [
            {
                "sku": item.sku,
                "name": item.name,
                "quantity": quantity,
                "unit_price_inr": str(unit_price_inr),
                "in_stock": in_stock,
                "available_stock": available_stock,
                "backorder_qty": backorder_qty,
                "estimated_dispatch_days": estimated_dispatch_days,
            }
        ]

        # GAP-14: Supersede prior ISSUED quotes when issuing a new quotation for the same contact
        if status == "ISSUED":
            for prior_q in self.db.scalars(
                select(Quotation).where(
                    Quotation.phone == norm_phone,
                    Quotation.status == "ISSUED",
                )
            ):
                prior_q.status = "SUPERSEDED"

        quotation = Quotation(
            quote_id=quote_id,
            phone=norm_phone,
            items_json=json.dumps(items_payload),
            subtotal_inr=subtotal_inr,
            discount_pct=discount_pct,
            gst_inr=gst_inr,
            total_inr=total_inr,
            status=status,
        )
        self.db.add(quotation)
        self.db.commit()

        return {
            "quote_id": quote_id,
            "phone": norm_phone,
            "sku": item.sku,
            "product_name": item.name,
            "quantity": quantity,
            "unit_price_inr": unit_price_inr,
            "subtotal_inr": subtotal_inr,
            "discount_pct": discount_pct,
            "discount_inr": discount_inr,
            "taxable_inr": taxable_inr,
            "gst_inr": gst_inr,
            "total_inr": total_inr,
            "requires_approval": requires_approval,
            "status": status,
            "in_stock": in_stock,
            "available_stock": available_stock,
            "backorder_qty": backorder_qty,
            "estimated_dispatch_days": estimated_dispatch_days,
            "pdf_url": f"/api/v1/quotations/{quote_id}/pdf",
        }

    def get_available_slots(self) -> list[str]:
        booked = set(
            self.db.scalars(
                select(Appointment.slot).where(
                    Appointment.status.in_(("CONFIRMED", "BOOKED"))
                )
            )
        )
        return [s for s in self.config.appointment_slots if s not in booked]

    def book_appointment(
        self, phone: str, preferred_slot: str, purpose: str
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        slot = (preferred_slot or "").strip()
        clean_purpose = (purpose or "").strip()
        if not slot:
            raise ValueError("preferred_slot must be non-empty")
        if not clean_purpose:
            raise ValueError("purpose must be non-empty")

        existing = self.db.scalar(
            select(Appointment).where(
                Appointment.slot == slot,
                Appointment.status.in_(("CONFIRMED", "BOOKED")),
            )
        )
        if existing is not None:
            return {
                "status": "slot_unavailable",
                "requested_slot": slot,
                "available_slots": self.get_available_slots(),
            }

        appointment_id = f"APT-{uuid4().hex[:8].upper()}"
        appointment = Appointment(
            appointment_id=appointment_id,
            phone=norm_phone,
            slot=slot,
            purpose=clean_purpose,
            status="CONFIRMED",
        )
        self.db.add(appointment)
        self.db.commit()

        return {
            "appointment_id": appointment_id,
            "phone": norm_phone,
            "slot": slot,
            "purpose": clean_purpose,
            "status": "CONFIRMED",
            "slot_verified": slot in self.config.appointment_slots,
        }

    def lookup_order(
        self, phone: str, order_id: Optional[str] = None
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        if order_id is not None and order_id.strip():
            target_order_id = order_id.strip().lower()
            matches = [
                order
                for order in self.config.sample_orders
                if order.order_id.lower() == target_order_id
                and normalize_phone(order.phone) == norm_phone
            ]
        else:
            matches = [
                order
                for order in self.config.sample_orders
                if normalize_phone(order.phone) == norm_phone
            ]

        return {
            "found": bool(matches),
            "order": matches[0].model_dump() if matches else None,
            "orders": [m.model_dump() for m in matches],
        }

    def generate_payment_link(
        self,
        phone: str,
        amount_inr: Union[int, Decimal],
        reference_id: str,
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        ref = (reference_id or "").strip()
        if not ref:
            raise ValueError("reference_id must be non-empty")

        if isinstance(amount_inr, Decimal):
            if amount_inr <= 0:
                raise ValueError("amount_inr must be greater than 0")
            amt_str = str(_q2(amount_inr))
        elif isinstance(amount_inr, int) and not isinstance(amount_inr, bool):
            if amount_inr <= 0:
                raise ValueError("amount_inr must be greater than 0")
            amt_str = str(int(amount_inr))
        else:
            raise ValueError("amount_inr must be an int or Decimal")

        token = hashlib.sha256(
            f"{norm_phone}:{amt_str}:{ref}".encode("utf-8")
        ).hexdigest()[:12]
        encoded_ref = quote_plus(ref)
        payment_url = (
            f"https://pay.opspilot.local/upi/{token}?ref={encoded_ref}&amt={amt_str}"
        )
        upi_uri = (
            f"upi://pay?pa=opspilot@upi&pn={quote_plus(self.config.business_name)}"
            f"&tr={encoded_ref}&am={amt_str}&cu=INR"
        )

        return {
            "phone": norm_phone,
            "amount_inr": amount_inr,
            "reference_id": ref,
            "currency": "INR",
            "payment_url": payment_url,
            "upi_uri": upi_uri,
            "status": "MOCK_LINK_CREATED",
        }


BusinessActions = BusinessActionsService
