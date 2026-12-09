import asyncio
import json

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from academy import telegram_sender as tg


def _mark_linked(me) -> None:
    """Sahifadagi "sessiya bekor qilingan" ogohlantirishini olib tashlaydi (veb orqali ulash bilan bir xil)."""
    from academy.models import SenderLink

    name = " ".join(filter(None, [getattr(me, "first_name", ""), getattr(me, "last_name", "")]))
    SenderLink.get()
    SenderLink.objects.filter(pk=1).update(
        telegram_id=me.id,
        telegram_name=name[:120],
        telegram_username=(getattr(me, "username", "") or "")[:64],
        linked_at=timezone.now(),
        revoked_at=None,
    )


class Command(BaseCommand):
    help = (
        "Test havolalarini yuboradigan Telegram akkauntiga ulanish (bir marta). Faqat "
        "TELEGRAM_SENDER_ID akkauntiga ruxsat beriladi. Interaktiv: argumentsiz. "
        "Ikki bosqichli (terminal so'roviga javob berib bo'lmaganda): avval --phone, "
        "Telegram'ga kelgan kod bilan --code (2FA bo'lsa --password ham)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--qr",
            action="store_true",
            help="QR-kod bilan ulanish (kod kelmasa): Telegram → Sozlamalar → Qurilmalar → "
            "Kompyuterni ulash",
        )
        parser.add_argument("--phone", help="1-bosqich: shu raqamga kirish kodini yuborish")
        parser.add_argument("--code", help="2-bosqich: Telegram'ga kelgan kod")
        parser.add_argument("--password", help="2 bosqichli tasdiqlash paroli (yoqilgan bo'lsa)")
        parser.add_argument("--check", action="store_true", help="Saqlangan sessiyani tekshirish")
        parser.add_argument("--logout", action="store_true", help="Sessiyani o'chirish")

    def handle(self, *args, qr, phone, code, password, check, logout, **options):
        if not (settings.TELEGRAM_API_ID and settings.TELEGRAM_API_HASH):
            raise CommandError(
                ".env faylga TELEGRAM_API_ID va TELEGRAM_API_HASH yozing "
                "(my.telegram.org → API development tools)."
            )
        if logout:
            action = self.logout()
        elif check:
            action = self.check_session()
        elif qr:
            action = self.qr_login(password)
        elif phone:
            action = self.send_code(phone)
        elif code or password:
            action = self.finish(code, password)
        else:
            action = self.interactive()
        try:
            asyncio.run(action)
        except tg.TelegramError as exc:
            raise CommandError(str(exc)) from exc

    # --- Saqlangan sessiya ---------------------------------------------------

    async def check_session(self):  # `check` — Django tizim tekshiruvi nomi
        if not tg.load_session():
            raise tg.TelegramError("Sessiya yo'q. `python manage.py telegram_login` bilan ulaning.")
        async with tg.connected(tg.make_client(tg.load_session())) as client:
            me = await tg.check_account(client)
        self.stdout.write(self.style.SUCCESS(f"Ulangan: {self.describe(me)}"))

    async def logout(self):
        session = tg.load_session()
        if session:
            async with tg.connected(tg.make_client(session)) as client:
                await client.log_out()
        tg.session_path().unlink(missing_ok=True)
        self.pending_path().unlink(missing_ok=True)
        self.stdout.write("Sessiya o'chirildi.")

    # --- Ikki bosqichli kirish (--phone, so'ng --code) --------------------------

    @staticmethod
    def pending_path():
        return tg.session_path().with_name(tg.session_path().name + ".pending")

    def save_pending(self, **data) -> None:
        path = self.pending_path()
        tg.session_path().parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        path.write_text(json.dumps(data))

    def load_pending(self) -> dict:
        try:
            return json.loads(self.pending_path().read_text())
        except (FileNotFoundError, ValueError) as exc:
            raise tg.TelegramError(
                "Avval kod so'rang: python manage.py telegram_login --phone +998XXXXXXXXX"
            ) from exc

    async def send_code(self, phone: str):
        phone = tg.normalize_phone(phone) or phone.strip()
        async with tg.connected(tg.make_client()) as client:
            sent = await client.send_code_request(phone)
            # Kod shu sessiyaga (auth key) bog'langan — 2-bosqichda aynan u kerak.
            self.save_pending(session=client.session.save(), phone=phone, hash=sent.phone_code_hash)
        self.stdout.write(
            self.style.SUCCESS(f"Kod {phone} akkauntining Telegram ilovasiga yuborildi.")
        )
        self.stdout.write("Endi: python manage.py telegram_login --code KOD")

    async def finish(self, code: str | None, password: str | None):
        from telethon import errors

        pending = self.load_pending()
        async with tg.connected(tg.make_client(pending["session"])) as client:
            try:
                if code and not pending.get("need_password"):
                    await client.sign_in(
                        pending["phone"], code.strip(), phone_code_hash=pending["hash"]
                    )
                elif password:
                    await client.sign_in(password=password)
                else:
                    raise tg.TelegramError("2 bosqichli parol kerak: --password PAROL")
            except errors.SessionPasswordNeededError:
                self.save_pending(**{**pending, "need_password": True})
                if not password:
                    raise tg.TelegramError(
                        "Akkauntda 2 bosqichli parol yoqilgan: "
                        "python manage.py telegram_login --password PAROL"
                    ) from None
                await client.sign_in(password=password)
            except (errors.PhoneCodeInvalidError, errors.PhoneCodeExpiredError) as exc:
                raise tg.TelegramError(
                    "Kod noto'g'ri yoki eskirgan. Qaytadan: telegram_login --phone ..."
                ) from exc
            except errors.PasswordHashInvalidError as exc:
                raise tg.TelegramError("2 bosqichli parol noto'g'ri.") from exc
            me = await self.accept(client)
        self.pending_path().unlink(missing_ok=True)
        self.stdout.write(self.style.SUCCESS(f"Ulandi: {self.describe(me)}."))

    # --- QR-kod bilan kirish ---------------------------------------------------
    # Telegram yangi API ilova/server IP'dan kirishda kodni ba'zan yetkazmaydi —
    # QR bilan esa kod umuman kerak emas: telefondagi ilova kirishni tasdiqlaydi.

    QR_ATTEMPTS = 6  # har biri ~30 s: jami ~3 daqiqa skanerlash uchun

    def show_qr(self, url: str, n: int) -> None:
        import qrcode

        code = qrcode.QRCode(border=2)
        code.add_data(url)
        self.stdout.write(
            f"\n[{n}/{self.QR_ATTEMPTS}] Telefoningizda: Telegram → Sozlamalar → Qurilmalar → "
            "“Kompyuterni ulash” (Link Desktop Device) va shu QR-kodni skanerlang:\n"
        )
        code.print_ascii(out=self.stdout._out, invert=True)
        self.stdout.flush()

    async def qr_login(self, password: str | None):
        from telethon import errors

        async with tg.connected(tg.make_client()) as client:
            qr = await client.qr_login()
            for n in range(1, self.QR_ATTEMPTS + 1):
                self.show_qr(qr.url, n)
                try:
                    await qr.wait(timeout=30)
                    break
                except asyncio.TimeoutError:
                    await qr.recreate()  # QR eskirdi — yangisi
                except errors.SessionPasswordNeededError:
                    if not password:
                        self.save_pending(session=client.session.save(), need_password=True)
                        raise tg.TelegramError(
                            "QR tasdiqlandi, lekin 2 bosqichli parol yoqilgan: "
                            "python manage.py telegram_login --password PAROL"
                        ) from None
                    try:
                        await client.sign_in(password=password)
                    except errors.PasswordHashInvalidError as exc:
                        raise tg.TelegramError("2 bosqichli parol noto'g'ri.") from exc
                    break
            else:
                raise tg.TelegramError("QR-kod skanerlanmadi. Qayta urinib ko'ring: --qr")
            me = await self.accept(client)
        self.pending_path().unlink(missing_ok=True)
        self.stdout.write(self.style.SUCCESS(f"Ulandi: {self.describe(me)}."))

    # --- Interaktiv kirish -----------------------------------------------------

    async def interactive(self):
        self.stdout.write(f"Ruxsat etilgan akkaunt ID: {tg.sender_id()}")
        client = tg.make_client()
        await client.start(
            phone=lambda: input("Telefon raqami (+998...): ").strip(),
            code_callback=lambda: input("Telegram'ga kelgan kod: ").strip(),
            password=lambda: input("2 bosqichli parol (bo'lmasa Enter): "),
        )
        try:
            me = await self.accept(client)
        finally:
            await client.disconnect()
        self.stdout.write(self.style.SUCCESS(f"Ulandi: {self.describe(me)}."))

    async def accept(self, client):
        """Faqat ruxsat etilgan akkauntning sessiyasini saqlaydi; boshqasidan chiqadi."""
        me = await client.get_me()
        if me.id != tg.sender_id():
            await client.log_out()
            raise tg.TelegramError(
                f"Bu akkaunt ({me.id}) ruxsat etilmagan — faqat {tg.sender_id()}. "
                "Sessiya saqlanmadi."
            )
        tg.save_session(client.session.save())
        await sync_to_async(_mark_linked)(me)
        self.stdout.write(f"Sessiya: {tg.session_path()} (maxfiy — hech kimga bermang).")
        return me

    @staticmethod
    def describe(me) -> str:
        name = " ".join(filter(None, [me.first_name, me.last_name]))
        username = f" @{me.username}" if me.username else ""
        return f"{name}{username} (ID {me.id})"
