import stripe
import logging
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.http import FileResponse
from django.utils import timezone

from rest_framework import status, viewsets, mixins
from rest_framework.authentication import TokenAuthentication
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError as DRFValidationError
from rest_framework.response import Response

from core.listing import ListingMixin
from core.trash import TrashMixin
from core.permissions import ClientLimitedWrite

from core.models import (
    INVOICE_PAYMENT_OPTION_CHOICES, BankingInformation, Business, Client, Invoice, Payout, PayoutRefund,
)
from core.payment_terms import business_local_date, prepare_first_send
from finance import serializers, emails
from finance.pdf import build_invoice_pdf, build_receipt_pdf, invoice_pdf_filename, receipt_pdf_filename
from finance.stripe_connect import create_merchant_account, create_onboarding_link
from finance.payment_methods import get_client_payment_method, usable_cards_for_user

stripe.api_key = settings.STRIPE_SECRET_KEY
logger = logging.getLogger(__name__)


ETRANSFER_EMAIL_MISSING = (
    "Add your e-Transfer email under Account > Banking before sending e-Transfer invoices."
)


class InvoiceDeliveryError(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Invoice email could not be sent. Please try again."


def record_payment_result(invoice, payment_intent, account_id, payout=None):
    """Keep unsettled charges visible and prevent a second charge on retry."""
    if payout is None:
        payout = Payout.objects.get(invoice=invoice, stripe_payment_intent_id=payment_intent.id)
    payout.stripe_payment_intent_id = payment_intent.id
    payout.save(update_fields=["stripe_payment_intent_id"])
    if payout.amount != invoice.total_amount or payout.currency != invoice.currency:
        return Response({"error": "The invoice changed during payment. Please contact support."}, status=409)
    if payment_intent.status != "succeeded":
        if payment_intent.status in ("requires_payment_method", "canceled"):
            payout.status = "FAILED"
            payout.save(update_fields=["status"])
        return Response(
            {"error": "Payment has not completed. Retry to check its status before making another payment."},
            status=status.HTTP_409_CONFLICT,
        )
    invoice.status = "PAID"
    invoice.paid_at = timezone.now()
    invoice.save(update_fields=["status", "paid_at"])
    payout.status = "PAID"
    payout.processed_at = timezone.now()
    payout.save(update_fields=["status", "processed_at"])
    try:
        emails.send_invoice_paid_email(invoice)
    except Exception:
        logger.exception("Invoice paid email failed for invoice %s", invoice.pk)
    return Response({"detail": "Payment successful and payout recorded."}, status=200)


class BankingInformationViewSet(viewsets.ModelViewSet):
    """View for manage banking information APIs."""

    serializer_class = serializers.BankingInformationSerializer
    queryset = BankingInformation.objects.filter(is_active=True)
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    @action(detail=False, methods=["get"], url_path="stripe-config")
    def stripe_config(self, request):
        """Expose only the publishable key selected by server configuration."""
        key = settings.STRIPE_PUBLIC_KEY
        if not key or not key.startswith(("pk_test_", "pk_live_")):
            return Response(
                {"detail": "Card payments are not configured."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        response = Response({"publishable_key": key})
        response["Cache-Control"] = "no-store"
        return response

    def get_queryset(self):
        """Return banking information linked to the logged-in user."""
        user = self.request.user
        return self.queryset.filter(
            Q(business__owner=user) | Q(client__user=user, client__is_active=True)
        ).order_by("-id")

    def perform_create(self, serializer):
        """Attach the correct business or client before saving."""
        user = self.request.user

        business = Business.objects.filter(owner=user).first()
        client = Client.objects.filter(user=user).first()

        if business:
            serializer.save(business=business)
        elif client:
            serializer.save(client=client)
        else:
            raise ValidationError("User must be linked to a Business or Client.")

    def perform_destroy(self, instance):
        """Soft delete the record."""

        instance.soft_delete(user=self.request.user)

    @action(detail=False, methods=["post"], url_path="create-setup-intent")
    def create_setup_intent(self, request):
        """
        Create or reuse a Stripe customer,
        and return a SetupIntent client secret.
        """
        user = request.user
        business = Business.objects.filter(owner=user).first()
        client = Client.objects.filter(user=user).first()

        if not business and not client:
            return Response(
                {"detail": "User must be linked to a Business or Client."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        owner_name = business.name if business else client.name
        owner_email = business.email if business else client.user.email

        banking_info, _ = BankingInformation.objects.get_or_create(
            business=business if business else None,
            client=client if client else None,
            payment_method_type="CARD",
        )

        if not banking_info.stripe_customer_id:
            customer = stripe.Customer.create(
                name=owner_name,
                email=owner_email,
            )
            banking_info.stripe_customer_id = customer.id
            banking_info.save(update_fields=["stripe_customer_id"])

        intent = stripe.SetupIntent.create(customer=banking_info.stripe_customer_id)

        return Response(
            {"client_secret": intent.client_secret},
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["post"], url_path="save-payment-method")
    def save_payment_method(self, request):
        """
        Save the Stripe payment method to the user's banking information,
        along with card metadata (brand, last4, exp_month,
        exp_year).
        """
        user = request.user
        payment_method_id = request.data.get("payment_method_id")

        if not payment_method_id:
            return Response(
                {"detail": "Missing payment_method_id"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        business = Business.objects.filter(owner=user).first()
        client = Client.objects.filter(user=user).first()

        if not business and not client:
            return Response(
                {"detail": "User must be linked to a Business or Client."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        banking_info = BankingInformation.objects.filter(
            business=business if business else None,
            client=client if client else None,
            payment_method_type="CARD",
        ).first()

        if not banking_info:
            return Response(
                {"detail": "Banking information not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        stripe.PaymentMethod.attach(
            payment_method_id,
            customer=banking_info.stripe_customer_id,
        )

        stripe.Customer.modify(
            banking_info.stripe_customer_id,
            invoice_settings={"default_payment_method": payment_method_id},
        )

        payment_method = stripe.PaymentMethod.retrieve(payment_method_id)
        card = payment_method.to_dict().get("card", {})

        banking_info.stripe_payment_method_id = payment_method_id
        banking_info.card_brand = card.get("brand")
        banking_info.card_last4 = card.get("last4")
        banking_info.card_exp_month = card.get("exp_month")
        banking_info.card_exp_year = card.get("exp_year")
        banking_info.save(
            update_fields=[
                "stripe_payment_method_id",
                "card_brand",
                "card_last4",
                "card_exp_month",
                "card_exp_year",
            ]
        )

        return Response(
            {
                "detail": "Payment method saved successfully.",
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["post"], url_path="add-bank-account")
    @transaction.atomic
    def add_bank_account(self, request):
        """
        Create a Managed Risk merchant account for direct payments.
        Stripe handles onboarding, bank account, and identity verification.
        """
        user = request.user
        business = Business.objects.select_for_update().filter(owner=user).first()

        if not business:
            return Response(
                {"detail": "Only business owners can add a bank account."},
                status=status.HTTP_403_FORBIDDEN,
            )

        banking_info = BankingInformation.objects.filter(
            business=business,
            payment_method_type="BANK_ACCOUNT",
        ).first()

        try:
            if banking_info and banking_info.stripe_connected_account_id:
                if not banking_info.stripe_connect_v2:
                    return Response(
                        {"detail": (
                            "Disconnect your previous Stripe connection and "
                            "connect again for live direct payments."
                        )},
                        status=status.HTTP_409_CONFLICT,
                    )
            else:
                if not banking_info:
                    banking_info = BankingInformation.objects.create(
                        business=business,
                        payment_method_type="BANK_ACCOUNT",
                    )
                connected_account = create_merchant_account(business, banking_info)
                banking_info.stripe_connected_account_id = connected_account.id
                banking_info.stripe_connect_v2 = True
                banking_info.save(update_fields=["stripe_connected_account_id", "stripe_connect_v2"])

            account_link = create_onboarding_link(banking_info.stripe_connected_account_id)

            return Response(
                {
                    "detail": "Stripe onboarding link created.",
                    "onboarding_url": account_link.url,
                },
                status=status.HTTP_200_OK,
            )

        except stripe.APIConnectionError:
            logger.warning("Stripe onboarding connection failed for business %s", business.pk)
            return Response(
                {"detail": "Stripe did not respond in time. Please try connecting again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except stripe.StripeError as e:
            logger.warning(
                "Stripe onboarding rejected for business %s: status=%s code=%s request_id=%s",
                business.pk, getattr(e, "http_status", None),
                getattr(e, "code", None), getattr(e, "request_id", None),
            )
            return Response(
                {"detail": f"Stripe error: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=False, methods=["post"], url_path="check-bank-account")
    def check_bank_account(self, request):
        """
        Retrieve and update bank account info from Stripe for the connected
        merchant account.
        """
        user = request.user
        business = Business.objects.filter(owner=user).first()

        if not business:
            return Response(
                {"detail": "Only business owners can check bank account."},
                status=status.HTTP_403_FORBIDDEN,
            )

        banking_info = BankingInformation.objects.filter(
            business=business,
            payment_method_type="BANK_ACCOUNT",
        ).first()

        if not banking_info or not banking_info.stripe_connected_account_id:
            return Response(
                {"detail": "No connected Stripe account found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            connected_account = stripe.Account.retrieve(
                banking_info.stripe_connected_account_id,
                expand=["external_accounts"],
            )

            banking_info.stripe_charges_enabled = connected_account.charges_enabled
            banking_info.stripe_payouts_enabled = connected_account.payouts_enabled
            external_accounts = connected_account.to_dict().get("external_accounts", {}).get("data", [])
            bank_account = next(
                (account for account in external_accounts if account.get("object") == "bank_account"),
                None,
            )
            if bank_account:
                banking_info.bank_name = bank_account.get("bank_name")
                banking_info.account_number_last4 = bank_account.get("last4")
                banking_info.currency = bank_account.get("currency")
                banking_info.country = bank_account.get("country")
                banking_info.account_holder_name = (
                    bank_account.get("account_holder_name") or business.name
                )
                banking_info.account_holder_type = bank_account.get("account_holder_type")
            banking_info.save()

            return Response(
                {
                    "detail": "Banking information checked successfully.",
                    "charges_enabled": banking_info.stripe_charges_enabled,
                    "payouts_enabled": banking_info.stripe_payouts_enabled,
                },
                status=status.HTTP_200_OK,
            )

        except stripe.StripeError as e:
            return Response(
                {"detail": f"Stripe error: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )


class InvoiceViewSet(TrashMixin, ListingMixin, viewsets.ModelViewSet):
    """ViewSet for managing invoices."""

    trash_select_related = ("client",)

    def trash_label(self, obj):
        return obj.invoice_number

    def trash_detail(self, obj):
        return f"{obj.client.name} · {obj.currency} {obj.total_amount:,.2f}"

    serializer_class = serializers.InvoiceSerializer
    queryset = Invoice.objects.select_related(
        "business", "client", "client__user", "service",
    ).prefetch_related("payouts")
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated, ClientLimitedWrite]
    client_actions = ("make_payment",)
    search_fields = ["invoice_number", "client__name", "service__service_name"]
    ordering_fields = ["invoice_number", "client__name", "service__service_name", "total_amount", "status",
                       "due_date", "created_at"]
    filter_fields = {"status": "status", "due_from": "due_date__gte", "due_to": "due_date__lte"}
    bulk_actions = {"send": "send_invoice", "delete": "destroy"}

    def get_queryset(self):
        """Return invoices linked to the logged-in user."""
        user = self.request.user
        invoices = super().get_queryset().filter(is_active=True).annotate(
            client_has_card=Exists(usable_cards_for_user(OuterRef("client__user_id"))),
        )
        if self.action in ("update", "partial_update"):
            invoices = invoices.select_for_update(of=("self",))
        # Overdue: unpaid, sent, and past its due date.
        if self.request.query_params.get("overdue") == "true":
            invoices = invoices.filter(status="SENT", due_date__lt=timezone.localdate())
        if self.action == "list" and Business.objects.filter(owner=user).exists():
            return invoices.filter(business__owner=user).order_by("-id")
        return invoices.filter(
            Q(business__owner=user)
            | (Q(client__user=user, client__is_active=True, client__is_deleted=False) & ~Q(status="DRAFT"))
        ).order_by("-id")

    def update(self, request, *args, **kwargs):
        with transaction.atomic():
            return super().update(request, *args, **kwargs)

    def perform_create(self, serializer):
        """Attach business/client/service properly before saving."""

        validated_data = serializer.validated_data
        business = validated_data.get("business")
        client = validated_data.get("client")
        service = validated_data.get("service")

        if business.owner_id != self.request.user.pk:
            raise PermissionDenied("Only the business owner can create invoices.")

        if client.business != business:
            raise ValidationError("Client does not belong to your business.")

        if service:
            if service.business != business or service.client != client:
                raise ValidationError(
                    "Service must belong to the same business and client."
                )

        serializer.save(
            business=business,
            client=client,
            service=service,
        )

    def perform_update(self, serializer):
        """Trigger email when invoice is sent."""

        instance = serializer.instance
        if instance.business.owner_id != self.request.user.pk:
            raise PermissionDenied("Only the business owner can update invoices.")
        with transaction.atomic():
            previous_status = instance.status
            updated_instance = serializer.save()
            if previous_status != "SENT" and updated_instance.status == "SENT":
                if (updated_instance.payment_option == "ETRANSFER"
                        and not updated_instance.business.etransfer_email):
                    raise DRFValidationError({"detail": ETRANSFER_EMAIL_MISSING})
                if prepare_first_send(updated_instance):
                    updated_instance.save(update_fields=["sent_at", "due_date"])
                try:
                    emails.send_invoice_email(updated_instance)
                except Exception as exc:
                    logger.exception("Unable to email invoice %s", updated_instance.pk)
                    raise InvoiceDeliveryError() from exc

            if previous_status != "PAID" and updated_instance.status == "PAID":
                updated_instance.paid_at = timezone.now()
                updated_instance.save(update_fields=["paid_at"])

    def perform_destroy(self, instance):
        """Soft delete the record."""

        if instance.business.owner_id != self.request.user.pk:
            raise PermissionDenied("Only the business owner can delete invoices.")
        settled = ("PAID", "PARTIALLY_REFUNDED", "REFUNDED")
        if instance.status == "PAID" or instance.payouts.filter(status__in=settled).exists():
            raise DRFValidationError({"detail": "Paid invoices cannot be deleted."})
        instance.soft_delete(user=self.request.user)

    @action(detail=True, methods=["post"], url_path="mark-unpaid")
    def mark_unpaid(self, request, pk=None):
        """Reverse a manual Mark Paid; card payments are reversed by refunding the payout."""
        invoice = self.get_object()
        if invoice.business.owner_id != request.user.pk:
            raise PermissionDenied("Only the business owner can update invoices.")
        with transaction.atomic():
            invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
            if invoice.status != "PAID":
                return Response(
                    {"detail": "Only paid invoices can be marked unpaid."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if invoice.payouts.filter(status__in=("PAID", "PARTIALLY_REFUNDED", "REFUNDED")).exists():
                return Response(
                    {"detail": "This invoice was paid by card. Refund the payout instead."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            invoice.status = "SENT" if invoice.sent_at else "DRAFT"
            invoice.paid_at = None
            invoice.payment_confirmation_sent_at = None
            invoice.save(update_fields=["status", "paid_at", "payment_confirmation_sent_at", "updated_at"])
        return Response(self.get_serializer(invoice).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="send-invoice")
    def send_invoice(self, request, pk=None):
        """Send or resend a payable invoice.

        Body: {"payment_option": "PAYMENT_LINK" | "ETRANSFER"}. Without it the
        invoice keeps its last option (bulk sends rely on this).
        """
        invoice = self.get_object()
        if invoice.business.owner_id != request.user.pk:
            raise PermissionDenied("Only the business owner can send invoices.")
        payment_option = request.data.get("payment_option") or invoice.payment_option
        if not isinstance(payment_option, str) or payment_option not in dict(INVOICE_PAYMENT_OPTION_CHOICES):
            return Response(
                {"payment_option": ["Choose a payment link or Interac e-Transfer."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if payment_option == "ETRANSFER" and not invoice.business.etransfer_email:
            return Response(
                {"detail": ETRANSFER_EMAIL_MISSING},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if invoice.status not in ("DRAFT", "SENT") or Payout.all_objects.filter(
            invoice=invoice, status="PAID",
        ).exists():
            return Response(
                {"detail": "Only draft or sent unpaid invoices can be emailed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
            if invoice.status not in ("DRAFT", "SENT") or Payout.all_objects.filter(
                invoice=invoice, status="PAID",
            ).exists():
                return Response(
                    {"detail": "Only draft or sent unpaid invoices can be emailed."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            prepared = prepare_first_send(invoice)
            if invoice.due_date and invoice.due_date < business_local_date(invoice.business):
                return Response(
                    {"due_date": ["Update the past due date before sending."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            invoice.payment_option = payment_option
            try:
                emails.send_invoice_email(invoice)
            except Exception:
                logger.exception("Unable to email invoice %s", invoice.pk)
                return Response(
                    {"detail": "Invoice email could not be sent. Please try again."},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            update_fields = ["payment_option"]
            if invoice.status == "DRAFT":
                invoice.status = "SENT"
                update_fields.append("status")
            if prepared:
                update_fields.extend(["sent_at", "due_date"])
            invoice.save(update_fields=update_fields)
        how = "e-Transfer details" if payment_option == "ETRANSFER" else "a payment link"
        return Response({"detail": f"Invoice emailed with {how}."})

    @action(detail=True, methods=["post"], url_path="send-payment-confirmation")
    def send_payment_confirmation(self, request, pk=None):
        """Email the client a receipt with the paid invoice PDF attached."""
        invoice = self.get_object()
        if invoice.business.owner_id != request.user.pk:
            raise PermissionDenied("Only the business owner can send payment confirmations.")
        if invoice.status != "PAID":
            return Response(
                {"detail": "Mark the invoice paid before sending a payment confirmation."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            emails.send_payment_confirmation_email(invoice)
        except Exception:
            logger.exception("Unable to email payment confirmation for invoice %s", invoice.pk)
            return Response(
                {"detail": "Payment confirmation could not be sent. Please try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        invoice.payment_confirmation_sent_at = timezone.now()
        invoice.save(update_fields=["payment_confirmation_sent_at"])
        return Response(self.get_serializer(invoice).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="download-invoice")
    def download_invoice(self, request, pk=None):
        """Download the invoice PDF once it has been issued: emailed, or paid.

        An unsent draft has no issue or due date yet, so it is not a document
        to give the client. A paid invoice is final even if it was marked paid
        without being emailed first.
        """
        invoice = self.get_object()
        if invoice.status == "CANCELLED":
            return Response(
                {"detail": "Cancelled invoices cannot be downloaded."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if invoice.sent_at is None and invoice.status != "PAID":
            return Response(
                {"detail": "Send the invoice or mark it paid before downloading it."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return FileResponse(
            build_invoice_pdf(invoice), as_attachment=True,
            filename=invoice_pdf_filename(invoice), content_type="application/pdf",
        )

    @action(detail=True, methods=["get"], url_path="download-receipt")
    def download_receipt(self, request, pk=None):
        """Download the payment receipt; only a paid invoice has one."""
        invoice = self.get_object()
        if invoice.status != "PAID":
            return Response(
                {"detail": "A receipt is available once the invoice is marked paid."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return FileResponse(
            build_receipt_pdf(invoice), as_attachment=True,
            filename=receipt_pdf_filename(invoice), content_type="application/pdf",
        )

    @action(detail=True, methods=["post"], url_path="make-payment")
    @transaction.atomic
    def make_payment(self, request, pk=None):
        """Charge the client directly on the business account."""

        invoice = Invoice.objects.select_for_update().get(pk=self.get_object().pk)
        client = invoice.client
        business = invoice.business

        if client.user_id != request.user.pk:
            raise PermissionDenied("Only the invoiced customer can make this payment.")

        if invoice.status == "PAID" or Payout.all_objects.filter(invoice=invoice, status="PAID").exists():
            return Response(
                {"detail": "Invoice already paid."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if invoice.status != "SENT":
            return Response(
                {"detail": "Only sent invoices can be paid."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if invoice.payment_option == "ETRANSFER":
            return Response(
                {"detail": "This invoice is paid by Interac e-Transfer, not online."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        pending = Payout.all_objects.filter(invoice=invoice, status="PENDING").first()
        if pending:
            if not pending.stripe_payment_intent_id:
                return Response({"error": "A payment is pending review. Please contact support."}, status=409)
            try:
                options = {"stripe_account": pending.stripe_account_id} if pending.stripe_account_id else {}
                intent = stripe.PaymentIntent.retrieve(pending.stripe_payment_intent_id, **options)
                return record_payment_result(invoice, intent, pending.stripe_account_id, pending)
            except stripe.StripeError as exc:
                return Response({"error": f"Unable to check pending payment: {exc}"}, status=400)

        client_bank_info = get_client_payment_method(client)
        if not client_bank_info:
            return Response(
                {"error": "Client does not have an active payment method."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        business_bank_info = business.banking_information.filter(
            is_active=True,
            payment_method_type="BANK_ACCOUNT",
        ).first()

        if not business_bank_info or not business_bank_info.stripe_connected_account_id:
            return Response(
                {"error": "Business does not have a connected Stripe account."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        amount_cents = int(invoice.total_amount * 100)
        if amount_cents <= 0:
            return Response(
                {"detail": "Invoice amount must be greater than zero."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        attempt = None
        try:
            account_id = business_bank_info.stripe_connected_account_id
            connected_account = stripe.Account.retrieve(account_id)
            if (
                not connected_account.charges_enabled
                or not connected_account.payouts_enabled
                or connected_account.to_dict().get("controller", {}).get("losses", {}).get("payments") != "stripe"
            ):
                return Response(
                    {"error": "Complete Stripe onboarding for managed-risk payments before collecting payment."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            attempt = Payout.objects.create(
                business=business, invoice=invoice, amount=invoice.total_amount,
                currency=invoice.currency, stripe_account_id=account_id, status="PENDING",
            )
            cloned_method = stripe.PaymentMethod.create(
                customer=client_bank_info.stripe_customer_id,
                payment_method=client_bank_info.stripe_payment_method_id,
                stripe_account=account_id,
                idempotency_key=f"payout-{attempt.pk}-card",
            )
            payment_intent = stripe.PaymentIntent.create(
                amount=amount_cents,
                currency=invoice.currency.lower(),
                payment_method=cloned_method.id,
                payment_method_types=["card"],
                off_session=True,
                confirm=True,
                stripe_account=account_id,
                idempotency_key=f"payout-{attempt.pk}-direct",
                description=(f"Payment for Invoice #{invoice.invoice_number}"),
                metadata={"invoice_id": str(invoice.id)},
            )
            return record_payment_result(invoice, payment_intent, account_id, attempt)

        except stripe.StripeError as e:
            if attempt and isinstance(e, (
                stripe.CardError, stripe.InvalidRequestError,
                stripe.AuthenticationError, stripe.PermissionError,
            )):
                attempt.status = "FAILED"
                attempt.save(update_fields=["status"])
            return Response({"error": f"Stripe error: {str(e)}"}, status=400)

        except Exception:
            logger.exception("Payment failed for invoice %s", pk)
            return Response({"error": "Payment could not be processed. Please try again later."}, status=500)


class PayoutViewSet(
    ListingMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet,
):
    """Payment records are kept permanently; refunds are recorded against them."""

    serializer_class = serializers.PayoutSerializer
    queryset = Payout.objects.select_related("business", "invoice", "invoice__client", "invoice__service")
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated, ClientLimitedWrite]
    search_fields = ["invoice__invoice_number", "invoice__client__name", "invoice__service__service_name"]
    ordering_fields = ["invoice__invoice_number", "invoice__client__name", "invoice__service__service_name", "amount",
                       "status", "processed_at", "created_at"]
    filter_fields = {
        "status": "status", "processed_from": "processed_at__date__gte", "processed_to": "processed_at__date__lte",
    }

    def get_queryset(self):
        """Restrict payouts to the user's business."""

        user = self.request.user
        business = Business.objects.filter(owner=user).first()

        if business:
            return self.queryset.filter(
                business=business,
                is_active=True,
            ).prefetch_related("refunds").order_by("-id")
        return self.queryset.none()

    @action(detail=True, methods=["post"], url_path="refund")
    @transaction.atomic
    def refund_payout(self, request, pk=None):
        """Refund all or part of the remaining paid amount through Stripe.

        Several partial refunds are allowed up to the amount paid. The invoice
        stays paid; the payment shows partially refunded or refunded.
        """
        payout = Payout.objects.select_for_update().get(pk=self.get_object().pk)
        reason = request.data.get("reason") or "Customer requested refund"

        if not payout.stripe_payment_intent_id:
            return Response(
                {"error": "No Stripe payment intent found for this payout."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if payout.status not in ("PAID", "PARTIALLY_REFUNDED"):
            return Response(
                {"error": "This payout has already been refunded."
                 if payout.status == "REFUNDED" else "Only completed payments can be refunded."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        scope = {"stripe_account": payout.stripe_account_id} if payout.stripe_account_id else {}
        try:
            # Finish an earlier refund that Stripe had not completed yet.
            pending = payout.refunds.filter(status="PENDING").first()
            if pending:
                refund = stripe.Refund.retrieve(pending.stripe_refund_id, **scope)
                return self._settle_refund(payout, pending, refund)

            remaining = payout.amount - (payout.refunded_amount or Decimal("0"))
            amount = request.data.get("amount")
            if amount in (None, ""):
                requested = remaining
            else:
                try:
                    requested = Decimal(str(amount))
                    if (
                        not requested.is_finite() or requested <= 0 or requested > remaining
                        or requested != requested.quantize(Decimal("0.01"))
                    ):
                        raise ValueError
                except (InvalidOperation, ValueError):
                    return Response(
                        {"error": f"Enter a refund amount up to the remaining {remaining} {payout.currency}."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            # Same key for a retried request, a new key for each later refund.
            refund = stripe.Refund.create(
                payment_intent=payout.stripe_payment_intent_id,
                amount=int(requested * 100),
                idempotency_key=f"payout-{payout.pk}-refund-{payout.refunds.count() + 1}",
                **scope,
            )
            record = PayoutRefund.objects.create(
                payout=payout, amount=requested, reason=reason, stripe_refund_id=refund.id,
            )
            return self._settle_refund(payout, record, refund)

        except stripe.StripeError as e:
            logger.warning("Stripe refund failed for payout %s: %s", payout.pk, e)
            return Response(
                {"error": f"Stripe error: {getattr(e, 'user_message', None) or 'the refund could not be processed.'}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

    def _settle_refund(self, payout, record, refund):
        if refund.status in ("pending", "requires_action"):
            return Response(
                {"detail": "Refund is processing. Retry to check its status."},
                status=status.HTTP_202_ACCEPTED,
            )
        record.processed_at = timezone.now()
        if refund.status != "succeeded":
            record.status = "FAILED"
            record.save(update_fields=["status", "processed_at"])
            return Response(
                {"error": "Stripe could not complete this refund."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        record.status = "SUCCEEDED"
        record.save(update_fields=["status", "processed_at"])
        payout.refunded_amount = (payout.refunded_amount or Decimal("0")) + record.amount
        payout.is_refunded = payout.refunded_amount >= payout.amount
        payout.status = "REFUNDED" if payout.is_refunded else "PARTIALLY_REFUNDED"
        payout.refund_reason = record.reason
        payout.stripe_refund_id = record.stripe_refund_id
        payout.refunded_at = record.processed_at
        payout.save(update_fields=[
            "refunded_amount", "is_refunded", "status", "refund_reason",
            "stripe_refund_id", "refunded_at",
        ])
        try:
            emails.send_refund_issued_email(payout, record)
        except Exception:
            logger.exception("Refund email failed for payout %s", payout.pk)
        return Response(
            {"detail": "Refund successful.", "refund_id": record.stripe_refund_id},
            status=status.HTTP_200_OK,
        )
