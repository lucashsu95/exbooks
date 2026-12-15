"""
把舊的 banned 群組轉成永久停權的違規處分（#16）。

banned 群組原本只在發起交易時被檢查，和 Violation、UserProfile 的停權欄位
各自獨立，三邊對不起來。之後停權一律以 Violation 為準，所以把群組成員轉成
永久停權處分、同步 profile 停權欄位，再把他們移出群組。
restricted 群組（限制借閱）不動。

反向遷移不做事：轉換後的處分可以在後台逐筆解除。
"""

from django.db import migrations
from django.utils import timezone

BANNED_GROUP = "banned"
DESCRIPTION = "由舊的 banned 群組轉換的永久停權"


def banned_group_to_violation(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Violation = apps.get_model("accounts", "Violation")
    UserProfile = apps.get_model("accounts", "UserProfile")

    group = Group.objects.filter(name=BANNED_GROUP).first()
    if group is None:
        return
    now = timezone.now()
    for user in group.user_set.all():
        already = Violation.objects.filter(
            user=user, action_type="permanent_suspension", is_active=True
        ).exists()
        if not already:
            Violation.objects.create(
                user=user,
                action_type="permanent_suspension",
                severity="severe",
                violation_type="other",
                description=DESCRIPTION,
                is_active=True,
            )
        UserProfile.objects.filter(user=user).update(
            is_suspended=True,
            suspension_end_date=None,
            suspension_reason=DESCRIPTION,
            updated_at=now,
        )
        user.groups.remove(group)


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0017_alter_appeal_evidence"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [
        migrations.RunPython(banned_group_to_violation, migrations.RunPython.noop),
    ]
