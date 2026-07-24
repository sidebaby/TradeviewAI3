"""
Billing service: Stripe Checkout, Portal, and webhook processing.

This service manages the entire subscription lifecycle:
- Checkout: Creates Stripe Checkout sessions for plan upgrades
- Portal: Creates Stripe Customer Portal sessions for plan management
- Webhooks: Processes Stripe events to update subscription state

Architecture:
- Stateless orchestrator with injected DB session and settings
- Idempotent webhook processing (BillingEvent primary key = Stripe event ID)
- Row-level locking on Subscription (SELECT ... FOR UPDATE) for concurrency safety
- Tier resolution: metadata first, then price ID matching (robust fallback)

Revenue flow:
    User clicks "Upgrade" → create_checkout() → Stripe Checkout page
    → User pays → Stripe sends checkout.session.completed webhook
    → process_webhook() updates Subscription → EntitlementService sees new tier
    → User unlocks Pro/Elite features

Security:
- Webhook signature verification (Stripe SDK)
- Body size limit (1MB) enforced at router level
- Idempotent processing (duplicate events are safely ignored)
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import stripe
from sqlalchemy import select
from sqlalchemy.orm import Session

from tradeview_pro.core.config import Settings
from tradeview_pro.domain.entitlements import Tier
from tradeview_pro.infrastructure.database.models import BillingEvent, Subscription


class BillingUnavailable(RuntimeError):
    """Raised when billing infrastructure is not configured or unreachable."""
    pass


class BillingService:
    """
    Stripe billing orchestration service.

    Instantiated per-request with the current DB session and settings.
    Sets stripe.api_key on initialization (idempotent, thread-safe for reads).

    Thread safety: stripe.api_key is a module-level global. Setting it per-request
    is safe because all requests use the same key. In a multi-tenant Stripe Connect
    scenario, this would need per-request key injection (future consideration).
    """

    def __init__(self, db: Session, settings: Settings) -> None:
        """
        Initialize with request-scoped dependencies.

        Args:
            db: Active database session.
            settings: Application settings (Stripe keys, price IDs, web_origin).
        """
        self.db = db
        self.settings = settings
        stripe.api_key = settings.stripe_secret_key.get_secret_value()

    def create_checkout(self, organization_id: str, email: str, tier: Tier) -> str:
        """
        Create a Stripe Checkout session for plan upgrade.

        Features:
        - Automatic tax calculation (requires Stripe Tax configuration)
        - Promotion code support
        - Existing customer reuse (if customer_id exists)
        - Organization ID in metadata (for webhook routing)

        Args:
            organization_id: The organization upgrading.
            email: User's email (for new Stripe customer creation).
            tier: Target tier (PRO or ELITE only).

        Returns:
            Stripe Checkout URL (redirect target).

        Raises:
            ValueError: If tier is not PRO or ELITE.
            BillingUnavailable: If Stripe is not configured or URL not returned.
        """
        if tier not in {Tier.PRO, Tier.ELITE}:
            raise ValueError("Only paid plans can enter checkout")

        price_id = (
            self.settings.stripe_pro_price_id
            if tier is Tier.PRO
            else self.settings.stripe_elite_price_id
        )

        if not stripe.api_key or not price_id:
            raise BillingUnavailable("Billing is not configured")

        subscription = self._subscription(organization_id)

        session = stripe.checkout.Session.create(
            mode="subscription",
            line_items=[{"price": price_id, "quantity": 1}],
            customer=subscription.customer_id or None,
            customer_email=None if subscription.customer_id else email,
            client_reference_id=organization_id,
            metadata={"organization_id": organization_id, "tier": tier.value},
            subscription_data={
                "metadata": {"organization_id": organization_id, "tier": tier.value}
            },
            success_url=f"{self.settings.web_origin}/billing/success?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{self.settings.web_origin}/settings/billing",
            automatic_tax={"enabled": True},
            allow_promotion_codes=True,
        )

        if not session.url:
            raise BillingUnavailable("Stripe did not return a checkout URL")

        return str(session.url)

    def create_portal(self, organization_id: str) -> str:
        """
        Create a Stripe Customer Portal session for subscription management.

        Users can: update payment method, cancel subscription, view invoices,
        update billing email.

        Args:
            organization_id: The organization managing their subscription.

        Returns:
            Stripe Customer Portal URL.

        Raises:
            BillingUnavailable: If no Stripe customer exists for this org.
        """
        subscription = self._subscription(organization_id)

        if not stripe.api_key or not subscription.customer_id:
            raise BillingUnavailable("No Stripe customer exists")

        portal = stripe.billing_portal.Session.create(
            customer=subscription.customer_id,
            return_url=f"{self.settings.web_origin}/settings/billing",
        )
        return str(portal.url)

    def process_webhook(self, payload: bytes, signature: str) -> bool:
        """
        Process a Stripe webhook event idempotently.

        Flow:
        1. Verify signature (Stripe SDK)
        2. Check idempotency (BillingEvent primary key)
        3. Store event (for audit trail)
        4. Route to handler based on event type
        5. Update Subscription state

        Handled events:
        - checkout.session.completed: Link Stripe customer to organization
        - customer.subscription.created/updated: Update tier, status, period
        - customer.subscription.deleted: Downgrade to FREE

        Not yet handled (EP-009):
        - invoice.payment_failed: Dunning email sequence
        - customer.updated: Sync email/name changes

        Args:
            payload: Raw request body (bytes).
            signature: Stripe-Signature header value.

        Returns:
            True if event was processed, False if duplicate (already processed).

        Raises:
            BillingUnavailable: If Stripe webhook secret is not configured.
            ValueError: If signature verification fails (raised by Stripe SDK).
        """
        secret = self.settings.stripe_webhook_secret.get_secret_value()

        if not stripe.api_key or not secret:
            raise BillingUnavailable("Stripe webhook is not configured")

        # Signature verification (raises stripe.error.SignatureVerificationError on failure)
        event = stripe.Webhook.construct_event(payload, signature, secret)

        # Idempotency: skip already-processed events
        if self.db.get(BillingEvent, event["id"]):
            return False

        event_type = str(event["type"])
        obj = event["data"]["object"]

        # Store event for audit trail
        self.db.add(
            BillingEvent(
                provider_event_id=event["id"],
                event_type=event_type,
                payload=dict(event),
            )
        )

        # Route to handlers
        if event_type == "checkout.session.completed":
            organization_id = obj.get("client_reference_id") or obj.get("metadata", {}).get(
                "organization_id"
            )
            if organization_id:
                subscription = self._subscription(organization_id)
                subscription.customer_id = obj.get("customer")
                subscription.external_subscription_id = obj.get("subscription")

        elif event_type in {
            "customer.subscription.created",
            "customer.subscription.updated",
            "customer.subscription.deleted",
        }:
            organization_id = obj.get("metadata", {}).get("organization_id")
            if organization_id:
                subscription = self._subscription(organization_id)
                subscription.customer_id = obj.get("customer")
                subscription.external_subscription_id = obj.get("id")
                subscription.status = obj.get("status", "canceled")
                subscription.cancel_at_period_end = bool(obj.get("cancel_at_period_end", False))

                period_end = obj.get("current_period_end")
                subscription.current_period_end = (
                    datetime.fromtimestamp(period_end, tz=UTC) if period_end else None
                )

                subscription.tier = self._tier_from_subscription(obj).value

                if event_type == "customer.subscription.deleted":
                    subscription.tier = Tier.FREE.value

        return True

    # --- Internal Helpers ---

    def _tier_from_subscription(self, obj: Any) -> Tier:
        """
        Resolve tier from Stripe subscription object.

        Strategy (most reliable first):
        1. Check metadata.tier (set during checkout creation)
        2. Match price IDs against configured PRO/ELITE prices
        3. Default to FREE

        This dual strategy handles edge cases where metadata is missing
        (e.g., subscriptions created directly in Stripe dashboard).
        """
        metadata_tier = obj.get("metadata", {}).get("tier")
        if metadata_tier in {Tier.PRO.value, Tier.ELITE.value}:
            return Tier(metadata_tier)

        prices = [item.get("price", {}).get("id") for item in obj.get("items", {}).get("data", [])]

        if self.settings.stripe_elite_price_id in prices:
            return Tier.ELITE
        if self.settings.stripe_pro_price_id in prices:
            return Tier.PRO

        return Tier.FREE

    def _subscription(self, organization_id: str) -> Subscription:
        """
        Get or create the organization's subscription row.

        Uses SELECT ... FOR UPDATE to prevent race conditions when
        multiple webhooks arrive concurrently for the same organization.

        If no subscription exists (shouldn't happen after registration,
        but defensive), creates one with free tier.
        """
        subscription = self.db.scalar(
            select(Subscription)
            .where(Subscription.organization_id == organization_id)
            .with_for_update()
        )

        if not subscription:
            subscription = Subscription(
                organization_id=organization_id, tier="free", status="active"
            )
            self.db.add(subscription)
            self.db.flush()

        return subscription