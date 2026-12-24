import asyncio
import json
import unittest
from threading import Event
from unittest.mock import patch

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage
from aiogram.types import Update
from requests import Response, Timeout

from bot import build_dispatcher
from sheets import SIGNUP_HEADERS, TECHNICAL_TAB, SignupSheet
from verification import CODE_LIFETIME, MAX_ATTEMPTS, RESEND_DELAY, Verification

SIGNUP_TAB = 'Задача 2'
TEST_SECRET = b'local test only, never use as a real key'


class FakeSheetsHttp:
    def __init__(self) -> None:
        self.tabs = {'Задание №1': {'sheetId': 0, 'title': 'Задание №1'}}
        self.rows = {0: []}
        self.write_result = 'success'

    def request(self, method, url, *, timeout, params=None, json=None):
        if method == 'GET' and url.endswith('/demo'):
            return self.response({'sheets': [{'properties': tab} for tab in self.tabs.values()]})
        if method == 'GET' and url.endswith('/values:batchGet'):
            ranges = params['ranges']
            value_ranges = [{'values': self.values(item.split("'!")[0].removeprefix("'"))} for item in ranges]
            return self.response({'valueRanges': value_ranges})
        if method == 'POST' and url.endswith(':batchUpdate'):
            if self.write_result == 'rejected':
                return self.response({'error': 'write rejected'}, status=403)
            replies = [self.apply(change) for change in json['requests']]
            if self.write_result == 'lost_response':
                raise Timeout('test timeout')
            return self.response({'replies': replies})
        raise AssertionError(f'Unexpected Sheets request {method} {url}')

    def values(self, tab: str) -> list[list[str]]:
        return self.rows[self.tabs[tab]['sheetId']]

    def apply(self, change):
        if 'addSheet' in change:
            properties = dict(change['addSheet']['properties'], sheetId=len(self.tabs))
            self.tabs[properties['title']] = properties
            self.rows[properties['sheetId']] = []
            return {'addSheet': {'properties': properties}}
        assert len(change) == 1
        method, data = next(iter(change.items()))
        assert data['fields'] == 'userEnteredValue'
        values = [cell['userEnteredValue']['stringValue'] for cell in data['rows'][0]['values']]
        if method == 'appendCells':
            self.rows[data['sheetId']].append(values)
        else:
            assert method == 'updateCells'
            start = data['start']
            rows = self.rows[start['sheetId']]
            index = start['rowIndex']
            while len(rows) <= index:
                rows.append([])
            column = start['columnIndex']
            rows[index][column : column + len(values)] = values
        return {}

    @staticmethod
    def response(data, status=200) -> Response:
        response = Response()
        response.status_code = status
        response._content = json.dumps(data).encode('utf-8')
        return response


