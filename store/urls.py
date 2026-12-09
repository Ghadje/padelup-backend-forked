from django.urls import path

from .autobook import (
    AppleNotificationsView, AutoBookingAccessView, AutoBookingSubscriptionView, AutoBookingUseView,
    GoogleNotificationsView,
)

# PadelUp+ : réservation auto payante (abonnement App Store ou Google Play, réservations offertes).
urlpatterns = [
    path('store/autobook/', AutoBookingAccessView.as_view(), name='autobook_access'),
    path('store/autobook/subscription/', AutoBookingSubscriptionView.as_view(), name='autobook_subscription'),
    path('store/autobook/use/', AutoBookingUseView.as_view(), name='autobook_use'),
    path('store/apple/notifications/', AppleNotificationsView.as_view(), name='apple_notifications'),
    path('store/google/notifications/', GoogleNotificationsView.as_view(), name='google_notifications'),
]
