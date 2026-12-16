from django.db import migrations


class Migration(migrations.Migration):
    """`AccountMenu` holds which items a person keeps under an entry now (account_menu 0004 copied these)."""
    dependencies = [("local_apps", "0006_menu_choice"), ("account_menu", "0004_copy_menus")]
    operations = [migrations.DeleteModel(name="LocalAppMenuChoice")]
