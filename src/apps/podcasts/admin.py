from django.contrib import admin

from .models import Episode


@admin.register(Episode)
class EpisodeAdmin(admin.ModelAdmin):
    list_display = ("id", "broadcast_date", "created_at")
    list_filter = ("broadcast_date", "created_at")
    search_fields = ("=id",)
    fields = readonly_fields = ("id", "broadcast_date", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
