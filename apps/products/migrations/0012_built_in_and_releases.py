from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """`added_by`, `changed_by` and `changed_at` keep their columns: only the names in the code change,
    so those steps never reach the database."""

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("products", "0011_problem_source"),
    ]

    operations = [
        migrations.AddField("product", "built_in",
                            models.BooleanField(db_default=False, default=False, editable=False)),
        migrations.AddConstraint("product", models.UniqueConstraint(
            condition=models.Q(("built_in", True)), fields=("built_in",), name="product_one_built_in")),
        migrations.AddField("errorfeed", "releases", models.JSONField(blank=True, db_default={}, default=dict)),
        migrations.AlterField("productproblem", "source",
                              models.CharField(blank=True, db_default="", default="", max_length=12)),
        migrations.SeparateDatabaseAndState(state_operations=[
            migrations.AlterField("productarea", "proposed_by", models.ForeignKey(
                blank=True, db_column="proposed_by_id", null=True, on_delete=models.SET_NULL, related_name="+",
                to=settings.AUTH_USER_MODEL)),
            migrations.RenameField("productarea", "proposed_by", "added_by"),
            migrations.AlterField("productarea", "decided_by", models.ForeignKey(
                blank=True, db_column="decided_by_id", null=True, on_delete=models.SET_NULL, related_name="+",
                to=settings.AUTH_USER_MODEL)),
            migrations.RenameField("productarea", "decided_by", "changed_by"),
            migrations.AlterField("productarea", "decided_at",
                                  models.DateTimeField(blank=True, db_column="decided_at", null=True)),
            migrations.RenameField("productarea", "decided_at", "changed_at"),
        ]),
    ]
