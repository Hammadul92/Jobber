"""PDF copies of an invoice and of its payment receipt.

The invoice is the bill and can be issued at any point before it is cancelled.
The receipt confirms a payment, so it exists only once the invoice is paid.
"""

from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import LETTER
from reportlab.platypus import KeepTogether, LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from core.pricing import invoice_line_items
from operations.recurring_invoices import billing_cycle_label, billing_period_label, invoice_billing_period
from operations.pdf import (
    LINE, MUTED, PAPER, _address, _billing_address, _paragraph, _section, _styles, _text,
)

SETTLED_PAYOUT_STATUSES = ("PAID", "PARTIALLY_REFUNDED", "REFUNDED")
ACCENT = colors.HexColor("#FF7A00")
PAID_BACKGROUND = colors.HexColor("#ECFDF5")
PAID_LINE = colors.HexColor("#A7F3D0")


def _money(amount, currency):
    return f"${Decimal(str(amount or 0)):,.2f} {currency}"


def _local(value, business):
    """Show a stored timestamp in the business's own timezone."""
    if value is None:
        return None
    try:
        zone = ZoneInfo(business.timezone)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        zone = ZoneInfo("UTC")  # same fallback as core.payment_terms.business_local_date
    return timezone.localtime(value, zone) if timezone.is_aware(value) else value


def paid_by_card(invoice):
    return invoice.payouts.filter(status__in=SETTLED_PAYOUT_STATUSES).exists()


def payment_method_label(invoice):
    """How a paid invoice was settled, in words a client recognises."""
    if paid_by_card(invoice):
        return "Credit card (paid online)"
    if invoice.payment_option == "ETRANSFER":
        return "Interac e-Transfer"
    return "Payment received by business"


def refunded_total(invoice):
    return sum(
        (payout.refunded_amount or Decimal("0")
         for payout in invoice.payouts.filter(status__in=SETTLED_PAYOUT_STATUSES)),
        Decimal("0"),
    )


def invoice_pdf_filename(invoice):
    suffix = "-paid" if invoice.status == "PAID" else ""
    return f"{invoice.invoice_number}{suffix}.pdf"


def receipt_pdf_filename(invoice):
    return f"{invoice.invoice_number}-receipt.pdf"


def card_transaction_id(invoice):
    """The Stripe charge reference of a card payment, for matching statements."""
    payout = invoice.payouts.filter(status__in=SETTLED_PAYOUT_STATUSES).order_by("-processed_at").first()
    return payout.stripe_payment_intent_id if payout else None


def _boxed(content, width, background=PAPER, border=LINE):
    table = Table([[content]], colWidths=[width])
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BACKGROUND", (0, 0), (-1, -1), background),
        ("BOX", (0, 0), (-1, -1), 0.6, border),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
    ]))
    return table


def _key_values(rows, styles, width):
    """Two-column label/value list used inside the payment panel."""
    table = Table(
        [[_paragraph(label, styles["label"]), _paragraph(value, styles["body"])] for label, value in rows],
        colWidths=[width * 0.32, width * 0.68],
    )
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 1),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    return table


def _new_document(output, title, business):
    document = SimpleDocTemplate(
        output, pagesize=LETTER, rightMargin=42, leftMargin=42,
        topMargin=34, bottomMargin=40, title=title, author=business.name,
    )
    left = document.leftMargin + 6
    right = LETTER[0] - document.rightMargin - 6
    return document, left, right


def _page_decorator(footer_label, continued_label, reference, left, right):
    def draw_page(canvas, doc):
        canvas.saveState()
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.5)
        canvas.line(left, 38, right, 38)
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(MUTED)
        canvas.drawString(left, 25, footer_label)
        canvas.drawRightString(right, 25, f"{reference}  |  Page {doc.page}")
        if doc.page > 1:
            canvas.drawString(left, LETTER[1] - 25, continued_label)
            canvas.drawRightString(right, LETTER[1] - 25, reference)
        canvas.restoreState()
    return draw_page


