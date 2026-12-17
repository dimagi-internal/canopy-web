"""The labs AWS bill, month by month and split per app, as uploaded to canopy-web.

canopy-web does not read AWS. The numbers come from Ada's `bin/ada-aws-spend --json`
(Cost Explorer's billed lines, plus Ada's per-app split of them) and are uploaded here,
by Ada or by a superuser from `/aws-billing`. Each upload is kept whole
(`AwsBillingUpload.report`), and each month it covers becomes one `AwsBillingMonth` row,
so the trend outlives the short window any one upload reports.

A month already held is replaced only by an upload generated on the same day or later:
a re-upload of an old file never rolls a month back. The current month arrives as a
partial (month-to-date) row and becomes complete once an upload covers it in full.
"""
from django.conf import settings
from django.db import models


class AwsBillingUpload(models.Model):
    account = models.CharField(max_length=20)
    #: The day the report was generated (its Cost Explorer reads end there).
    generated = models.DateField()
    uploaded_at = models.DateTimeField(auto_now_add=True, db_index=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name="+")
    #: The report as uploaded: windows, weights, running services, ECR repos,
    #: attribution-health findings.
    report = models.JSONField()

    class Meta:
        ordering = ["-uploaded_at"]

    def __str__(self) -> str:
        return f"{self.account} as of {self.generated}"


class AwsBillingMonth(models.Model):
    account = models.CharField(max_length=20)
    #: "YYYY-MM".
    month = models.CharField(max_length=7)
    #: Month to date: the month was not over when its upload was generated.
    partial = models.BooleanField(default=False)
    as_of = models.DateField()
    total = models.DecimalField(max_digits=12, decimal_places=2)
    #: {app: {"direct": $, "shared_est": $}}
    apps = models.JSONField(default=dict)
    #: {app: {pool: $}}
    by_pool = models.JSONField(default=dict)
    #: [[service, usage_type, $], ...], the biggest billed lines.
    top_lines = models.JSONField(default=list)
    upload = models.ForeignKey(AwsBillingUpload, on_delete=models.CASCADE, related_name="months")

    class Meta:
        ordering = ["account", "month"]
        constraints = [models.UniqueConstraint(fields=["account", "month"], name="aws_billing_one_row_per_month")]

    def __str__(self) -> str:
        return f"{self.account} {self.month}{' (MTD)' if self.partial else ''}"
