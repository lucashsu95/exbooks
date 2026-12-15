"""
部署前檢查：資料庫裡有沒有 seed 的示範帳號（#28）。

舊版 seed 會用固定密碼（admin12345、reader12345）建立 admin、reader。
正式環境若跑過，這兩個帳號等於公開密碼的管理員。這個指令找出示範帳號，
密碼仍是固定密碼時回傳非 0，部署腳本可以直接用它擋下來。
"""

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from core.management.commands.seed import DEMO_ACCOUNTS


class Command(BaseCommand):
    help = "檢查資料庫裡有沒有 seed 的示範帳號，有固定密碼的帳號時回傳錯誤"

    def handle(self, *args, **options):
        weak = []
        found = 0
        for acct in DEMO_ACCOUNTS:
            users = User.objects.filter(
                Q(username=acct["username"]) | Q(email__iexact=acct["email"])
            )
            for user in users:
                found += 1
                fixed = user.check_password(acct["password"])
                label = f"{user.username}（{user.email}）"
                if fixed:
                    weak.append(label)
                    self.stdout.write(self.style.ERROR(f"  {label}：仍是固定示範密碼"))
                else:
                    self.stdout.write(self.style.WARNING(f"  {label}：示範帳號存在"))
        if weak:
            raise CommandError(
                "有示範帳號仍是固定密碼：" + "、".join(weak)
                + "。請刪除這些帳號或更換密碼後再部署。"
            )
        if found:
            self.stdout.write(
                self.style.WARNING("示範帳號存在但不是固定密碼，確認是否要保留。")
            )
        else:
            self.stdout.write(self.style.SUCCESS("沒有示範帳號。"))
