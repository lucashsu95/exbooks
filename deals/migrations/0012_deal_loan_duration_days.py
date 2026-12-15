# 只新增交易借期欄位（#11 交易條款中途被改）。

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("deals", "0011_deal_meeting_confirmation"),
    ]

    operations = [
        migrations.AddField(
            model_name="deal",
            name="loan_duration_days",
            field=models.PositiveSmallIntegerField(
                blank=True,
                help_text="申請時鎖定的借期（僅 LN/TF）；面交完成時依此計算到期日",
                null=True,
                verbose_name="借閱天數",
            ),
        ),
    ]