def _header(business, metadata, styles, width):
    header = Table([[_paragraph(business.name, styles["title"]), metadata]], colWidths=[width * 0.64, width * 0.36])
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 13),
        ("LINEBELOW", (0, 0), (-1, -1), 2, ACCENT),
    ]))
    return header


def _parties(business, client, styles, width, client_label):
    """The business and the client side by side, as on any invoice or receipt."""
    business_details = [
        _paragraph("FROM", styles["label"]),
        _paragraph(business.name, styles["name"]),
        _paragraph(_text(_address(business)), styles["body"]),
        _paragraph(f"Phone: {_text(business.phone)}", styles["body"]),
        _paragraph(f"Email: {_text(business.email)}", styles["body"]),
    ]
    if business.business_number:
        business_details.append(_paragraph(f"Business no.: {business.business_number}", styles["body"]))
    client_details = [
        _paragraph(client_label, styles["label"]),
        _paragraph(client.company_name or client.name, styles["name"]),
        *([_paragraph(client.name, styles["body"])] if client.company_name else []),
        _paragraph(client.user.email, styles["body"]),
        *([_paragraph(client.phone, styles["body"])] if client.phone else []),
        _paragraph(_text(_billing_address(client), "Billing address not provided"), styles["body"]),
    ]
    contacts = Table([[business_details, client_details]], colWidths=[width / 2] * 2)
    contacts.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 20),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    return contacts


def _billing_period(invoice):
    """("Monthly", "December 2026", "Dec 1, 2026 - Dec 31, 2026") for a subscription invoice, else None."""
    period = invoice_billing_period(invoice)
    if period is None:
        return None
    start, end = period
    return (
        billing_cycle_label(invoice.service), billing_period_label(start, end),
        f"{start:%b} {start.day}, {start.year} - {end:%b} {end.day}, {end.year}",
    )


def _service_box(invoice, styles, width):
    service = invoice.service
    if not service:
        return []
    lines = [
        _paragraph(service.service_name, styles["name"]),
        _paragraph(f"Service address: {_text(_address(service))}", styles["body"]),
    ]
    period = _billing_period(invoice)
    if period:
        cycle, _, dates = period
        lines.append(_paragraph(f"{cycle} subscription - billing period {dates}", styles["body"]))
    return [_boxed(lines, width), Spacer(1, 12)]


def _period_meta(invoice, styles):
    period = _billing_period(invoice)
    return [_paragraph(f"Period: {period[1]}", styles["meta"])] if period else []


def _total_row(label, amount, styles, amount_style="label_right"):
    return [_paragraph(label, styles["label"]), _paragraph(amount, styles[amount_style])]


def _charge_rows(invoice, styles):
    """Header, line items, subtotal, tax and total; callers add payment rows."""
    currency = invoice.currency
    rows = [[_paragraph("DESCRIPTION", styles["label"]), _paragraph("AMOUNT", styles["label_right"])]]
    for item in invoice_line_items(invoice):
        detail = [_paragraph(item.get("title") or "Service", styles["name"])]
        if item.get("description"):
            detail.append(_paragraph(item["description"], styles["body"]))
        rows.append([detail, _paragraph(_money(item.get("price"), currency), styles["label_right"])])
    rows.append(_total_row("SUBTOTAL", _money(invoice.subtotal, currency), styles))
    if invoice.tax_amount:
        tax_label = (invoice.business.tax_label or "Tax").upper()
        rows.append([
            _paragraph(f"{tax_label} ({invoice.tax_rate}%)", styles["label"]),
            _paragraph(_money(invoice.tax_amount, currency), styles["label_right"]),
        ])
    rows.append(_total_row("TOTAL", _money(invoice.total_amount, currency), styles))
    return rows


def _charges_table(rows, width):
    pricing = LongTable(rows, colWidths=[width * 0.72, width * 0.28], repeatRows=1)
    pricing.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BACKGROUND", (0, 0), (-1, 0), PAPER),
        ("BACKGROUND", (0, -1), (-1, -1), PAPER),
        ("BOX", (0, 0), (-1, -1), 0.6, LINE),
        ("LINEBELOW", (0, 0), (-1, 0), 0.5, LINE),
        ("LINEABOVE", (0, -1), (-1, -1), 0.8, LINE),
        ("LINEBELOW", (0, 1), (-1, -2), 0.3, LINE),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return pricing


