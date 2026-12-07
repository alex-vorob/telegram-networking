"""Google Sheets projection of meetings, addressed by immutable sheet and meeting IDs."""

import hashlib
import json
import secrets
from urllib.parse import quote


TITLE = "Контакты"
LEGACY_TITLE = "Знакомства"
FILTER_TITLE = "По мероприятиям"
HEADERS = ["ID встречи", "Дата мероприятия", "Мероприятие", "Имя в Telegram",
           "@username", "Ссылка на профиль", "Ответ собеседника", "Компания",
           "Роль", "О чём поговорили", "Следующий шаг"]
MANUAL_START = HEADERS.index("Компания")
ROW_KEY = "telegram-networking.meeting"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"


class SheetsError(RuntimeError):
    """A reportable service error. Messages contain no personal row or credential data."""


class RowConflict(SheetsError):
    """One meeting needs attention. Other meetings may still be exported."""


def _cell_value(cell):
    return next(iter(cell.values()), "")


def _update_cells(area, cells):
    return {"updateCells": {
        "range": area, "fields": "userEnteredValue",
        "rows": [{"values": [{"userEnteredValue": value} if value else {} for value in cells]}],
    }}


class Sheets:
    def __init__(self, credentials_path, spreadsheet_id, sheet_id=None, *, sheet_title=TITLE):
        self.credentials_path = credentials_path
        self.url = "https://sheets.googleapis.com/v4/spreadsheets/" + quote(spreadsheet_id, safe="")
        self.sheet_id = int(sheet_id) if sheet_id is not None else None
        self.sheet_title = sheet_title
        self.ready = False
        self.session = None
        self.row_count = 0
        self.anchors = {}

    def _session(self):
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import credentials, service_account

        with open(self.credentials_path, encoding="utf-8") as handle:
            info = json.load(handle)
        if info.get("type") == "service_account":
            creds = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
        elif info.get("type") == "authorized_user":
            creds = credentials.Credentials.from_authorized_user_info(info)
        else:
            raise SheetsError("Неподдерживаемый тип учётных данных Google")
        return AuthorizedSession(creds)

    def _request(self, method, suffix="", **kwargs):
        from google.auth.exceptions import GoogleAuthError
        from requests.exceptions import RequestException

        try:
            if self.session is None:
                self.session = self._session()
            reply = self.session.request(method, self.url + suffix, timeout=25, **kwargs)
        except (GoogleAuthError, RequestException, OSError, ValueError) as exc:
            raise SheetsError("Google Sheets: " + type(exc).__name__) from None
        if not reply.ok:
            raise SheetsError(f"Google Sheets: HTTP {reply.status_code}")
        try:
            return reply.json()
        except ValueError:
            raise SheetsError("Нечитаемый ответ Google Sheets") from None

    def _area(self, row=None, start=0, end=None):
        area = {"sheetId": self.sheet_id, "startColumnIndex": start,
                "endColumnIndex": len(HEADERS) if end is None else end}
        if row is not None:
            area.update(startRowIndex=row - 1, endRowIndex=row)
        return area

    def _batch(self, requests):
        if requests:
            self._request("POST", ":batchUpdate", json={"requests": requests})

    def _read(self, header_only=False):
        area = self._area(1 if header_only else None)
        fields = ("sheets(properties(sheetId,gridProperties(rowCount)),"
                  "data(startRow,rowData(values(userEnteredValue)),columnMetadata(hiddenByUser),"
                  "rowMetadata(developerMetadata(metadataKey,metadataValue,metadataId))))")
        result = self._request("POST", ":getByDataFilter", params={"fields": fields}, json={
            "dataFilters": [{"gridRange": area}], "includeGridData": True,
        })
        sheets = result.get("sheets", [])
        if len(sheets) != 1 or sheets[0]["properties"]["sheetId"] != self.sheet_id:
            raise SheetsError("Не найдена закреплённая вкладка знакомств")
        self.row_count = sheets[0]["properties"]["gridProperties"]["rowCount"]
        data = (sheets[0].get("data") or [{}])[0]
        self.anchors = {}
        for row, props in enumerate(data.get("rowMetadata", []), data.get("startRow", 0) + 1):
            for tag in props.get("developerMetadata", []):
                if tag.get("metadataKey") == ROW_KEY:
                    self.anchors.setdefault(tag["metadataValue"], []).append((row, tag["metadataId"]))
        rows = {}
        for number, item in enumerate(data.get("rowData", []), data.get("startRow", 0) + 1):
            cells = [cell.get("userEnteredValue", {}) for cell in item.get("values", [])]
            cells = [{} if cell == {"stringValue": ""} else cell for cell in cells]
            if any(cells):
                rows[number] = (cells + [{}] * len(HEADERS))[:len(HEADERS)]
        if rows.get(1) != [{"stringValue": title} for title in HEADERS]:
            raise SheetsError("Заголовки целевой вкладки отличаются от схемы знакомств")
        hidden = (data.get("columnMetadata") or [{}])[0].get("hiddenByUser", False)
        return rows, hidden

    def _filter(self):
        return {"title": FILTER_TITLE, "range": self._area()}

    def _hide_id(self):
        return {"updateDimensionProperties": {
            "range": {"sheetId": self.sheet_id, "dimension": "COLUMNS", "startIndex": 0, "endIndex": 1},
            "properties": {"hiddenByUser": True}, "fields": "hiddenByUser",
        }}

    def setup(self):
        """Provision once; a known numeric ID always takes precedence over the title."""
        self.ready = False
        fields = "sheets(properties(sheetId,title,gridProperties),filterViews(filterViewId,title,range))"
        booksheets = self._request("GET", params={"fields": fields}).get("sheets", [])
        if self.sheet_id is not None:
            tab = next((s for s in booksheets if s["properties"]["sheetId"] == self.sheet_id), None)
            if tab is None:
                raise SheetsError("Закреплённая вкладка отсутствует")
        else:
            by_title = {s["properties"]["title"]: s for s in booksheets}
            tab = by_title.get(self.sheet_title)
            if tab is None and self.sheet_title == TITLE:
                tab = by_title.get(LEGACY_TITLE)
        if tab is None:
            used = {s["properties"]["sheetId"] for s in booksheets}
            new_id = secrets.randbelow(2**31 - 1) + 1
            while new_id in used:
                new_id = secrets.randbelow(2**31 - 1) + 1
            self.sheet_id = new_id
            try:
                self._batch([
                    {"addSheet": {"properties": {"sheetId": new_id, "title": self.sheet_title,
                                                 "gridProperties": {"frozenRowCount": 1}}}},
                    _update_cells(self._area(1), [{"stringValue": v} for v in HEADERS]),
                    self._hide_id(), {"addFilterView": {"filter": self._filter()}},
                ])
            except SheetsError:
                # An ambiguous create is rediscovered by title and exact schema on retry.
                self.sheet_id = None
                raise
        else:
            props = tab["properties"]
            self.sheet_id = props["sheetId"]
            _, hidden = self._read(header_only=True)
            changes = []
            if props["gridProperties"].get("frozenRowCount", 0) < 1:
                changes.append({"updateSheetProperties": {
                    "properties": {"sheetId": self.sheet_id, "gridProperties": {"frozenRowCount": 1}},
                    "fields": "gridProperties.frozenRowCount",
                }})
            if not hidden:
                changes.append(self._hide_id())
            view = next((v for v in tab.get("filterViews", []) if v.get("title") == FILTER_TITLE), None)
            if view is None:
                changes.append({"addFilterView": {"filter": self._filter()}})
            else:
                area = view.get("range", {})
                if (area.get("sheetId") != self.sheet_id or area.get("startRowIndex", 0) != 0
                    or area.get("startColumnIndex", 0) != 0 or "endRowIndex" in area
                    or area.get("endColumnIndex") != len(HEADERS)):
                    changes.append({"updateFilterView": {
                        "filter": {"filterViewId": view["filterViewId"], "range": self._area()},
                        "fields": "range",
                    }})
            self._batch(changes)
        self.ready = True
        return self.sheet_id

    @staticmethod
    def _find(rows, key):
        matches = [number for number, cells in rows.items()
                   if number > 1 and cells[0] == {"stringValue": key}]
        if len(matches) > 1:
            raise RowConflict("В листе несколько строк с одним ID встречи")
        return matches[0] if matches else None

    def _dimension(self, row):
        return {"sheetId": self.sheet_id, "dimension": "ROWS", "startIndex": row - 1, "endIndex": row}

    def _new_anchor(self, key, row, metadata_id=None):
        metadata = {"metadataKey": ROW_KEY, "metadataValue": key, "visibility": "DOCUMENT",
                    "location": {"dimensionRange": self._dimension(row)}}
        if metadata_id is not None:
            metadata["metadataId"] = metadata_id
        return {"createDeveloperMetadata": {"developerMetadata": metadata}}

    @staticmethod
    def _drop_anchor(metadata_id):
        return {"deleteDeveloperMetadata": {
            "dataFilter": {"developerMetadataLookup": {"metadataId": metadata_id}}}}

    def _bound_rows(self, rows, keys):
        # Attaching to a legacy row uses its number once, without writing any cell.
        # Verify the tag and the ID in A together before allowing a filtered write.
        changes = []
        for key in keys:
            row = self._find(rows, key)
            if row is None:
                raise RowConflict("Ожидается строка встречи для выгрузки")
            anchors = self.anchors.get(key, [])
            if len(anchors) == 1 and anchors[0][0] == row:
                continue
            changes.extend(self._drop_anchor(tag) for _, tag in anchors)
            changes.append(self._new_anchor(key, row))
        if not changes:
            return rows
        self._batch(changes)
        rows, _ = self._read()
        for key in keys:
            row = self._find(rows, key)
            anchors = self.anchors.get(key, [])
            if len(anchors) != 1 or anchors[0][0] != row:
                raise RowConflict("Строка встречи переместилась при привязке, требуется повтор")
        return rows

    def _write_by_id(self, key, cells, input_option="RAW"):
        lookup = {"metadataId": self.anchors[key][0][1], "metadataKey": ROW_KEY, "metadataValue": key}
        data = [{"dataFilter": {"developerMetadataLookup": lookup},
                 "majorDimension": "ROWS", "values": [cells]}]
        result = self._request("POST", "/values:batchUpdateByDataFilter",
                               json={"valueInputOption": input_option, "data": data})
        if result.get("totalUpdatedRows") != 1:
            raise RowConflict("Google не подтвердил запись в строки встреч")

    def _insert(self, key, row, values):
        # A deterministic metadata ID makes the entire insert idempotent even if the
        # first timed-out HTTP request reaches Google after the retry has started.
        seed = f"{self.sheet_id}:{key}".encode()
        candidate = int.from_bytes(hashlib.sha256(seed).digest()[:4], "big") % (2**31 - 1) + 1
        while True:
            matches = self._request("POST", "/developerMetadata:search", json={
                "dataFilters": [{"developerMetadataLookup": {"metadataId": candidate}}]
            }).get("matchedDeveloperMetadata", [])
            if not matches:
                break
            tag = matches[0]["developerMetadata"]
            if (tag.get("metadataKey") == ROW_KEY and tag.get("metadataValue") == key and
                    tag.get("location", {}).get("dimensionRange", {}).get("sheetId") == self.sheet_id):
                raise RowConflict("Встреча уже привязана к строке, требуется проверка ID")
            candidate = candidate % (2**31 - 1) + 1
        requests = []
        if row > self.row_count:
            requests.append({"appendDimension": {"sheetId": self.sheet_id, "dimension": "ROWS",
                                                 "length": row - self.row_count}})
        # All three requests commit together. Even if the chosen slot became
        # occupied after the read, the inserted row is ours and shifts it intact.
        requests.extend([{"insertDimension": {"range": self._dimension(row)}},
                         self._new_anchor(key, row, candidate),
                         _update_cells(self._area(row, end=MANUAL_START), values)])
        self._batch(requests)

    def _upsert(self, store, job, rows, found):
        row = found if found is not None else job["sheet_row"]
        if not isinstance(row, int) or row < 2:
            raise RowConflict("Недопустимый номер строки встречи")
        if found is None and (job["synced"] or (row in rows and not rows[row][0])):
            raise RowConflict("В листе отсутствует ID ранее записанной встречи")
        meeting = store.meeting(job["id"])
        if not meeting:
            raise RowConflict("Встреча недоступна для выгрузки")
        handle = (meeting["username"] or "").lstrip("@")
        values = [meeting["id"], meeting["date"], meeting["event_name"], meeting["name"] or "",
                  "@" + handle if handle else "", "https://t.me/" + handle if handle else "",
                  meeting["answer"] or ""]
        if any(len(str(value)) > 50000 for value in values):
            raise RowConflict("Текст встречи превышает размер ячейки Google Sheets")
        typed_values = [{"stringValue": value} for value in values]
        if found is None:
            if self.anchors.get(job["id"]):
                raise RowConflict("У привязанной строки встречи отсутствует ID")
            self._insert(job["id"], row, typed_values)
        else:
            rows = self._bound_rows(rows, [job["id"]])
            row = self.anchors[job["id"]][0][0]
            existing = rows[row][:MANUAL_START]
            if any((old or {"stringValue": ""}) != new for old, new in zip(existing, typed_values)):
                self._write_by_id(job["id"], [None, *values[1:]])
        return row

    def _remove(self, job, rows, found):
        if found is None:
            previous = rows.get(job["sheet_row"])
            if previous and not previous[0]:
                raise RowConflict("В прежней строке остались данные без ID")
            anchors = self.anchors.get(job["id"], [])
            if any(row in rows for row, _ in anchors):
                raise RowConflict("В привязанной строке остались данные с изменённым ID")
            self._batch([self._drop_anchor(tag) for _, tag in anchors])
            return job["sheet_row"]
        key = job["id"]
        keys = [key, job["target_id"]] if job["op"] == "merge" else [key]
        rows = self._bound_rows(rows, keys)
        found = self.anchors[key][0][0]
        if job["op"] == "merge":
            target_key = job["target_id"]
            target = self.anchors[target_key][0][0]
            if found == target:
                raise RowConflict("Ожидается отдельная целевая строка для объединения")
            moved = [None] * len(HEADERS)
            expected = list(rows[target][MANUAL_START:])
            for column in range(MANUAL_START, len(HEADERS)):
                source_cell, target_cell = rows[found][column], rows[target][column]
                if not source_cell or source_cell == target_cell:
                    continue
                value = source_cell
                if target_cell:
                    if "stringValue" not in target_cell or "stringValue" not in source_cell:
                        raise RowConflict("Для объединения формул или чисел требуется разбор владельцем")
                    source_text, target_text = source_cell["stringValue"], target_cell["stringValue"]
                    # A previous copy may already have succeeded before a timeout.
                    if f"\n{source_text}\n" in f"\n{target_text}\n":
                        continue
                    combined = target_text + "\n" + source_text
                    if len(combined) > 50000:
                        raise RowConflict("Объединённая заметка превышает размер ячейки Google Sheets")
                    value = {"stringValue": combined}
                # USER_ENTERED preserves formulas and typed numbers. A leading
                # apostrophe explicitly marks every user-supplied string as literal.
                moved[column] = "'" + value["stringValue"] if "stringValue" in value else _cell_value(value)
                expected[column - MANUAL_START] = value
            if any(cell is not None for cell in moved):
                # Sheets can apply only the matching filters in a multi-row request.
                # Copy first so a disappearing destination cannot erase the only note.
                self._write_by_id(target_key, moved, "USER_ENTERED")
                current, _ = self._read()
                source_now, target_now = self._find(current, key), self._find(current, target_key)
                if (source_now is None or target_now is None
                        or current[source_now][MANUAL_START:] != rows[found][MANUAL_START:]
                        or current[target_now][MANUAL_START:] != expected):
                    raise RowConflict("Ручные поля изменились при переносе. Исходная строка сохранена")
                self._bound_rows(current, keys)
        self._write_by_id(key, [""] * len(HEADERS))
        self._batch([self._drop_anchor(self.anchors[key][0][1])])
        return found

    def sync(self, store):
        """Return the number acknowledged. Network errors leave remaining work queued."""
        jobs = store.pending()
        if not jobs:
            return 0
        if not self.ready:
            self.setup()
        conflicts = 0
        completed = 0
        for job in jobs:
            key = job["id"]
            try:
                rows, _ = self._read()
                found = self._find(rows, key)
                if job["op"] == "upsert":
                    row = self._upsert(store, job, rows, found)
                elif job["op"] in ("delete", "merge"):
                    row = self._remove(job, rows, found)
                else:
                    raise RowConflict("Неизвестная операция выгрузки")
            except RowConflict as exc:
                store.sheet_error(key, str(exc))
                conflicts += 1
                continue
            except SheetsError as exc:
                store.sheet_error(key, str(exc))
                raise
            store.ack(key, job["revision"], row)
            completed += 1
        if conflicts:
            raise SheetsError(f"Требуют разбора строки: {conflicts}")
        return completed

    def manual_snapshot(self):
        if not self.ready:
            self.setup()
        rows, _ = self._read()
        result = {}
        for number, cells in rows.items():
            if number == 1:
                continue
            key = cells[0].get("stringValue")
            if not key or key in result:
                raise SheetsError("В снимке есть строка без уникального ID")
            result[key] = {title: _cell_value(cell)
                           for title, cell in zip(HEADERS[MANUAL_START:], cells[MANUAL_START:])}
        return result
