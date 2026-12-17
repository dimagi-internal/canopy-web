from django.contrib import admin

from .models import AwsBillingMonth, AwsBillingUpload


@admin.register(AwsBillingUpload)
class AwsBillingUploadAdmin(admin.ModelAdmin):
    list_display = ("account", "generated", "uploaded_at", "uploaded_by")
    readonly_fields = ("account", "generated", "uploaded_at", "uploaded_by", "report")


@admin.register(AwsBillingMonth)
class AwsBillingMonthAdmin(admin.ModelAdmin):
    list_display = ("account", "month", "partial", "total", "as_of")
    list_filter = ("account", "partial")
    readonly_fields = ("account", "month", "partial", "as_of", "total", "apps", "by_pool", "top_lines", "upload")
