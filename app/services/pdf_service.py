"""B2B GST quotation PDF generator using pure-Python fpdf2."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
from typing import Any, Optional

from fpdf import FPDF

from app.core.config import BusinessConfig
from app.db.models import Quotation
from app.models.schemas import KippsContact

_SAMPLE_GSTIN = "27AABCA1234F1Z5"
_TWO_PLACES = Decimal("0.01")


def _q2(val: Decimal) -> Decimal:
    return val.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


def _latin1_safe(value: Any) -> str:
    """Ensure text only uses Latin-1 characters compatible with built-in Helvetica font."""
    text = str(value if value is not None else "")
    text = text.replace("₹", "Rs. ").replace("—", "-").replace("–", "-")
    return text.encode("latin-1", "replace").decode("latin-1")


def _fmt_rs(value: Any) -> str:
    try:
        dec = _q2(Decimal(str(value)))
    except Exception:
        dec = Decimal("0.00")
    return f"Rs. {dec:,.2f}"


def generate_quotation_pdf(
    quotation_row: Quotation,
    contact: Optional[KippsContact],
    business_config: BusinessConfig,
) -> bytes:
    """Render a clean B2B GST Tax Quotation PDF and return raw PDF bytes."""
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    # Header band
    pdf.set_font("Helvetica", "B", 18)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 9, _latin1_safe(business_config.business_name), new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(71, 85, 105)
    pdf.cell(
        0,
        5,
        _latin1_safe(f"{business_config.industry} | {business_config.city} | GSTIN: {_SAMPLE_GSTIN}"),
        new_x="LMARGIN",
        new_y="NEXT",
    )

    pdf.ln(3)
    pdf.set_draw_color(203, 213, 225)
    pdf.line(10, pdf.get_y(), 200, pdf.get_y())
    pdf.ln(5)

    # Title & Quote Metadata
    pdf.set_font("Helvetica", "B", 14)
    pdf.set_text_color(79, 70, 229)
    pdf.cell(100, 8, "B2B GST QUOTATION", new_x="RIGHT", new_y="TOP")

    created_dt = quotation_row.created_at
    if created_dt.tzinfo is None:
        created_dt = created_dt.replace(tzinfo=timezone.utc)
    valid_until = created_dt + timedelta(days=7)

    pdf.set_font("Helvetica", "B", 10)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(90, 6, _latin1_safe(f"Quote ID: {quotation_row.quote_id}"), align="R", new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("Helvetica", "", 9.5)
    pdf.set_text_color(71, 85, 105)
    pdf.cell(100, 5, _latin1_safe(f"Status: {quotation_row.status}"), new_x="RIGHT", new_y="TOP")
    pdf.cell(
        90,
        5,
        _latin1_safe(f"Date: {created_dt.strftime('%Y-%m-%d')} | Valid Until: {valid_until.strftime('%Y-%m-%d')} (7 Days)"),
        align="R",
        new_x="LMARGIN",
        new_y="NEXT",
    )
    pdf.ln(5)

    # Customer Block
    pdf.set_fill_color(248, 250, 252)
    pdf.set_draw_color(226, 232, 240)
    pdf.set_font("Helvetica", "B", 10)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 7, "  Bill / Quote To", border=1, fill=True, new_x="LMARGIN", new_y="NEXT")

    cust_name = (contact.name if contact and contact.name else "Valued Customer")
    cust_phone = quotation_row.phone
    cust_city = (contact.city if contact and contact.city else "India")
    cust_biz = (contact.business if contact and contact.business else "-")

    pdf.set_font("Helvetica", "", 9.5)
    pdf.cell(
        0,
        6,
        _latin1_safe(f"  Customer: {cust_name}   |   Business: {cust_biz}"),
        border="LR",
        new_x="LMARGIN",
        new_y="NEXT",
    )
    pdf.cell(
        0,
        6,
        _latin1_safe(f"  Phone: {cust_phone}   |   City: {cust_city}"),
        border="LRB",
        new_x="LMARGIN",
        new_y="NEXT",
    )
    pdf.ln(6)

    # Itemized Table
    try:
        items = json.loads(quotation_row.items_json or "[]")
        if not isinstance(items, list):
            items = []
    except json.JSONDecodeError:
        items = []

    col_widths = [26, 66, 14, 30, 18, 36]
    headers = ["SKU", "Item Description", "Qty", "Unit Price", "Disc %", "Taxable Value"]
    pdf.set_fill_color(238, 242, 255)
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(30, 41, 59)
    for w, h in zip(col_widths, headers):
        align = "R" if h in ("Qty", "Unit Price", "Disc %", "Taxable Value") else "L"
        pdf.cell(w, 7, _latin1_safe(h), border=1, fill=True, align=align)
    pdf.ln()

    subtotal_dec = _q2(Decimal(str(quotation_row.subtotal_inr)))
    disc_pct_dec = _q2(Decimal(str(quotation_row.discount_pct)))
    disc_inr_dec = _q2(subtotal_dec * disc_pct_dec / Decimal("100"))
    taxable_dec = _q2(subtotal_dec - disc_inr_dec)
    gst_dec = _q2(Decimal(str(quotation_row.gst_inr)))
    cgst_dec = _q2(gst_dec / Decimal("2"))
    sgst_dec = _q2(gst_dec - cgst_dec)
    total_dec = _q2(Decimal(str(quotation_row.total_inr)))

    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(15, 23, 42)
    stock_notes: list[str] = []

    for item in items:
        sku = str(item.get("sku") or "-")
        name = str(item.get("name") or "Item")
        if len(name) > 36:
            name = name[:33] + "..."
        qty = item.get("quantity", 1)
        unit_price = item.get("unit_price_inr", "0")
        row_vals = [
            sku,
            name,
            str(qty),
            _fmt_rs(unit_price),
            f"{disc_pct_dec:.2f}%",
            _fmt_rs(taxable_dec),
        ]
        for idx, (w, val) in enumerate(zip(col_widths, row_vals)):
            align = "R" if idx >= 2 else "L"
            pdf.cell(w, 7, _latin1_safe(val), border=1, align=align)
        pdf.ln()

        in_stock = item.get("in_stock")
        avail = item.get("available_stock")
        backorder = item.get("backorder_qty")
        dispatch_days = item.get("estimated_dispatch_days")
        if in_stock is True:
            stock_notes.append(
                f"{sku}: In stock ({avail if avail is not None else 'available'}). Estimated dispatch: {dispatch_days or 2} business days."
            )
        elif in_stock is False:
            stock_notes.append(
                f"{sku}: Partial stock ({avail or 0} in stock, {backorder or 0} backorder). Estimated dispatch: {dispatch_days or 7} business days."
            )

    pdf.ln(5)

    # Tax Summary Box (Right aligned)
    summary_rows = [
        ("Subtotal", _fmt_rs(subtotal_dec), False),
        (f"Discount ({disc_pct_dec:.2f}%)", f"- {_fmt_rs(disc_inr_dec)}", False),
        ("Taxable Value", _fmt_rs(taxable_dec), True),
        ("CGST (9%)", _fmt_rs(cgst_dec), False),
        ("SGST (9%)", _fmt_rs(sgst_dec), False),
        ("Total GST (18%)", _fmt_rs(gst_dec), False),
        ("Grand Total (INR)", _fmt_rs(total_dec), True),
    ]
    for label, val, bold in summary_rows:
        pdf.set_x(110)
        pdf.set_font("Helvetica", "B" if bold else "", 9.5)
        fill = label == "Grand Total (INR)"
        if fill:
            pdf.set_fill_color(236, 253, 245)
        pdf.cell(52, 6.5, _latin1_safe(label), border=1, fill=fill, align="L")
        pdf.cell(38, 6.5, _latin1_safe(val), border=1, fill=fill, align="R", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(6)

    # Dispatch & Validity Notes
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 6, "Stock, Dispatch & Terms", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(71, 85, 105)
    if stock_notes:
        for note in stock_notes:
            pdf.cell(0, 5, _latin1_safe(f"- {note}"), new_x="LMARGIN", new_y="NEXT")
    else:
        pdf.cell(0, 5, "- Dispatch timeline confirmed upon order verification.", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 5, "- Quotation valid for 7 days from issue date. GST @ 18% (CGST 9% + SGST 9%) applicable.", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 5, "- Generated by OpsPilot Operations Engine.", new_x="LMARGIN", new_y="NEXT")

    return bytes(pdf.output())
