from django.contrib import admin

from .models import AuditEvent


@admin.register(AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    list_display = ("created_at", "action", "severity", "actor_label", "target_repr", "ip_address")
    list_filter = ("severity", "actor_type")
    search_fields = ("action", "target_repr", "actor_label")

    def has_change_permission(self, request, obj=None):
        return False