class CaptureTelegram(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.replies = []

    async def close(self) -> None:
        pass

    async def make_request(self, bot, method, timeout=None):
        assert isinstance(method, SendMessage)
        self.replies.append(method.text)

    async def stream_content(self, *args, **kwargs):
        raise AssertionError('The signup bot does not download files.')


class CaptureEmail:
    def __init__(self) -> None:
        self.deliveries = []

    async def send(self, recipient: str, code: str, request_id: str) -> None:
        self.deliveries.append((recipient, code))


class SignupTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.telegram = CaptureTelegram()
        self.bot = Bot('123456:local-test-token', session=self.telegram)
        self.http = FakeSheetsHttp()
        self.email = CaptureEmail()
        self.restart()
        self.addAsyncCleanup(self.bot.session.close)

    def restart(self) -> None:
        self.dispatcher = build_dispatcher()
        sheets = SignupSheet(self.http, 'demo', SIGNUP_TAB)
        sheets.prepare()
        self.verification = Verification(sheets, self.email, TEST_SECRET)

    async def dispatch(self, text: str, user_id: int = 42, chat_type: str = 'private') -> None:
        message = {
            'message_id': 1,
            'date': 0,
            'chat': {'id': user_id, 'type': chat_type},
            'from': {'id': user_id, 'is_bot': False, 'first_name': 'Test', 'last_name': 'Reviewer'},
            'text': text,
        }
        if text == '/start':
            message['entities'] = [{'offset': 0, 'length': 6, 'type': 'bot_command'}]
        update = Update.model_validate({'update_id': 1, 'message': message})
        await self.dispatcher.feed_update(self.bot, update, verification=self.verification)

    async def test_validation_confirmation_and_restart(self) -> None:
        await self.dispatch('/start')
        self.assertEqual(self.telegram.replies[-1], 'Здравствуйте, Test! Пришлите email.')
        await self.dispatch('invalid email')
        self.assertEqual(self.telegram.replies[-1], 'Пришлите email.')
        await self.dispatch('reviewer@')
        self.assertEqual(self.telegram.replies[-1], 'Неверный формат email.\nПришлите email.')
        self.assertEqual(self.email.deliveries, [])
        await self.dispatch('reviewer@example.com', chat_type='group')
        self.assertEqual(self.http.values(SIGNUP_TAB), [[], SIGNUP_HEADERS])
        self.http.values(SIGNUP_TAB)[0] = ['Signup test sheet']
        await self.dispatch('  reviewer@EXAMPLE.COM  ')
        code_prompt = 'Пришлите шестизначный код из письма.'
        self.assertEqual(self.telegram.replies[-1].splitlines()[0], code_prompt)
        recipient, code = self.email.deliveries[-1]
        self.assertEqual(recipient, 'reviewer@example.com')
        self.assertTrue(self.http.tabs[TECHNICAL_TAB]['hidden'])
        self.assertNotIn(code, self.http.values(TECHNICAL_TAB)[1])
        self.assertEqual(
            self.http.values(SIGNUP_TAB)[2][1:],
            [
                '42',
                '',
                'Test Reviewer',
                'reviewer@example.com',
                'not verified',
            ],
        )
        self.restart()
        await self.dispatch('/start')
        self.assertEqual(self.telegram.replies[-1], code_prompt)
        await self.dispatch('invalid email')
        self.assertEqual(self.telegram.replies[-1], code_prompt)
        await self.dispatch('reviewer.example.com')
        self.assertEqual(self.telegram.replies[-1], f'Неверный формат email.\n{code_prompt}')
        await self.dispatch('/start', user_id=43)
        self.assertEqual(self.telegram.replies[-1], 'Здравствуйте, Test! Пришлите email.')
        await self.dispatch(code, user_id=43)
        self.assertEqual(self.telegram.replies[-1], 'Пришлите email.')
        self.assertEqual(self.http.values(SIGNUP_TAB)[2][-1], 'not verified')
        await self.dispatch(code)
        self.assertEqual(self.telegram.replies[-1], 'Готово. Email подтверждён.')
        self.assertEqual(self.http.values(SIGNUP_TAB)[2][-1], 'verified')
        self.assertEqual(self.http.values(TECHNICAL_TAB)[1][6], '')
        self.restart()
        await self.dispatch('/start')
        self.assertEqual(self.telegram.replies[-1], 'Всё в порядке. Email уже сохранён.')
        await self.dispatch('invalid email')
        self.assertEqual(self.telegram.replies[-1], 'Email уже подтверждён.')
        await self.dispatch('reviewer@example.com')
        self.assertEqual(len(self.http.values(SIGNUP_TAB)), 3)
        self.assertEqual(len(self.email.deliveries), 1)
        await self.dispatch('another@example.com')
        self.assertEqual(self.http.values(SIGNUP_TAB)[:2], [['Signup test sheet'], SIGNUP_HEADERS])
        self.assertEqual(self.http.values(SIGNUP_TAB)[2][4:], ['reviewer@example.com', 'verified'])
        self.assertEqual(self.http.values(SIGNUP_TAB)[3][4:], ['another@example.com', 'not verified'])

    async def test_correction_replaces_pending_email_and_code(self) -> None:
        with patch('verification.time', return_value=1000), patch('secrets.randbelow', side_effect=[123456, 654321]):
            await self.dispatch('typo@example.com')
            await self.dispatch('correct@example.com')
            self.restart()
            await self.dispatch('123456')
            self.assertIn('Неверный код', self.telegram.replies[-1])
            self.assertIn(
                'Если ошиблись в адресе, пришлите новый email.',
                self.telegram.replies[-1],
            )
            self.assertEqual(self.http.values(SIGNUP_TAB)[2][4:], ['correct@example.com', 'not verified'])
            self.assertEqual(self.http.values(TECHNICAL_TAB)[1][-1], 'expired')
            await self.dispatch('654321')
        self.assertEqual(len(self.http.values(SIGNUP_TAB)), 3)
        self.assertEqual(self.http.values(SIGNUP_TAB)[2][4:], ['correct@example.com', 'verified'])
        self.assertEqual([to for to, _ in self.email.deliveries], ['typo@example.com', 'correct@example.com'])

    async def test_confirmation_with_numeric_telegram_id(self) -> None:
        await self.dispatch('reviewer@example.com')
        _, code = self.email.deliveries[-1]
        self.http.values(SIGNUP_TAB)[2][1] = 42
        self.restart()
        await self.dispatch(code)
        self.assertIn('Email подтверждён', self.telegram.replies[-1])
        self.assertEqual(self.http.values(SIGNUP_TAB)[2][-1], 'verified')

    async def test_confirmation_after_signup_row_removed(self) -> None:
        await self.dispatch('reviewer@example.com')
        _, code = self.email.deliveries[-1]
        self.http.values(SIGNUP_TAB).pop()
        self.restart()
        await self.dispatch(code)
        self.assertEqual(self.telegram.replies[-1], 'Пришлите email.')

    async def test_slow_email_keeps_one_chat_ordered_and_allows_another_chat(self) -> None:
        delivery_started = asyncio.Event()
        resume_delivery = asyncio.Event()
        send = self.email.send

        async def send_with_delay(recipient: str, code: str, request_id: str) -> None:
            await send(recipient, code, request_id)
            if recipient == 'slow@example.com':
                delivery_started.set()
                await resume_delivery.wait()

        with patch.object(self.email, 'send', side_effect=send_with_delay):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self.dispatch('slow@example.com'))
                await asyncio.wait_for(delivery_started.wait(), timeout=2)
                _, code = self.email.deliveries[-1]
                confirmation = tasks.create_task(self.dispatch(code))
                await asyncio.wait_for(self.dispatch('other@example.com', user_id=43), timeout=2)
                self.assertFalse(confirmation.done())
                self.assertEqual(self.http.values(SIGNUP_TAB)[2][4:], ['slow@example.com', 'not verified'])
                self.assertEqual(self.http.values(SIGNUP_TAB)[3][4:], ['other@example.com', 'not verified'])
                resume_delivery.set()
        self.assertEqual(self.http.values(SIGNUP_TAB)[2][4:], ['slow@example.com', 'verified'])

    async def test_cancelled_handler_keeps_sheet_lock_until_worker_finishes(self) -> None:
        loop = asyncio.get_running_loop()
        write_started = asyncio.Event()
        resume_write = Event()
        request = self.http.request
        blocked = False

        def wait_on_first_write(method, url, **kwargs):
            nonlocal blocked
            if method == 'POST' and url.endswith(':batchUpdate') and not blocked:
                blocked = True
                loop.call_soon_threadsafe(write_started.set)
                if not resume_write.wait(timeout=2):
                    raise Timeout('test write timeout')
            return request(method, url, **kwargs)

        with patch.object(self.http, 'request', side_effect=wait_on_first_write):
            async with asyncio.TaskGroup() as tasks:
                pending = tasks.create_task(self.dispatch('first@example.com'))
                try:
                    await asyncio.wait_for(write_started.wait(), timeout=2)
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await pending
                    self.assertTrue(self.verification._sheet_lock.locked())
                    other = tasks.create_task(self.dispatch('other@example.com', user_id=43))
                    await asyncio.sleep(0)
                    self.assertFalse(other.done())
                finally:
                    resume_write.set()
        emails = [row[4] for row in self.http.values(SIGNUP_TAB)[2:]]
        self.assertEqual(emails, ['first@example.com', 'other@example.com'])

    async def test_rate_limit_and_expired_code(self) -> None:
        self.http.values(SIGNUP_TAB)[:] = [SIGNUP_HEADERS]
        self.restart()
        with patch('verification.time', return_value=1000) as clock:
            await self.dispatch('reviewer@example.com')
            self.assertEqual(self.http.values(SIGNUP_TAB)[1], [])
            _, code = self.email.deliveries[-1]
            await self.dispatch('reviewer@example.com', user_id=43)
            await self.dispatch('reviewer@example.com')
            self.assertEqual(len(self.email.deliveries), 1)
            clock.return_value += CODE_LIFETIME
            await self.dispatch('/start')
            self.assertEqual(
                self.telegram.replies[-1],
                'Запросите новый код. Пришлите тот же или новый email.',
            )
            await self.dispatch(code)
            self.assertIn('Запросите новый код', self.telegram.replies[-1])
            self.assertEqual(self.http.values(TECHNICAL_TAB)[1][-1], 'expired')
            await self.dispatch('reviewer@example.com')
            self.assertEqual(len(self.http.values(SIGNUP_TAB)), 3)
        self.assertEqual(len(self.email.deliveries), 2)

    async def test_wrong_code_lockout(self) -> None:
        with patch('verification.time', return_value=1000) as clock:
            await self.dispatch('reviewer@example.com')
            _, code = self.email.deliveries[-1]
            wrong = f'{(int(code) + 1) % 1_000_000:06d}'
            await self.dispatch(wrong)
            self.restart()
            self.assertEqual(self.http.values(TECHNICAL_TAB)[1][-2], str(MAX_ATTEMPTS - 1))
            for _ in range(MAX_ATTEMPTS - 1):
                await self.dispatch(wrong)
            self.assertIn('Попытки закончились', self.telegram.replies[-1])
            await self.dispatch(code)
            self.assertEqual(self.http.values(SIGNUP_TAB)[2][-1], 'not verified')
            clock.return_value += RESEND_DELAY
            await self.dispatch('reviewer@example.com')
        self.assertEqual(len(self.http.values(SIGNUP_TAB)), 3)
        self.assertEqual(len(self.email.deliveries), 2)

    async def test_confirmation_write_rejection_and_lost_response(self) -> None:
        await self.dispatch('reviewer@example.com')
        _, code = self.email.deliveries[-1]
        self.http.write_result = 'rejected'
        with self.assertLogs('bot', level='WARNING') as logs:
            await self.dispatch(code)
        self.assertNotIn(code, logs.output[0])
        self.assertNotIn('reviewer@example.com', logs.output[0])
        self.assertEqual(
            self.telegram.replies[-1], 'Ошибка подтверждения email. Попробуйте позже.'
        )
        self.assertEqual(self.http.values(SIGNUP_TAB)[2][-1], 'not verified')

        self.http.write_result = 'lost_response'
        await self.dispatch(code)
        self.assertIn('Готово', self.telegram.replies[-1])
        self.assertEqual(self.http.values(SIGNUP_TAB)[2][-1], 'verified')

        self.restart()
        self.http.write_result = 'success'
        await self.dispatch(code)
        self.assertIn('Готово', self.telegram.replies[-1])
        self.assertEqual(self.http.values(SIGNUP_TAB)[2][-1], 'verified')
