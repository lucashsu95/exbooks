from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("books", "0010_sharedbook_cover_image"),
    ]

    operations = [
        migrations.AddField(
            model_name="officialbook",
            name="catalog_verified",
            field=models.BooleanField(
                default=False,
                help_text="書名、作者、出版社來自外部書目（Google Books）；未查證的書目由使用者自填，請管理員抽查",
                verbose_name="書目已查證",
            ),
        ),
    ]
