from django.db import migrations


class Migration(migrations.Migration):
    """`AccountMenu` holds what is in a person's menu now (account_menu 0004 copied the pins)."""
    dependencies = [("workspace_apps", "0008_app_menu_pins"), ("account_menu", "0004_copy_menus")]
    operations = [migrations.DeleteModel(name="AppMenuPin")]
