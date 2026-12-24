import google.auth
from google.auth import impersonated_credentials
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from requests import RequestException

SHEETS_SCOPE = 'https://www.googleapis.com/auth/spreadsheets'
CLOUD_SCOPE = 'https://www.googleapis.com/auth/cloud-platform'
SIGNUP_HEADERS = ['Date/time', 'Telegram id', 'Telegram username', 'Name', 'E-mail', 'Status']
SIGNUP_HEADER_ROW = 2
SIGNUP_FIRST_ROW = SIGNUP_HEADER_ROW + 1
TECHNICAL_TAB = '_signup_verification'
TECHNICAL_HEADERS = [
    'Request ID',
    'Telegram key',
    'Address key',
    'Signup key',
    'Requested at',
    'Expires at',
    'Code digest',
    'Attempts left',
    'State',
]


class SheetsError(RuntimeError):
    pass


def matches_signup_header(cells: list[str]) -> bool:
    aliases = {'tg id': 'telegram id', 'tg username': 'telegram username', 'email': 'e-mail', 'state': 'status'}
    normalized = [str(cell).strip().lower() for cell in cells]
    return [aliases.get(label, label) for label in normalized] == [label.lower() for label in SIGNUP_HEADERS]


def has_signup_header(rows: list[list[str]]) -> bool:
    return any(matches_signup_header(row) for row in rows[:SIGNUP_HEADER_ROW])


class SignupSheet:
    def __init__(self, http: AuthorizedSession, spreadsheet_id: str, tab: str) -> None:
        self.http = http
        self.url = f'https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}'
        self.tab = tab
        self.sheet_ids: dict[str, int] = {}

    @classmethod
    def connect(cls, spreadsheet_id: str, tab: str, service_account: str) -> 'SignupSheet':
        if service_account:
            source, _ = google.auth.default(scopes=[CLOUD_SCOPE])
            credentials = impersonated_credentials.Credentials(
                source_credentials=source,
                target_principal=service_account,
                target_scopes=[SHEETS_SCOPE],
            )
        else:
            credentials, _ = google.auth.default(scopes=[SHEETS_SCOPE])
        return cls(AuthorizedSession(credentials, refresh_timeout=10), spreadsheet_id, tab)

    def close(self) -> None:
        self.http.close()

    def request(self, method: str, path: str = '', **kwargs) -> dict:
        try:
            response = self.http.request(method, self.url + path, timeout=10, **kwargs)
            response.raise_for_status()
            return response.json()
        except RequestException as error:
            if error.response is not None:
                raise SheetsError(f'Sheets API returned HTTP {error.response.status_code}') from None
            raise SheetsError(f'Sheets request failed ({type(error).__name__})') from None
        except GoogleAuthError as error:
            raise SheetsError(f'Sheets authentication failed ({type(error).__name__})') from None

    def prepare(self) -> None:
        response = self.request('GET', params={'fields': 'sheets(properties(sheetId,title,hidden))'})
        tabs = {sheet['properties']['title']: sheet['properties'] for sheet in response['sheets']}
        requests = []
        for title, hidden in ((self.tab, False), (TECHNICAL_TAB, True)):
            if title not in tabs:
                requests.append({'addSheet': {'properties': {'title': title, 'hidden': hidden}}})
            elif hidden and not tabs[title].get('hidden'):
                requests.append(
                    {
                        'updateSheetProperties': {
                            'properties': {'sheetId': tabs[title]['sheetId'], 'hidden': True},
                            'fields': 'hidden',
                        }
                    }
                )
        for reply in self.write(*requests).get('replies', []):
            if 'addSheet' in reply:
                properties = reply['addSheet']['properties']
                tabs[properties['title']] = properties
        self.sheet_ids = {title: tabs[title]['sheetId'] for title in (self.tab, TECHNICAL_TAB)}

        signups, challenges = self.read_ranges()
        headers = []
        for title, rows, expected in (
            (self.tab, signups, SIGNUP_HEADERS),
            (TECHNICAL_TAB, challenges, TECHNICAL_HEADERS),
        ):
            if not rows:
                header_row = SIGNUP_HEADER_ROW if title == self.tab else 1
                headers.append(self.row_change(title, expected, row=header_row))
            elif title == self.tab and not has_signup_header(rows):
                raise SheetsError(f'Unexpected header in {title}')
            elif title == TECHNICAL_TAB and rows[0] != expected:
                raise SheetsError(f'Unexpected header in {title}')
        self.write(*headers)

    def read_ranges(self) -> tuple[list[list[str]], list[list[str]]]:
        tab = self.tab.replace("'", "''")
        ranges = [f"'{tab}'!A:F", f"'{TECHNICAL_TAB}'!A:I"]
        response = self.request(
            'GET',
            '/values:batchGet',
            params={
                'ranges': ranges,
                'valueRenderOption': 'UNFORMATTED_VALUE',
            },
        )
        signups, challenges = [value.get('values', []) for value in response['valueRanges']]
        return signups, challenges

    def read(self) -> tuple[list[list[str]], list[list[str]]]:
        signups, challenges = self.read_ranges()
        if not has_signup_header(signups) or challenges[:1] != [TECHNICAL_HEADERS]:
            raise SheetsError('Signup or verification tab header is missing or changed')
        return signups[SIGNUP_FIRST_ROW - 1 :], challenges[1:]

    def write(self, *changes: dict) -> dict:
        if not changes:
            return {}
        return self.request('POST', ':batchUpdate', json={'requests': list(changes)})

    def row_change(self, tab: str, values: list[str], row: int | None = None, column: int = 0) -> dict:
        sheet_id = self.sheet_ids[tab]
        data = {
            'rows': [{'values': [{'userEnteredValue': {'stringValue': value}} for value in values]}],
            'fields': 'userEnteredValue',
        }
        if row is None:
            return {'appendCells': {'sheetId': sheet_id, **data}}
        return {
            'updateCells': {
                'start': {'sheetId': sheet_id, 'rowIndex': row - 1, 'columnIndex': column},
                **data,
            }
        }
