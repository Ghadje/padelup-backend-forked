from django.urls import path

from .autobook import (
    AppleNotificationsView, AutoBookingAccessView, AutoBookingSubscriptionView, AutoBookingUseView,
    GoogleNotificationsView,
)
from .dashboard import PlusDashboardView

# PadelUp+ : réservation auto payante (abonnement App Store ou Google Play, réservations offertes).
urlpatterns = [
    path('store/autobook/', AutoBookingAccessView.as_view(), name='autobook_access'),
    path('store/autobook/subscription/', AutoBookingSubscriptionView.as_view(), name='autobook_subscription'),
    path('store/autobook/use/', AutoBookingUseView.as_view(), name='autobook_use'),
    path('store/apple/notifications/', AppleNotificationsView.as_view(), name='apple_notifications'),
    path('store/google/notifications/', GoogleNotificationsView.as_view(), name='google_notifications'),
    # Dashboard d'administration : abonnés et réservations auto.
    path('store/admin/plus/', PlusDashboardView.as_view(), name='plus_dashboard'),
]
