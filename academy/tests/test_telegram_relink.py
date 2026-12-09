"""Telegram'ni qayta ulash: "Qurilmalar"dan chiqarilgan sessiyani aniqlash, o'qituvchi va bosh ustoz
(umumiy akkaunt) uchun "Telegram ulanishi" bo'limi, QR orqali qayta ulash."""

import pathlib
import tempfile
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from academy import teachers
from academy import telegram_sender as tg
from academy.models import SenderLink, TeacherAccount

from . import factories as f
from .test_teachers import FakeClient as LinkClient
from .test_teachers import FakeQR

SENDER = 7730996406


class Unauthorized:
    """Sessiyasi bekor qilingan Telethon klienti."""

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def is_user_authorized(self):
        return False


def outgoing():
    return [tg.Outgoing(key=1, username="ali_v", phone="", first_name="Ali", text="t")]


class TmpSessionsMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = override_settings(
            TELEGRAM_SESSIONS_DIR=self.tmp.name,
            TELEGRAM_SESSION_FILE=str(pathlib.Path(self.tmp.name) / "owner.session"),
            TELEGRAM_API_ID=1,
            TELEGRAM_API_HASH="h",
            TELEGRAM_SENDER_ID=SENDER,
        )
        patcher.enable()
        self.addCleanup(patcher.disable)
        self.admin = f.user(username="ustoz", is_superuser=True, is_staff=True)

    def linked_teacher(self):
        teacher = f.user(username="malika", first_name="Malika")
        account = teachers.account_of(teacher)
        account.telegram_id, account.linked_at, account.telegram_name = 555, timezone.now(), "Malika"
        account.save()
        tg.save_teacher_session(teacher.pk, "teacher-session")
        return teacher


@mock.patch("academy.teachers.start_link")
class RevokedSessionTests(TmpSessionsMixin, TestCase):
    def test_teacher_kicked_from_devices_is_asked_to_relink(self, start_link):
        teacher = self.linked_teacher()
        with self.assertRaises(tg.SessionRevoked):
            tg.send_messages(outgoing(), client_factory=Unauthorized, account=tg.account_for(teacher))

        account = TeacherAccount.objects.get(user=teacher)
        self.assertFalse(account.is_linked)
        self.assertIsNotNone(account.revoked_at)
        self.assertEqual(account.link_status, TeacherAccount.Link.ERROR)
        self.assertFalse(tg.teacher_session_path(teacher.pk).exists())  # yaroqsiz kalit saqlanmaydi

        self.client.force_login(teacher)
        self.assertRedirects(self.client.get(reverse("dashboard")), reverse("teacher_telegram"))
        page = self.client.get(reverse("teacher_telegram"))
        self.assertContains(page, "bekor qilingan")
        self.assertContains(page, "Yangi QR-kod")
        start_link.assert_not_called()  # sababini ko'rsatamiz; QR — tugma bosilganda

        # Bosh ustoz ham ko'radi.
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("teacher_list")), "Telegram sessiyasi bekor qilingan")

    def test_owner_session_revoked_warns_admin(self, start_link):
        tg.save_session("owner-session")
        with self.assertRaises(tg.SessionRevoked):
            tg.send_messages(outgoing(), client_factory=Unauthorized)
        self.assertIsNotNone(SenderLink.get().revoked_at)
        self.assertTrue(tg.load_session())  # umumiy sessiya fayli o'chirilmaydi — faqat belgilanadi

        self.client.force_login(self.admin)
        dashboard = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard, "Telegram sessiyasi bekor qilingan")
        self.assertContains(dashboard, reverse("sender_telegram"))
        page = self.client.get(reverse("sender_telegram"))
        self.assertContains(page, "Sessiya bekor qilingan")
        self.assertContains(page, "QR orqali ulash")

    def test_teacher_cannot_open_owner_page(self, start_link):
        teacher = self.linked_teacher()
        self.client.force_login(teacher)
        # Umumiy akkaunt sahifasi o'qituvchiga yopiq (middleware o'z sahifasiga qaytaradi).
        self.assertRedirects(self.client.get(reverse("sender_telegram")), reverse("teacher_home"),
                             fetch_redirect_response=False)
        self.client.post(reverse("sender_telegram_restart"))
        start_link.assert_not_called()

    def test_check_button_reports_status(self, start_link):
        teacher = self.linked_teacher()
        self.client.force_login(teacher)
        me = SimpleNamespace(id=555, first_name="Malika", last_name="")
        with mock.patch.object(tg, "check_session", return_value=me):
            page = self.client.post(reverse("teacher_telegram_check"), follow=True)
        self.assertContains(page, "Telegram ishlayapti")

        with mock.patch.object(tg, "check_session", side_effect=tg.SessionRevoked("x")):
            page = self.client.post(reverse("teacher_telegram_check"), follow=True)
        self.assertContains(page, "QR-kod orqali qayta ulang")

    def test_linked_teacher_can_relink_without_losing_session_first(self, start_link):
        teacher = self.linked_teacher()
        self.client.force_login(teacher)
        self.client.post(reverse("teacher_telegram_restart"))
        self.assertTrue(start_link.call_args.kwargs["force"])
        self.assertTrue(TeacherAccount.objects.get(user=teacher).is_linked)  # yangisi tayyor bo'lguncha ishlaydi
        self.assertTrue(tg.teacher_session_path(teacher.pk).exists())

    def test_cli_relink_clears_warning(self, start_link):
        from academy.management.commands.telegram_login import _mark_linked

        SenderLink.objects.filter(pk=SenderLink.get().pk).update(revoked_at=timezone.now())
        _mark_linked(SimpleNamespace(id=SENDER, first_name="Bosh", last_name="", username="bosh"))
        self.assertIsNone(SenderLink.get().revoked_at)

    def test_admin_starts_owner_relink(self, start_link):
        self.client.force_login(self.admin)
        self.client.post(reverse("sender_telegram_restart"))
        link = start_link.call_args.args[0]
        self.assertIsInstance(link, SenderLink)
        self.assertTrue(start_link.call_args.kwargs["force"])


