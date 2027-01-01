from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [("products", "0016_product_owner")]

    operations = [migrations.RemoveField(model_name="product", name="project")]
