from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("account_menu", "0004_copy_menus")]
    operations = [migrations.DeleteModel(name="AccountMenuOrder")]
