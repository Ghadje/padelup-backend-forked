from django.contrib import admin

from .models import AutoBookingUse, StoreSubscription


@admin.register(StoreSubscription)
class StoreSubscriptionAdmin(admin.ModelAdmin):
    list_display = ('user', 'store', 'product_id', 'environment', 'expires_at', 'revoked_at', 'updated_at')
    list_filter = ('store', 'product_id', 'environment')
    search_fields = ('user__username', 'original_transaction_id', 'purchase_token')
    readonly_fields = [f.name for f in StoreSubscription._meta.fields]


@admin.register(AutoBookingUse)
class AutoBookingUseAdmin(admin.ModelAdmin):
    list_display = ('user', 'club_name', 'provider', 'start', 'free', 'created_at')
    list_filter = ('free', 'provider')
    search_fields = ('user__username', 'club_name')
