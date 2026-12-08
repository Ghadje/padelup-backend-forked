from django.urls import path

from .autobook import AppleNotificationsView, AutoBookingAccessView, AutoBookingSubscriptionView, AutoBookingUseView

# PadelUp+ : réservation auto payante (abonnement App Store, réservations offertes).
urlpatterns = [
    path('store/autobook/', AutoBookingAccessView.as_view(), name='autobook_access'),
    path('store/autobook/subscription/', AutoBookingSubscriptionView.as_view(), name='autobook_subscription'),
    path('store/autobook/use/', AutoBookingUseView.as_view(), name='autobook_use'),
    path('store/apple/notifications/', AppleNotificationsView.as_view(), name='apple_notifications'),
]
