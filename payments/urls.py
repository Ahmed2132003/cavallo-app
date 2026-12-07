"""
Payments URLs, mounted at api/v1/payments/ in config/urls.py.

* webhook/kashier/ (Part KASH1): called by the gateway, unauthenticated by
  necessity, secured by signature verification (payments/views.py).
* initiate/ (Part P-092): called by the Web Dashboard on behalf of an
  authenticated Business owner (payments/initiate_views.py).
"""

from django.urls import path

from payments.checkout_views import (
    SubscriptionCheckoutStatusView,
    SubscriptionCheckoutView,
)
from payments.initiate_views import PaymentInitiateView
from payments.views import KashierWebhookView

urlpatterns = [
    path(
        "webhook/kashier/",
        KashierWebhookView.as_view(),
        name="kashier-webhook",
    ),
    path("initiate/", PaymentInitiateView.as_view(), name="payment-initiate"),
    # BE-07: storage-plan checkout + polling (merchants only).
    path(
        "subscriptions/checkout/",
        SubscriptionCheckoutView.as_view(),
        name="subscription-checkout",
    ),
    path(
        "subscriptions/checkout/<int:payment_id>/status/",
        SubscriptionCheckoutStatusView.as_view(),
        name="subscription-checkout-status",
    ),
]