def build_invoice_pdf(invoice):
    """Return the invoice as a PDF; a paid invoice includes its payment receipt."""
    output = BytesIO()
    business = invoice.business
    document, content_left, content_right = _new_document(output, f"Invoice {invoice.invoice_number}", business)
    width = content_right - content_left
    styles = _styles()
    currency = invoice.currency
    is_paid = invoice.status == "PAID"

    issued = _local(invoice.sent_at or invoice.created_at, business)
    paid_at = _local(invoice.paid_at, business)

    draw_page = _page_decorator(
        f"{business.name} | {'Paid invoice' if is_paid else 'Invoice'}",
        "INVOICE - CONTINUED", invoice.invoice_number, content_left, content_right,
    )

    status_badge = (
        '<font color="#047857"><b>PAID</b></font>' if is_paid
        else '<font color="#B45309"><b>PAYMENT DUE</b></font>'
    )
    metadata = [
        _paragraph("INVOICE", styles["meta"]),
        _paragraph(invoice.invoice_number, styles["reference"]),
        Paragraph(status_badge, styles["meta"]),
        _paragraph(f"Issued: {issued:%d %b %Y}", styles["meta"]),
        *_period_meta(invoice, styles),
    ]
    if invoice.due_date:
        metadata.append(_paragraph(f"Due: {invoice.due_date:%d %b %Y}", styles["meta"]))
    if invoice.payment_terms:
        metadata.append(_paragraph(f"Payment terms: {invoice.get_payment_terms_display()}", styles["meta"]))
    if is_paid and paid_at:
        metadata.append(_paragraph(f"Paid: {paid_at:%d %b %Y}", styles["meta"]))

    story = [
        _header(business, metadata, styles, width), Spacer(1, 15),
        _parties(business, invoice.client, styles, width, "BILL TO"), Spacer(1, 15),
        *_service_box(invoice, styles, width),
    ]

    rows = _charge_rows(invoice, styles)
    refunded = refunded_total(invoice) if is_paid else Decimal("0")
    if is_paid:
        rows.append(_total_row("AMOUNT PAID", _money(invoice.total_amount, currency), styles))
        if refunded:
            rows.append(_total_row("REFUNDED", _money(refunded, currency), styles))
    balance = Decimal("0") if is_paid else invoice.total_amount
    rows.append(_total_row("BALANCE DUE", _money(balance, currency), styles, "amount"))
    story += [_charges_table(rows, width), Spacer(1, 14)]

    inner = width - 24
    if is_paid:
        payment_rows = [
            ("Amount paid", _money(invoice.total_amount, currency)),
            ("Date paid", f"{paid_at:%B %d, %Y}" if paid_at else "-"),
            ("Payment method", payment_method_label(invoice)),
            ("Reference", invoice.invoice_number),
        ]
        if refunded:
            payment_rows.append(("Refunded", _money(refunded, currency)))
        panel = _boxed([
            Paragraph("PAYMENT RECEIVED - THANK YOU", styles["signed"]),
            Spacer(1, 5),
            _key_values(payment_rows, styles, inner),
        ], width, background=PAID_BACKGROUND, border=PAID_LINE)
    elif invoice.payment_option == "ETRANSFER" and business.etransfer_email:
        panel = _boxed([
            _paragraph("HOW TO PAY - INTERAC E-TRANSFER", styles["label"]),
            _key_values([
                ("Send to", business.etransfer_email),
                ("Amount", _money(invoice.total_amount, currency)),
                ("Message", f"Invoice {invoice.invoice_number}"),
            ], styles, inner),
            Spacer(1, 3),
            _paragraph(
                "Include the invoice number in the e-Transfer message so your payment can be matched.",
                styles["small"],
            ),
        ], width)
    elif invoice.payment_option == "ETRANSFER":
        panel = _boxed([
            _paragraph("HOW TO PAY - INTERAC E-TRANSFER", styles["label"]),
            _paragraph(
                f"Contact {business.name} at {_text(business.email)} for e-Transfer details, "
                f"and include invoice number {invoice.invoice_number} in the e-Transfer message.",
                styles["body"],
            ),
        ], width)
    else:
        panel = _boxed([
            _paragraph("HOW TO PAY", styles["label"]),
            _paragraph(
                "Pay securely online using the payment link in the invoice email, "
                "or sign in to your client portal to view and pay this invoice.",
                styles["body"],
            ),
        ], width)
    story.append(KeepTogether([panel]))

    if invoice.notes:
        # _section escapes plain text itself (and keeps rich-text markup).
        story += [Spacer(1, 6), *_section("Notes", invoice.notes, styles)]

    story += [
        Spacer(1, 10),
        Paragraph(
            f"Questions about this invoice? Contact {escape(business.name)} at {escape(_text(business.email))}.",
            styles["small"],
        ),
    ]

    document.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    output.seek(0)
    return output


