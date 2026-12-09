import assert from "node:assert/strict";
import {test} from "node:test";
import {facilityWindow} from "../src/facilityTime.ts";

test("New York timetable follows property dates across both daylight saving transitions", () => {
  assert.deepEqual(facilityWindow("2026-03-08", "all"), ["2026-03-08T05:00:00.000Z", "2026-03-09T04:00:00.000Z"]);
  assert.deepEqual(facilityWindow("2026-11-01", "all"), ["2026-11-01T04:00:00.000Z", "2026-11-02T05:00:00.000Z"]);
  assert.deepEqual(facilityWindow("2026-12-10", "late"), ["2026-12-10T21:00:00.000Z", "2026-12-11T05:00:00.000Z"]);
});
