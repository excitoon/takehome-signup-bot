# Telegram signup bot

The bot checks the email format, sends a six-digit code through Resend, and confirms the address when the user
returns that code in the same private Telegram chat. It uses `asyncio`, aiogram long polling, and the Google Sheets API.

## Run

1. Enable the Google Sheets API and give the bot's Google identity **Editor** permission on the dashboard workbook.
   Set `GOOGLE_SHEETS_SERVICE_ACCOUNT` to use keyless impersonation. The local Application Default Credentials need
   Cloud Platform scope and permission to impersonate that service account. Without impersonation, use ADC with
   Sheets scope, or point `GOOGLE_APPLICATION_CREDENTIALS` at a credential file stored outside this project.
2. Copy `.env.example` to an owner-only `.env` beside `bot.py`, or set the corresponding environment variables. The
   spreadsheet ID is the part of its link between `/d/` and `/edit`. Set `RESEND_FROM_EMAIL` to a verified sender.
   Generate a separate random `VERIFICATION_SECRET` with `python3 -c 'import secrets; print(secrets.token_hex(32))'`.
3. Run from this directory with Python 3.13 or 3.14.

   ```sh
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   .venv/bin/python bot.py
   ```

4. Send `/start`, then an address whose inbox you can access. Signup rows begin at row 3, below the headers in row 2.
   Send the code to change the same row's `Status` to `verified`. Set `GOOGLE_SHEETS_TAB` to the signup tab's title.

`Задача 2` stores the submission time in UTC, Telegram ID, username, display name, email and status.
Workbook readers can see those values. The hidden `_signup_verification` tab stores expiry, attempt counters and keyed
hashes. The code itself stays in the email and Telegram conversation. Keep `VERIFICATION_SECRET` stable across
restarts and run one polling process for the token and workbook.

On `/start` the bot greets users without a saved address, prompts users with a pending signup, and acknowledges
verified users. Each verification operation reads its signup and challenge state from Sheets, including after a restart.
The bot asks for an email first, then for the code. After a wrong code, it offers to accept a corrected address.

The bot handles up to eight Telegram updates concurrently. Messages in a chat run in order, and Sheets transactions
run one at a time. Sending a code or replying in Telegram leaves the Sheets connection available to other chats.

A code is valid for 10 minutes and up to five incorrect attempts. A new request replaces the chat's previous code.
Send a corrected address before confirming to replace the pending email in the same row. After confirming an
address, send another email to create a separate signup.
If the Sheets response is lost during confirmation, the bot checks whether the update landed. A completed signup
lives in a single row for its Telegram ID and normalized address.

## Local checks

```sh
.venv/bin/python -m unittest -v
```

Tests exercise Telegram dispatch, Sheets requests and an email sender double without making external requests.

## Linux service

The systemd unit in `deploy/iloyou-signup-bot.service` runs the application from `/opt/iloyou-signup-bot` with an
app-local Python environment. The unit loads `bot.env` and `sheets.json` from `/etc/iloyou-signup-bot` as systemd
credentials. This keeps the bot token, Resend key and Google service account key outside the source tree.
Use `systemctl status iloyou-signup-bot` and `journalctl -u iloyou-signup-bot` to check polling and errors.

## Original task description

[Original take-home brief](https://docs.google.com/document/d/16hpFsfGvCshvciyXi9YDTtH08Ld8LyjvkUxwPNRaM44/mobilebasic)

### Задача №2

1. Создай чат бот в телеграмме. Назови его `@iloyou###` (вместо `###` - любое
   число/буквы)
2. Сделать так, чтобы когда я в этот чатбот отправлю любой имейл -
   то этот имейл появился бы в том же файле, в
   котором сделано задание номер 1, но на новом листе “Задача 2”. То
   есть таблица сработала бы как "база
   данных".

#### Итог:

1. Все итоги представить в Google Таблице.
2. Раздать доступ для всех и вставить ссылку на Google Sheet и на чат-бот
   (если сделали его) в анкету с
   вопросами - <https://forms.yandex.ru/cloud/6b227b78aeb3521c78550982>
3. Дедлайн: 48 часов с момента отправки этого сообщения.