class OwnerLinkFlowTests(TmpSessionsMixin, TransactionTestCase):
    def test_only_sender_account_is_accepted(self):
        class Stranger(LinkClient):
            logged_out = False

            async def get_me(self):
                return SimpleNamespace(id=111, first_name="Begona", last_name="", username="")

            async def log_out(self):
                Stranger.logged_out = True

        tg.save_session("old-session")
        link = SenderLink.get()
        teachers.run_link(link.pk, client_factory=lambda: Stranger(FakeQR([None])), kind=teachers.OWNER)
        link.refresh_from_db()
        self.assertEqual(link.link_status, SenderLink.Link.ERROR)
        self.assertIn(str(SENDER), link.link_error)
        self.assertTrue(Stranger.logged_out)  # begona akkauntda "qurilma" qolmaydi
        self.assertEqual(tg.load_session(), "old-session")  # eski sessiya tegilmaydi

    def test_sender_account_relinks_and_clears_warning(self):
        class Sender(LinkClient):
            async def get_me(self):
                return SimpleNamespace(id=SENDER, first_name="Bosh", last_name="Ustoz", username="bosh")

        SenderLink.objects.filter(pk=SenderLink.get().pk).update(revoked_at=timezone.now())
        teachers.run_link(1, client_factory=lambda: Sender(FakeQR([None])), kind=teachers.OWNER)
        link = SenderLink.get()
        self.assertEqual(link.link_status, SenderLink.Link.DONE)
        self.assertIsNone(link.revoked_at)
        self.assertEqual(link.telegram_username, "bosh")
        self.assertEqual(tg.load_session(), "new-session")
        self.assertEqual(tg.session_path().stat().st_mode & 0o777, 0o600)
        self.assertTrue(teachers.owner_linked())
