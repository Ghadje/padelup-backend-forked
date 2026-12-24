from django.contrib import admin

from .models import CompatCount


@admin.register(CompatCount)
class CompatCountAdmin(admin.ModelAdmin):
    list_display = ('game', 'device', 'great', 'playable', 'broken', 'updated_at')
    list_filter = ('device',)
    search_fields = ('game',)
