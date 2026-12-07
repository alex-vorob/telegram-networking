import copy
import unittest
from unittest.mock import Mock

from networking.sheets import FILTER_TITLE, HEADERS, Sheets, SheetsError


class MemoryStore:
    def __init__(self):
        self.tasks = []
        self.meetings = {}
        self.errors = {}

    def add(self, key, row, op="upsert", synced=False, **kwargs):
        self.tasks.append(dict(id=key, revision=1, sheet_row=row, synced=synced, op=op, **kwargs))
        self.meetings[key] = dict(id=key, date="2026-12-07", event_name="Example Summit",
                                  name="Участник", username=None, answer="=1+1")

    def pending(self):
        return self.tasks[:]

    def meeting(self, key):
        return self.meetings[key]

    def sheet_error(self, key, reason):
        self.errors[key] = reason

    def ack(self, key, revision, row):
        self.tasks = [task for task in self.tasks if (task["id"], task["revision"]) != (key, revision)]
        self.errors.pop(key, None)


class MemorySheets(Sheets):
    def __init__(self):
        super().__init__("unused", "test", 48)
        self.rows = {1: HEADERS.copy()}
        self.tags = {}
        self.ready = True
        self.writes = []
        self.fault = None
        self.title = "Переименованный лист"

    def _request(self, method, suffix="", **kwargs):
        body = kwargs.get("json", {})
        if method == "GET":
            return {"sheets": [{"properties": {"sheetId": 48, "title": self.title,
                    "gridProperties": {"rowCount": 1000, "columnCount": 26, "frozenRowCount": 1}},
                    "filterViews": [{"title": FILTER_TITLE, "filterViewId": 19,
                        "range": {"sheetId": 48, "endColumnIndex": 11}}]}]}
        if suffix == ":getByDataFilter":
            self.assert_sheet(body["dataFilters"][0]["gridRange"])
            data = [{"values": [{"userEnteredValue": {"stringValue": val}} if val != "" else {}
                                for val in self.rows.get(i, [])]} for i in range(1, max(self.rows) + 1)]
            metadata = [{"developerMetadata": [t for t in self.tags.values() if t["row"] == i]}
                        for i in range(1, max(self.rows) + 1)]
            return {"sheets": [{"properties": {"sheetId": 48, "gridProperties": {"rowCount": 1000}},
                    "data": [{"rowData": data, "rowMetadata": metadata,
                              "columnMetadata": [{"hiddenByUser": True}]}]}]}
        if suffix == "/developerMetadata:search":
            tag = self.tags.get(body["dataFilters"][0]["developerMetadataLookup"]["metadataId"])
            return {"matchedDeveloperMetadata": [{"developerMetadata": tag}] if tag else []}
        self.writes.append((suffix, copy.deepcopy(body)))
        writing_cells = suffix == "/values:batchUpdateByDataFilter" or any(
            "updateCells" in item for item in body.get("requests", []))
        if writing_cells and self.fault == "before":
            self.fault = None
            raise SheetsError("test timeout")
        result = {}
        if suffix == ":batchUpdate":
            for item in body["requests"]:
                if "createDeveloperMetadata" in item:
                    tag = item["createDeveloperMetadata"]["developerMetadata"].copy()
                    tag.setdefault("metadataId", max(self.tags, default=0) + 1)
                    assert tag["metadataId"] not in self.tags
                    tag["row"] = tag["location"]["dimensionRange"]["startIndex"] + 1
                    self.tags[tag["metadataId"]] = tag
                    continue
                if "deleteDeveloperMetadata" in item:
                    lookup = item["deleteDeveloperMetadata"]["dataFilter"]["developerMetadataLookup"]
                    self.tags.pop(lookup["metadataId"], None)
                    continue
                if "insertDimension" in item:
                    pos = item["insertDimension"]["range"]["startIndex"] + 1
                    self.rows = {i if i < pos else i + 1: cells for i, cells in self.rows.items()}
                    for tag in self.tags.values():
                        if tag["row"] >= pos:
                            tag["row"] += 1
                    continue
                update = item["updateCells"]
                area = update["range"]
                self.assert_sheet(area)
                row = self.rows.setdefault(area["startRowIndex"] + 1, [""] * len(HEADERS))
                start = area.get("startColumnIndex", 0)
                end = area["endColumnIndex"]
                cells = update.get("rows", [{}])[0].get("values", [])
                values = [c.get("userEnteredValue", {}).get("stringValue", "") for c in cells]
                row[start:end] = values + [""] * (end - start - len(values))
        elif suffix == "/values:batchUpdateByDataFilter":
            affected = set()
            for item in body["data"]:
                assert item["majorDimension"] == "ROWS"
                lookup = item["dataFilter"]["developerMetadataLookup"]
                tag = self.tags.get(lookup["metadataId"])
                if not tag or any(tag[k] != v for k, v in lookup.items()):
                    continue
                row = tag["row"]
                affected.add(row)
                for i, val in enumerate(item["values"][0]):
                    if val is not None:
                        if body["valueInputOption"] == "USER_ENTERED" and isinstance(val, str):
                            val = val.removeprefix("'")
                        self.rows[row][i] = val
            result = {"totalUpdatedRows": len(affected)}
        else:
            raise AssertionError(suffix)
        if writing_cells and self.fault == "after":
            self.fault = None
            raise SheetsError("test timeout")
        return result

    @staticmethod
    def assert_sheet(grid):
        assert grid["sheetId"] == 48


