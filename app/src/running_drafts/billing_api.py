import logging
from typing import Annotated

import stripe
from fastapi import APIRouter, Depends, Request, Response

from running_drafts import clock
from running_drafts.billing import Billing, billing_problem
from running_drafts.project_api import AuthenticatedUser, enforce_request_limit
from running_drafts.settings import Settings
from running_drafts.stripe_reconciliation import StripeReconciliation

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["billing"])


def billing_service(request: Request) -> Billing:
    billing = request.app.state.billing
    if billing is None:
        raise billing_problem(404, "billing_unavailable", "Billing is unavailable")
    return billing


BillingService = Annotated[Billing, Depends(billing_service)]


@router.get("/me/billing", dependencies=[Depends(enforce_request_limit)])
def capability(request: Request, account: AuthenticatedUser, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    if request.app.state.billing is None:
        return {
            "canUpgrade": False,
            "canManageSubscription": False,
            "paymentStatus": "none",
            "cancelAtPeriodEnd": False,
            "refundPending": False,
            "currentPeriodRefunded": False,
        }
    return request.app.state.billing.capability(account)


@router.post("/me/billing/checkout", dependencies=[Depends(enforce_request_limit)])
def checkout(account: AuthenticatedUser, billing: BillingService, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    try:
        return {"url": billing.checkout(account)}
    except stripe.StripeError:
        raise billing_problem(
            503, "stripe_unavailable", "Checkout is temporarily unavailable"
        ) from None


@router.post("/me/billing/portal", dependencies=[Depends(enforce_request_limit)])
def portal(account: AuthenticatedUser, billing: BillingService, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    try:
        return {"url": billing.portal(account)}
    except stripe.StripeError:
        raise billing_problem(
            503, "stripe_unavailable", "Management is temporarily unavailable"
        ) from None


def create_billing(settings: Settings) -> Billing | None:
    if settings.stripe_secret_key is None:
        return None
    return Billing(
        settings,
        stripe.StripeClient(
            settings.stripe_secret_key.get_secret_value(),
            max_network_retries=2,
        ),
    )


async def read_stripe_notification(request: Request) -> tuple[bytes, int]:
    received = clock.utc_milliseconds()
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 1024 * 1024:
            raise billing_problem(
                413, "stripe_payload_too_large", "Stripe notification is too large"
            )
        body.extend(chunk)
    return bytes(body), received


@router.post("/billing/stripe/webhook", status_code=204)
def stripe_webhook(
    request: Request,
    payload: Annotated[tuple[bytes, int], Depends(read_stripe_notification)],
    billing: BillingService,
) -> Response:
    body, received = payload
    signature = request.headers.get("Stripe-Signature", "")
    secret = billing.settings.stripe_webhook_secret
    assert secret is not None
    try:
        event = stripe.Webhook.construct_event(body, signature, secret.get_secret_value())
    except ValueError, stripe.SignatureVerificationError:
        raise billing_problem(
            400, "stripe_signature_invalid", "Invalid Stripe notification"
        ) from None
    try:
        StripeReconciliation(billing).event(event.to_dict(), received)
    except stripe.StripeError as error:
        logger.warning(
            "billing outcome=stripe_request_failed event_type=%s status=%s code=%s",
            event.type,
            error.http_status,
            error.code,
        )
        raise billing_problem(
            503, "stripe_unavailable", "Stripe notification can be retried"
        ) from None
    return Response(status_code=204)
