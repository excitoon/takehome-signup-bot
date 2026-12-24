import asyncio
import hmac
import json
import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from time import time
from typing import TypeVar

from aiohttp import ClientError, ClientSession, ClientTimeout

from sheets import SIGNUP_FIRST_ROW, TECHNICAL_TAB, SheetsError, SignupSheet

CODE_LIFETIME = 600
MAX_ATTEMPTS = 5
RESEND_DELAY = 60
RATE_WINDOW = 900
MAX_SENDS_PER_CHAT_OR_EMAIL = 3
MAX_TOTAL_SENDS = 30
EMAIL_PROMPT = 'Пришлите email.'
CODE_PROMPT = 'Пришлите шестизначный код из письма.'
NEW_CODE_PROMPT = 'Запросите новый код. Пришлите тот же или новый email.'
VERIFIED_PROMPT = 'Email уже подтверждён.'
T = TypeVar('T')


class VerificationError(ValueError):
    pass


class EmailDeliveryError(RuntimeError):
    pass


@dataclass(frozen=True)
class ResendSender:
    api_key: str = field(repr=False)
    from_address: str

    @classmethod
    def from_env(cls) -> 'ResendSender':
        key = os.environ.get('RESEND_API_KEY', '').strip()
        address = os.environ.get('RESEND_FROM_EMAIL', '').strip()
        if not key or not address:
            raise SystemExit('Set RESEND_API_KEY and RESEND_FROM_EMAIL.')
        return cls(key, address)

    async def send(self, recipient: str, code: str, request_id: str) -> None:
        headers = {'Authorization': f'Bearer {self.api_key}', 'Idempotency-Key': f'novaskill/{request_id}'}
        message = {
            'from': self.from_address,
            'to': [recipient],
            'subject': 'Код подтверждения NovaSkill',
            'text': f'Код для Telegram: {code}\n\nСрок действия: {CODE_LIFETIME // 60} минут.',
            'tags': [{'name': 'flow', 'value': 'novaskill-signup'}],
        }
        try:
            async with ClientSession(timeout=ClientTimeout(total=10)) as session:
                async with session.post(
                    'https://api.resend.com/emails',
                    headers=headers,
                    json=message,
                    allow_redirects=False,
                ) as response:
                    if not 200 <= response.status < 300:
                        raise EmailDeliveryError(f'Resend returned HTTP {response.status}')
        except (ClientError, TimeoutError) as error:
            raise EmailDeliveryError(f'Resend request failed ({type(error).__name__})') from None


@dataclass(frozen=True)
class Challenge:
    request_id: str
    telegram: str
    address: str
    signup: str
    created: int
    expires: int
    digest: str = field(repr=False)
    attempts: int
    state: str = 'active'

    @classmethod
    def parse(cls, cells: list[str]) -> 'Challenge':
        request_id, telegram, address, signup, created, expires, digest, attempts, state = cells
        return cls(request_id, telegram, address, signup, int(created), int(expires), digest, int(attempts), state)

    def cells(self) -> list[str]:
        return [
            self.request_id,
            self.telegram,
            self.address,
            self.signup,
            str(self.created),
            str(self.expires),
            self.digest,
            str(self.attempts),
            self.state,
        ]