class SheetsTests(unittest.TestCase):
    def test_timeout_is_replayable_and_uses_raw(self):
        for fault in ("before", "after"):
            with self.subTest(fault=fault):
                store, api = MemoryStore(), MemorySheets()
                store.add("key", 2)
                api.fault = fault
                with self.assertRaises(SheetsError):
                    api.sync(store)
                self.assertEqual(len(store.tasks), 1)
                if fault == "after":
                    api.rows[2][9] = "Обсудить вакансию"
                api.sync(store)
                self.assertEqual([i for i, row in api.rows.items() if row[0] == "key"], [2])
                self.assertEqual(api.rows[2][4:7], ["", "", "=1+1"])
                self.assertEqual(api.rows[2][9], "Обсудить вакансию" if fault == "after" else "")
                self.assertFalse(store.tasks)

    def test_retry_follows_row_moved_after_read_and_preserves_both_notes(self):
        store, api = MemoryStore(), MemorySheets()
        store.add("alpha", 2)
        store.add("beta", 3)
        api.sync(store)
        for row in (2, 3):
            api.rows[row][7:] = [f"{api.rows[row][0]}-{i}" for i in range(4)]
        store.add("alpha", 2, synced=True)
        store.meetings["alpha"]["answer"] = "=первый ответ"
        api.fault = "after"
        with self.assertRaises(SheetsError):
            api.sync(store)
        api.rows[2][9] = "правка между попытками"
        # A newer answer arrives before the retry, so an actual write is required.
        store.meetings["alpha"]["answer"] = "=последний ответ"
        original = api._request
        def move_then_write(method, suffix="", **kwargs):
            if suffix in (":batchUpdate", "/values:batchUpdateByDataFilter"):
                api._request = original
                api.rows[2], api.rows[3] = api.rows[3], api.rows[2]
                for tag in api.tags.values():
                    tag["row"] = 5 - tag["row"]
            return original(method, suffix, **kwargs)
        api._request = move_then_write
        api.sync(store)
        self.assertEqual([api.rows[i][0] for i in (2, 3)], ["beta", "alpha"])
        self.assertEqual(api.rows[2][6:], ["=1+1", "beta-0", "beta-1", "beta-2", "beta-3"])
        self.assertEqual(api.rows[3][6:], ["=последний ответ", "alpha-0", "alpha-1",
                                          "правка между попытками", "alpha-3"])
        self.assertFalse(store.tasks)

    def test_first_export_inserts_without_overwriting_new_occupant(self):
        store, api = MemoryStore(), MemorySheets()
        store.add("new", 2)
        original = api._batch
        def occupy_then_insert(requests):
            api.rows[2] = ["old"] + [""] * 6 + ["A", "B", "C", "D"]
            original(requests)
        api._batch = occupy_then_insert
        api.sync(store)
        self.assertEqual(api.rows[2][0], "new")
        self.assertEqual(api.rows[3], ["old"] + [""] * 6 + ["A", "B", "C", "D"])

    def test_movement_while_binding_legacy_data_leaves_cells_intact_until_retry(self):
        store, api = MemoryStore(), MemorySheets()
        store.add("alpha", 2, synced=True)
        api.rows[2] = ["alpha"] + [""] * 6 + ["A"] * 4
        api.rows[3] = ["beta"] + [""] * 6 + ["B"] * 4
        original = api._batch
        def move_then_attach(requests):
            api._batch = original
            api.rows[2], api.rows[3] = api.rows[3], api.rows[2]
            original(requests)
        api._batch = move_then_attach
        with self.assertRaises(SheetsError):
            api.sync(store)
        self.assertEqual(api.rows[2], ["beta"] + [""] * 6 + ["B"] * 4)
        self.assertEqual(api.rows[3], ["alpha"] + [""] * 6 + ["A"] * 4)
        self.assertTrue(store.tasks)
        api.sync(store)
        self.assertEqual(api.rows[2], ["beta"] + [""] * 6 + ["B"] * 4)
        self.assertEqual(api.rows[3][6:], ["=1+1"] + ["A"] * 4)

    def test_moved_row_and_conflicts_leave_notes_in_place(self):
        store, api = MemoryStore(), MemorySheets()
        store.add("key", 2, synced=True)
        api.rows[2] = ["other"] + [""] * 10
        api.rows[4] = ["key"] + [""] * 6 + ["Рога", "", "заметка", ""]
        api.sync(store)
        self.assertEqual(api.manual_snapshot()["key"]["Компания"], "Рога")
        self.assertEqual(api.rows[2][0], "other")
        store.add("key", 4, synced=True)
        api.rows[5] = api.rows[4][:]
        with self.assertRaises(SheetsError):
            api.sync(store)
        self.assertIn("key", store.errors)

    def test_merge_retries_after_target_copy_and_keeps_both_notes(self):
        store, api = MemoryStore(), MemorySheets()
        store.add("source", 2, op="merge", synced=True, target_id="target")
        api.rows[2] = ["source"] + [""] * 6 + ["", "", "второе", ""]
        api.rows[3] = ["target"] + [""] * 6 + ["", "", "первое", ""]
        api.fault = "after"
        with self.assertRaises(SheetsError):
            api.sync(store)
        self.assertEqual(api.rows[2][9], "второе")
        self.assertEqual(api.rows[3][9], "первое\nвторое")
        api.sync(store)
        self.assertEqual(api.rows[3][9], "первое\nвторое")
        self.assertEqual(api.rows[2], [""] * 11)
        self.assertFalse(store.tasks)

    def test_disappearing_merge_target_never_clears_source_notes(self):
        store, api = MemoryStore(), MemorySheets()
        store.add("source", 2, op="merge", synced=True, target_id="target")
        api.rows[2] = ["source"] + [""] * 8 + ["сохранить", ""]
        api.rows[3] = ["target"] + [""] * 10
        original = api._request

        def remove_target_then_write(method, suffix="", **kwargs):
            if suffix == "/values:batchUpdateByDataFilter":
                api._request = original
                del api.rows[3]
                api.tags = {n: t for n, t in api.tags.items() if t["row"] != 3}
            return original(method, suffix, **kwargs)

        api._request = remove_target_then_write
        with self.assertRaises(SheetsError):
            api.sync(store)
        self.assertEqual(api.rows[2][9], "сохранить")
        self.assertTrue(store.tasks)

    def test_unrelated_schema_is_rejected_even_on_pinned_or_renamed_page(self):
        api = MemorySheets()
        api.ready = False
        self.assertEqual(api.setup(), 48)
        api.rows[1][1] = "Произвольная колонка"
        with self.assertRaises(SheetsError):
            api.setup()
        self.assertFalse(api.writes)

    def test_blank_slot_with_manual_data_blocks_only_that_meeting(self):
        store, api = MemoryStore(), MemorySheets()
        store.add("new", 2)
        store.add("safe", 3)
        api.rows[2] = [""] * 7 + ["Сохранить вручную", "", "", ""]
        with self.assertRaises(SheetsError):
            api.sync(store)
        self.assertEqual(api.rows[2][7], "Сохранить вручную")
        self.assertEqual(api.rows[2][0], "")
        self.assertEqual(api.rows[3][0], "safe")
        self.assertEqual([job["id"] for job in store.tasks], ["new"])

    def test_delete_clears_entire_moved_row_and_retry_acknowledges(self):
        store, api = MemoryStore(), MemorySheets()
        store.add("delete-me", 2, op="delete", synced=True)
        api.rows[2] = ["unrelated"] + [""] * 9 + ["сохранить"]
        api.rows[6] = ["delete-me"] + [""] * 9 + ["удалить"]
        api.fault = "after"
        with self.assertRaises(SheetsError):
            api.sync(store)
        api.sync(store)
        self.assertEqual(api.rows[6], [""] * 11)
        self.assertEqual(api.rows[2][-1], "сохранить")
        self.assertFalse(store.tasks)

    def test_deletion_refuses_to_ack_a_moved_row_with_missing_id(self):
        store, api = MemoryStore(), MemorySheets()
        store.add("key", 2)
        api.sync(store)
        api.rows[5] = api.rows.pop(2)
        api.rows[5][0] = ""
        api.rows[5][7] = "ручная заметка"
        for tag in api.tags.values():
            tag["row"] = 5
        store.add("key", 2, op="delete", synced=True)
        with self.assertRaises(SheetsError):
            api.sync(store)
        self.assertEqual(api.rows[5][7], "ручная заметка")
        self.assertTrue(store.tasks)

    def test_setup_creates_schema_and_filter_in_one_atomic_batch(self):
        api = Sheets("unused", "test")
        api._request = Mock(side_effect=[{"sheets": [
            {"properties": {"sheetId": 3, "title": "Сценарии"}}]}, {}])
        new_id = api.setup()
        self.assertNotEqual(new_id, 3)
        mutation = api._request.call_args_list[1]
        self.assertEqual(mutation.args, ("POST", ":batchUpdate"))
        add, header, hide, view = mutation.kwargs["json"]["requests"]
        self.assertEqual(add["addSheet"]["properties"]["sheetId"], new_id)
        self.assertEqual(add["addSheet"]["properties"]["title"], "Контакты")
        self.assertEqual(add["addSheet"]["properties"]["gridProperties"]["frozenRowCount"], 1)
        self.assertEqual([c["userEnteredValue"]["stringValue"]
                          for c in header["updateCells"]["rows"][0]["values"]], HEADERS)
        self.assertTrue(hide["updateDimensionProperties"]["properties"]["hiddenByUser"])
        self.assertEqual(view["addFilterView"]["filter"]["range"], {
            "sheetId": new_id, "startColumnIndex": 0, "endColumnIndex": 11})

    def test_setup_creates_english_tab_with_configured_title(self):
        api = Sheets("unused", "test", sheet_title="Contacts")
        api._request = Mock(side_effect=[{"sheets": []}, {}])
        api.setup()
        requests = api._request.call_args.kwargs["json"]["requests"]
        self.assertEqual(requests[0]["addSheet"]["properties"]["title"], "Contacts")

    def test_setup_reuses_legacy_tab_without_creating_a_duplicate(self):
        api = Sheets("unused", "test")
        api._request = Mock(return_value={"sheets": [{"properties": {
            "sheetId": 72, "title": "Знакомства", "gridProperties": {"frozenRowCount": 1},
        }}]})
        api._read = Mock(return_value=({}, True))
        self.assertEqual(api.setup(), 72)
        api._read.assert_called_once_with(header_only=True)
        requests = api._request.call_args.kwargs["json"]["requests"]
        self.assertEqual(list(requests[0]), ["addFilterView"])

    def test_pinned_missing_id_never_creates_replacement(self):
        api = Sheets("unused", "test", 71)
        api._request = Mock(return_value={"sheets": [
            {"properties": {"sheetId": 72, "title": "Знакомства"}}]})
        with self.assertRaises(SheetsError):
            api.setup()
        self.assertEqual(api._request.call_count, 1)

    def test_sqlite_outbox_syncs_corrects_and_deletes_the_same_contact(self):
        from networking.store import Store

        store, api = Store(":memory:"), MemorySheets()
        self.addCleanup(store.close)
        spring = store.event("Первая встреча", "2026-04-01")
        winter = store.event("Вторая встреча", "2026-12-07")
        first = store.card(91, "Аня", None, spring["code"], 100, 2)
        second = store.card(91, "Аня", None, winter["code"], 101, 3)
        self.assertEqual(api.sync(store), 2)
        first_row = store.location(first)["sheet_row"]
        second_row = store.location(second)["sheet_row"]
        api.rows[first_row][7] = "Старая запись"
        api.rows[second_row][7] = "Новая запись"
        store.incoming(91, 102, "=личная заметка", 100, 4)
        self.assertEqual(store.correct(first, winter["code"]), second)
        self.assertEqual(api.sync(store), 2)
        self.assertEqual(api.rows[second_row][6], "=личная заметка")
        self.assertEqual(api.rows[second_row][7], "Новая запись\nСтарая запись")
        self.assertEqual(set(api.manual_snapshot()), {second})
        store.delete(second)
        api.sync(store)
        self.assertFalse(api.manual_snapshot())
        self.assertFalse(store.pending())
