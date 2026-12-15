import random
import secrets

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import UserProfile
from books.models import BookSet, OfficialBook, SharedBook
from deals.models import Deal, DealMessage, LoanExtension, Notification, Rating


# 示範帳號。DEBUG=True（本地開發）用下面的固定密碼，clone 後執行 seed 就能直接登入；
# DEBUG=False 加 --force 時改用每次隨機產生的密碼，只印一次（#28）。
DEMO_ACCOUNTS = [
    {
        "username": "admin",
        "email": "admin@example.com",
        "password": "admin12345",
        "is_staff": True,
        "is_superuser": True,
        "role": "管理員（可進 /admin/）",
    },
    {
        "username": "reader",
        "email": "reader@example.com",
        "password": "reader12345",
        "is_staff": False,
        "is_superuser": False,
        "role": "一般會員",
    },
]
_ADMIN = next(a for a in DEMO_ACCOUNTS if a["is_superuser"])


class Command(BaseCommand):
    help = "Generate fake data for Exbooks"

    def add_arguments(self, parser):
        parser.add_argument(
            "--amount",
            type=str,
            choices=["small", "medium", "large"],
            default="small",
            help="Amount of data to generate (default: small)",
        )
        parser.add_argument(
            "--clear",
            action="store_true",
            default=True,
            help="Clear existing data before seeding (default: True)",
        )
        parser.add_argument(
            "--no-clear",
            action="store_false",
            dest="clear",
            help="Do not clear existing data before seeding",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            default=False,
            help="DEBUG=False 時仍執行（會清資料；示範帳號改用隨機密碼）",
        )
        parser.add_argument(
            "--noinput",
            "--no-input",
            action="store_false",
            dest="interactive",
            default=True,
            help="DEBUG=False 加 --force 時不再詢問確認",
        )

    def handle(self, *args, **options):
        if not settings.DEBUG and not options["force"]:
            raise CommandError(
                "拒絕執行：DEBUG=False（疑似正式環境）。seed 會清除資料並建立"
                f"示範管理員帳號（{_ADMIN['email']}）。"
                "若確定要在此環境執行，請加上 --force。"
            )

        # 非本地開發不用固定密碼：每個示範帳號產生一組隨機密碼
        self.random_passwords = not settings.DEBUG
        if self.random_passwords and options["interactive"]:
            self._confirm_force()

        amount = options["amount"]
        clear = options["clear"]

        # 清資料前先檢查，避免清到一半才發現既有帳號不能動
        self._check_existing_demo_accounts(clear)

        if clear:
            self._clear_data()

        self._generate_data(amount)

    def _clear_data(self):
        self.stdout.write("Clearing existing data...")

        with transaction.atomic():
            Rating.objects.all().delete()
            DealMessage.objects.all().delete()
            LoanExtension.objects.all().delete()
            Notification.objects.all().delete()
            Deal.objects.all().delete()
            SharedBook.objects.all().delete()
            BookSet.objects.all().delete()
            OfficialBook.objects.all().delete()
            UserProfile.objects.all().delete()
            User.objects.filter(is_superuser=False).delete()

        self.stdout.write(
            self.style.SUCCESS("Existing data cleared (Superusers preserved).")
        )

    def _confirm_force(self):
        """DEBUG=False 加 --force 時再確認一次（--noinput 可略過）。"""
        db_name = settings.DATABASES["default"]["NAME"]
        self.stdout.write(
            self.style.WARNING(
                f"即將清除資料庫 {db_name} 的資料並建立示範帳號（DEBUG=False）。"
            )
        )
        answer = input("確定要繼續請輸入 yes：")
        if answer.strip() != "yes":
            raise CommandError("已取消。")

    def _demo_mismatch(self, user, acct):
        """既有帳號與示範帳號定義不符的地方；隨機密碼模式不比對密碼。"""
        problems = []
        if user.email != acct["email"]:
            problems.append("email")
        if user.is_staff != acct["is_staff"] or user.is_superuser != acct["is_superuser"]:
            problems.append("權限")
        if not self.random_passwords and not user.check_password(acct["password"]):
            problems.append("密碼")
        return problems

    def _check_existing_demo_accounts(self, clear):
        """
        同名帳號已存在且跟示範帳號定義不符時中止，不覆寫（#28）。

        clear 時非 superuser 會被清掉重建，只需檢查會留下來的帳號。
        """
        for acct in DEMO_ACCOUNTS:
            user = User.objects.filter(username=acct["username"]).first()
            if user is None or (clear and not user.is_superuser):
                continue
            problems = self._demo_mismatch(user, acct)
            if problems:
                raise CommandError(
                    f"帳號 {acct['username']} 已存在，且{'、'.join(problems)}"
                    "與示範帳號不同。seed 不會覆寫既有帳號，請先自行處理這個帳號再執行。"
                )

    def _ensure_demo_accounts(self):
        """建立示範帳號並把 email 標記為已驗證；既有且相符的帳號不改密碼。"""
        from allauth.account.models import EmailAddress

        self.stdout.write("Ensuring demo accounts...")
        for acct in DEMO_ACCOUNTS:
            user, created = User.objects.get_or_create(username=acct["username"])
            if not created and self._demo_mismatch(user, acct):
                # handle() 已先檢查過，這裡只防程式流程改動後漏檢
                raise CommandError(f"帳號 {acct['username']} 與示範帳號不同，不覆寫。")
            password = acct["password"]
            if created:
                if self.random_passwords:
                    password = secrets.token_urlsafe(16)
                user.email = acct["email"]
                user.is_staff = acct["is_staff"]
                user.is_superuser = acct["is_superuser"]
                user.set_password(password)
                user.save()
            elif self.random_passwords:
                if user.check_password(acct["password"]):
                    # 舊版 seed 留下的固定密碼帳號：強制換成隨機密碼（#28）
                    password = secrets.token_urlsafe(16)
                    user.set_password(password)
                    user.save(update_fields=["password"])
                    self.stdout.write(
                        self.style.WARNING(
                            f"  {acct['email']} 原本是固定示範密碼，已改成下面的隨機密碼。"
                        )
                    )
                else:
                    password = "（既有帳號，保留原密碼）"

            email, _ = EmailAddress.objects.get_or_create(
                user=user,
                email=acct["email"],
                defaults={"verified": True, "primary": True},
            )
            email.verified = True
            email.primary = True
            email.save()
            # 同一用戶可能有舊的 EmailAddress 殘留，primary 必須唯一
            EmailAddress.objects.filter(user=user).exclude(pk=email.pk).update(
                primary=False
            )

            action = "created" if created else "existing"
            self.stdout.write(
                self.style.SUCCESS(
                    f"  {acct['email']} / {password} ({acct['role']}, {action})"
                )
            )

    def _assign_demo_books(self):
        """把現有的可移轉書各綁一本給 admin / reader，方便立即測試借用功能。"""
        demo_users = User.objects.filter(
            username__in=[acct["username"] for acct in DEMO_ACCOUNTS]
        )
        candidates = (
            SharedBook.objects.filter(status=SharedBook.Status.TRANSFERABLE)
            .exclude(owner__in=demo_users)
            .select_related("official_book", "owner")
        )
        assigned = 0
        for user in demo_users:
            book = candidates.exclude(owner_id=user.id).first()
            if book is None:
                break
            book.owner = user
            book.keeper = user
            book.save(update_fields=["owner", "keeper", "updated_at"])
            assigned += 1
            self.stdout.write(
                self.style.SUCCESS(
                    f"  {user.username} 綁定：{book.official_book.title} ({book.pk})"
                )
            )
        if assigned < demo_users.count():
            self.stdout.write(
                self.style.WARNING("  可移轉書不足，示範帳號綁定未完成。")
            )

    def _generate_data(self, amount):
        self.stdout.write(f"Generating {amount} data...")

        try:
            from tests import factories
        except ImportError:
            raise CommandError(
                "Missing dependencies. Please run 'pip install -e \".[dev,test]\"' to use this command."
            )

        config = {
            "small": {"users": 10, "official_books": 20, "shared_books": 30},
            "medium": {"users": 30, "official_books": 50, "shared_books": 100},
            "large": {"users": 100, "official_books": 200, "shared_books": 500},
        }
        counts = config.get(amount, config["small"])

        with transaction.atomic():
            # 0. Fixed demo accounts (see DEMO_ACCOUNTS)
            self._ensure_demo_accounts()

            # 1. Users
            profiles = factories.UserProfileFactory.create_batch(counts["users"])
            users = [p.user for p in profiles]
            if self.random_passwords:
                # 假用戶的共用密碼（testpass123）只給本地開發；其他環境改成無法登入
                User.objects.filter(pk__in=[u.pk for u in users]).update(
                    password=make_password(None)
                )
            self.stdout.write(f"Created {len(users)} users with profiles.")

            # 2. OfficialBooks
            official_books = factories.OfficialBookFactory.create_batch(
                counts["official_books"]
            )
            self.stdout.write(f"Created {len(official_books)} official books.")

            # 3. SharedBooks
            shared_books_count = 0
            for _ in range(counts["shared_books"]):
                owner = random.choice(users)
                official_book = random.choice(official_books)
                status = random.choice(
                    [SharedBook.Status.TRANSFERABLE, SharedBook.Status.OCCUPIED]
                )
                factories.SharedBookFactory.create(
                    owner=owner,
                    keeper=owner,
                    official_book=official_book,
                    status=status,
                )
                shared_books_count += 1

            self.stdout.write(f"Created {shared_books_count} shared books.")

            # 4. 示範帳號各綁一本現有的可移轉書，方便立即測試借用功能
            self._assign_demo_books()

            # 5. Deals for occupied books
            occupied_books = SharedBook.objects.filter(
                status=SharedBook.Status.OCCUPIED
            )
            deals_count = 0
            for sb in occupied_books:
                other_users = [u for u in users if u != sb.owner]
                if not other_users:
                    continue

                applicant = random.choice(other_users)
                factories.DealFactory.create(
                    shared_book=sb,
                    applicant=applicant,
                    responder=sb.owner,
                    status=Deal.Status.MEETED,
                    deal_type=Deal.DealType.LOAN,
                    previous_book_status=SharedBook.Status.TRANSFERABLE,
                )
                sb.keeper = applicant
                sb.save()
                deals_count += 1

            self.stdout.write(f"Created {deals_count} deals for occupied books.")

        self.stdout.write(
            self.style.SUCCESS(f"Successfully generated {amount} data for Exbooks.")
        )