class Verification:
    def __init__(self, sheets: SignupSheet, sender: ResendSender, secret: bytes) -> None:
        self.sheets = sheets
        self.sender = sender
        self.secret = secret
        self._sheet_lock = asyncio.Lock()
        self._sheet_task: asyncio.Task[object] | None = None

    async def prepare(self) -> None:
        await self._sheet_transaction(self.sheets.prepare)

    async def close(self) -> None:
        await self._sheet_transaction(self.sheets.close)

    async def signup_prompt(self, user_id: str) -> str:
        return await self._sheet_transaction(self._signup_prompt, user_id)

    def _signup_prompt(self, user_id: str) -> str:
        records, history = self.read()
        latest = self.latest_challenge(history, self.sign('telegram', user_id))
        return self.prompt_for(records, user_id, latest[1] if latest else None)

    def prompt_for(
        self, records: list[tuple[int, list[str]]], user_id: str, challenge: Challenge | None
    ) -> str:
        signups = [cells for _, cells in records if len(cells) >= 5 and str(cells[1]) == user_id and cells[4]]
        if not signups:
            return EMAIL_PROMPT
        if challenge and challenge.state == 'active' and time() < challenge.expires:
            matching = self.find_signup(records, user_id, challenge.signup)
            if matching and matching[1][5] == 'not verified':
                return CODE_PROMPT
        if any(len(cells) < 6 or cells[5] != 'verified' for cells in signups):
            return NEW_CODE_PROMPT
        return VERIFIED_PROMPT

    async def _sheet_transaction(self, operation: Callable[..., T], *args: str) -> T:
        await self._sheet_lock.acquire()
        task = asyncio.create_task(asyncio.to_thread(operation, *args))
        # Keep the worker alive and the lock held if its handler is cancelled.
        self._sheet_task = task
        task.add_done_callback(self._finish_sheet_transaction)
        return await asyncio.shield(task)

    def _finish_sheet_transaction(self, task: asyncio.Task[object]) -> None:
        self._sheet_task = None
        self._sheet_lock.release()
        if not task.cancelled():
            task.exception()

    def sign(self, *fields: str) -> str:
        payload = json.dumps(fields, ensure_ascii=False, separators=(',', ':')).encode()
        return hmac.digest(self.secret, payload, 'sha256').hex()

    def read(self) -> tuple[list[tuple[int, list[str]]], list[tuple[int, Challenge]]]:
        signups, challenges = self.sheets.read()
        records = [(row, cells) for row, cells in enumerate(signups, SIGNUP_FIRST_ROW) if cells]
        try:
            history = [(row, Challenge.parse(cells)) for row, cells in enumerate(challenges, 2) if cells]
        except (TypeError, ValueError):
            raise SheetsError('Invalid verification record in Google Sheets') from None
        return records, history

    def find_signup(
        self, records: list[tuple[int, list[str]]], user_id: str, signup_key: str
    ) -> tuple[int, list[str]] | None:
        return next(
            (
                (row, cells)
                for row, cells in records
                if len(cells) == 6 and str(cells[1]) == user_id and self.sign('signup', user_id, cells[4]) == signup_key
            ),
            None,
        )

    @staticmethod
    def latest_challenge(history: list[tuple[int, Challenge]], telegram_key: str) -> tuple[int, Challenge] | None:
        return next((entry for entry in reversed(history) if entry[1].telegram == telegram_key), None)

    async def issue(self, user_id: str, username: str, name: str, email: str) -> bool:
        code = f'{secrets.randbelow(1_000_000):06d}'
        request_id = secrets.token_hex(16)
        created = await self._sheet_transaction(self.begin, user_id, username, name, email, code, request_id)
        if created:
            await self.sender.send(email, code, request_id)
        return created

    def begin(self, user_id: str, username: str, name: str, email: str, code: str, request_id: str) -> bool:
        now = int(time())
        records, history = self.read()
        signup_key = self.sign('signup', user_id, email)
        matching = self.find_signup(records, user_id, signup_key)
        if matching and matching[1][5] == 'verified':
            return False

        telegram_key = self.sign('telegram', user_id)
        address_key = self.sign('address', email.casefold())
        recent = [item for _, item in history if now - item.created < RATE_WINDOW]
        chat_sends = [item for item in recent if item.telegram == telegram_key]
        email_sends = [item for item in recent if item.address == address_key]
        if (
            len(recent) >= MAX_TOTAL_SENDS
            or len(chat_sends) >= MAX_SENDS_PER_CHAT_OR_EMAIL
            or len(email_sends) >= MAX_SENDS_PER_CHAT_OR_EMAIL
            or any(now - item.created < RESEND_DELAY for item in email_sends)
        ):
            raise VerificationError('Слишком много запросов. Попробуйте позже.')

        challenge = Challenge(
            request_id,
            telegram_key,
            address_key,
            signup_key,
            now,
            now + CODE_LIFETIME,
            self.sign('code', request_id, code),
            MAX_ATTEMPTS,
        )
        date = datetime.fromtimestamp(now, UTC).isoformat(timespec='seconds')
        if matching is None:
            previous = self.latest_challenge(history, telegram_key)
            if previous and previous[1].state != 'verified':
                pending = self.find_signup(records, user_id, previous[1].signup)
                if pending and pending[1][5] == 'not verified':
                    matching = pending
        signup_row = matching[0] if matching else None
        if not records:
            signup_row = SIGNUP_FIRST_ROW
        changes = [
            self.sheets.row_change(
                self.sheets.tab,
                [date, user_id, username, name, email, 'not verified'],
                row=signup_row,
            ),
            self.sheets.row_change(TECHNICAL_TAB, challenge.cells()),
        ]
        for row, item in history:
            if item.telegram == telegram_key and item.state == 'active':
                changes.append(self.challenge_change(row, replace(item, state='expired', digest='')))
        self.sheets.write(*changes)
        return True

    def challenge_change(self, row: int, item: Challenge) -> dict:
        return self.sheets.row_change(TECHNICAL_TAB, item.cells(), row=row)

    async def confirm_async(self, user_id: str, code: str) -> None:
        await self._sheet_transaction(self.confirm, user_id, code)

    def confirm(self, user_id: str, code: str) -> None:
        records, history = self.read()
        latest = self.latest_challenge(history, self.sign('telegram', user_id))
        if latest is None:
            raise VerificationError(self.prompt_for(records, user_id, None))
        row, challenge = latest
        matching = self.find_signup(records, user_id, challenge.signup)
        if matching is None:
            raise VerificationError(self.prompt_for(records, user_id, None))
        if challenge.state == 'verified':
            return
        if challenge.state != 'active' or time() >= challenge.expires:
            if challenge.state == 'active':
                self.sheets.write(self.challenge_change(row, replace(challenge, state='expired', digest='')))
            raise VerificationError(NEW_CODE_PROMPT)

        digest = self.sign('code', challenge.request_id, code)
        if not hmac.compare_digest(challenge.digest, digest):
            remaining = challenge.attempts - 1
            if remaining <= 0:
                expired = replace(challenge, attempts=0, state='expired', digest='')
                self.sheets.write(self.challenge_change(row, expired))
                raise VerificationError(f'Попытки закончились. {NEW_CODE_PROMPT}')
            self.sheets.write(self.challenge_change(row, replace(challenge, attempts=remaining)))
            raise VerificationError(
                f'Неверный код. Осталось попыток: {remaining}.\n'
                f'{CODE_PROMPT} Если ошиблись в адресе, пришлите новый email.'
            )

        verified = replace(challenge, state='verified', digest='')
        try:
            self.sheets.write(
                self.sheets.row_change(self.sheets.tab, ['verified'], row=matching[0], column=5),
                self.challenge_change(row, verified),
            )
        except SheetsError as error:
            # A lost response can hide a successful batch update.
            try:
                updated_records, updated_history = self.read()
            except SheetsError:
                raise error from None
            updated = self.find_signup(updated_records, user_id, challenge.signup)
            if not updated or updated[1][5] != 'verified' or not any(item == verified for _, item in updated_history):
                raise