def build_receipt_pdf(invoice):
    """Return the payment receipt for a paid invoice as a PDF.

    A receipt is proof of payment: who paid whom, how much, when and how, and
    what it paid for. It is never issued for an unpaid invoice.
    """
    if invoice.status != "PAID":
        raise ValueError("A receipt can only be issued for a paid invoice.")
    output = BytesIO()
    business = invoice.business
    document, content_left, content_right = _new_document(
        output, f"Receipt for invoice {invoice.invoice_number}", business,
    )
    width = content_right - content_left
    styles = _styles()
    currency = invoice.currency
    paid_at = _local(invoice.paid_at, business)
    paid_on = f"{paid_at:%B %d, %Y}" if paid_at else "-"
    refunded = refunded_total(invoice)
    transaction_id = card_transaction_id(invoice) if paid_by_card(invoice) else None

    draw_page = _page_decorator(
        f"{business.name} | Payment receipt", "RECEIPT - CONTINUED",
        invoice.invoice_number, content_left, content_right,
    )

    metadata = [
        _paragraph("PAYMENT RECEIPT", styles["meta"]),
        _paragraph(invoice.invoice_number, styles["reference"]),
        Paragraph('<font color="#047857"><b>PAID</b></font>', styles["meta"]),
        _paragraph(f"Date paid: {paid_at:%d %b %Y}" if paid_at else "Date paid: -", styles["meta"]),
        *_period_meta(invoice, styles),
    ]

    payment_rows = [
        ("Amount paid", _money(invoice.total_amount, currency)),
        ("Date paid", paid_on),
        ("Payment method", payment_method_label(invoice)),
        ("Invoice", invoice.invoice_number),
    ]
    if transaction_id:
        payment_rows.append(("Transaction ID", transaction_id))
    if refunded:
        payment_rows += [
            ("Refunded", _money(refunded, currency)),
            ("Net amount paid", _money(invoice.total_amount - refunded, currency)),
        ]
    summary = _boxed([
        Paragraph("PAYMENT RECEIVED - THANK YOU", styles["signed"]),
        Spacer(1, 5),
        _key_values(payment_rows, styles, width - 24),
    ], width, background=PAID_BACKGROUND, border=PAID_LINE)

    rows = _charge_rows(invoice, styles)
    rows.append(_total_row("AMOUNT PAID", _money(invoice.total_amount, currency), styles))
    if refunded:
        rows.append(_total_row("REFUNDED", _money(refunded, currency), styles))
    rows.append(_total_row("BALANCE DUE", _money(0, currency), styles, "amount"))

    story = [
        _header(business, metadata, styles, width), Spacer(1, 15),
        _parties(business, invoice.client, styles, width, "RECEIVED FROM"), Spacer(1, 15),
        KeepTogether([summary]), Spacer(1, 14),
        *_service_box(invoice, styles, width),
        _charges_table(rows, width), Spacer(1, 10),
        Paragraph(
            f"This receipt confirms payment of invoice {escape(invoice.invoice_number)}. "
            f"Questions about this payment? Contact {escape(business.name)} at {escape(_text(business.email))}.",
            styles["small"],
        ),
    ]

    document.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    output.seek(0)
    return output
