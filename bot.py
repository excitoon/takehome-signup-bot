import asyncio
import logging
import os
import re
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import Message
from aiogram.utils.token import TokenValidationError
from dotenv import load_dotenv
from email_validator import EmailNotValidError, validate_email
from google.auth.exceptions import GoogleAuthError

from sheets import TECHNICAL_TAB, SheetsError, SignupSheet
from verification import (
    CODE_LIFETIME,
    CODE_PROMPT,
    EMAIL_PROMPT,
    NEW_CODE_PROMPT,
    VERIFIED_PROMPT,
    EmailDeliveryError,
    ResendSender,
    Verification,
    VerificationError,
)

SHEETS_UNAVAILABLE = 'Не удалось прочитать регистрацию. Попробуйте позже.'
logger = logging.getLogger(__name__)


def build_dispatcher() -> Dispatcher:
    router = Router()
    router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user)

    @router.message(CommandStart())
    async def start(message: Message, verification: Verification) -> None:
        user = message.from_user
        assert user is not None
        try:
            prompt = await verification.signup_prompt(str(user.id))
        except SheetsError as error:
            logger.warning('%s', error)
            await message.answer(SHEETS_UNAVAILABLE)
            return
        if prompt == EMAIL_PROMPT:
            prompt = f'Здравствуйте, {user.first_name}! {prompt}'
        elif prompt == VERIFIED_PROMPT:
            prompt = 'Всё в порядке. Email уже сохранён.'
        await message.answer(prompt)

    @router.message()
    async def signup(message: Message, verification: Verification) -> None:
        user = message.from_user
        assert user is not None
        text = (message.text or '').strip()
        if re.fullmatch(r'[0-9]{6}', text):
            await confirm_code(message, verification, str(user.id), text)
            return

        try:
            email = validate_email(text, check_deliverability=False).normalized
        except EmailNotValidError:
            try:
                prompt = await verification.signup_prompt(str(user.id))
            except SheetsError as error:
                logger.warning('%s', error)
                prompt = SHEETS_UNAVAILABLE
            if '@' in text or re.fullmatch(r'\S+\.\S+', text):
                prompt = f'Неверный формат email.\n{prompt}'
            await message.answer(prompt)
            return

        try:
            created = await verification.issue(str(user.id), user.username or '', user.full_name, email)
        except VerificationError as error:
            await message.answer(str(error))
            return
        except EmailDeliveryError as error:
            logger.warning('%s', error)
            await message.answer(
                f'Если письмо не пришло, попробуйте позже. {NEW_CODE_PROMPT}'
            )
            return
        except SheetsError as error:
            logger.warning('%s', error)
            await message.answer('Заявка не записана. Попробуйте позже.')
            return

        if created:
            expiry = f'Код из письма действует {CODE_LIFETIME // 60} минут.'
            await message.answer(f'{CODE_PROMPT}\n{expiry}')
        else:
            await message.answer('Этот email уже подтверждён.')

    dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
    dispatcher.include_router(router)
    return dispatcher


async def confirm_code(message: Message, verification: Verification, user_id: str, code: str) -> None:
    try:
        await verification.confirm_async(user_id, code)
    except VerificationError as error:
        await message.answer(str(error))
        return
    except SheetsError as error:
        logger.warning('%s', error)
        await message.answer('Ошибка подтверждения email. Попробуйте позже.')
        return

    await message.answer('Готово. Email подтверждён.')


def load_settings() -> None:
    settings_path = Path(__file__).with_name('.env')
    if credential_dir := os.environ.get('CREDENTIALS_DIRECTORY'):
        directory = Path(credential_dir)
        settings_path = directory / 'bot.env'
        os.environ.setdefault('GOOGLE_APPLICATION_CREDENTIALS', str(directory / 'sheets.json'))
    load_dotenv(settings_path, interpolate=False)


async def main() -> None:
    load_settings()
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    spreadsheet_id = os.environ.get('GOOGLE_SHEETS_SPREADSHEET_ID', '').strip()
    service_account = os.environ.get('GOOGLE_SHEETS_SERVICE_ACCOUNT', '').strip()
    tab = os.environ.get('GOOGLE_SHEETS_TAB', 'Задача 2').strip()
    secret = os.environ.get('VERIFICATION_SECRET', '').strip()
    if not token:
        raise SystemExit('Set TELEGRAM_BOT_TOKEN.')
    if not re.fullmatch(r'[A-Za-z0-9_-]+', spreadsheet_id):
        raise SystemExit('Set GOOGLE_SHEETS_SPREADSHEET_ID to the workbook ID.')
    if not tab or tab == TECHNICAL_TAB:
        raise SystemExit('Set GOOGLE_SHEETS_TAB to a distinct sheet title.')
    if len(secret) < 32:
        raise SystemExit('Set VERIFICATION_SECRET to a random secret of at least 32 characters.')
    sender = ResendSender.from_env()

    try:
        async with Bot(token) as bot:
            await bot.get_me()
            sheets = await asyncio.to_thread(SignupSheet.connect, spreadsheet_id, tab, service_account)
            verification = Verification(sheets, sender, secret.encode())
            try:
                await verification.prepare()
                await build_dispatcher().start_polling(
                    bot,
                    verification=verification,
                    tasks_concurrency_limit=8,
                    tasks_shutdown_timeout=30,
                    close_bot_session=False,
                )
            finally:
                await verification.close()
    except SheetsError as error:
        raise SystemExit(str(error)) from None
    except (GoogleAuthError, TelegramAPIError, TokenValidationError) as error:
        raise SystemExit(f'Startup failed ({type(error).__name__}). Check bot token and Google credentials.') from None


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    asyncio.run(main())
