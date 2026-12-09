"""ERCOT timestamps remain accurate and distinct across the DST fall-back repeated hour."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from dashboard.cockpit import _clock, _feed_chip_html
from spire_reactor.ingest.ercot_grid import _observed_at
from spire_reactor.ingest.ercot_lmp import (
    _mis_interval_end,
    _mis_name_ts,
    _samples_from_csv,
    _samples_from_dashboard,
    backfill_ercot_around,
)
from spire_reactor.tags.schema import QUALITY_GOOD, ercot_lmp_tag
from spire_reactor.tags.staleness import _as_of_label, evaluate_source
from spire_reactor.tags.store import TagSample, TagStore


@pytest.mark.unit
def test_mis_interval_end_fallback_day_all_100_intervals_distinct_and_monotonic():
    # Sunday Nov 1, 2026: US Central fall-back (25 hours = 100 fifteen-minute intervals).
    schedule: list[tuple[int, int, str]] = []
    for he in range(1, 25):
        for iv in range(1, 5):
            schedule.append((he, iv, "N"))
        if he == 2:
            for iv in range(1, 5):
                schedule.append((he, iv, "Y"))

    stamps = [_mis_interval_end("11/01/2026", str(he), str(iv), dst) for he, iv, dst in schedule]
    assert len(stamps) == 100
    assert len(set(stamps)) == 100
    for left, right in zip(stamps, stamps[1:], strict=False):
        assert right - left == timedelta(minutes=15)

    # Critical boundary: HE=02 IV=4 DST=N ends at 07:00Z (01:00 CST), NOT 08:00Z!
    first_he2_iv4 = _mis_interval_end("11/01/2026", "2", "4", "N")
    repeat_he2_iv4 = _mis_interval_end("11/01/2026", "2", "4", "Y")
    assert first_he2_iv4 == datetime(2026, 11, 1, 7, 0, tzinfo=timezone.utc)
    assert repeat_he2_iv4 == datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
    assert first_he2_iv4 != repeat_he2_iv4


@pytest.mark.unit
def test_mis_interval_end_spring_forward_day_all_92_intervals_monotonic():
    # Sunday Mar 8, 2026: US Central spring-forward (23 hours = 92 intervals; HE 3 skipped).
    schedule = [
        (he, iv, "N")
        for he in range(1, 25)
        if he != 3
        for iv in range(1, 5)
    ]
    stamps = [_mis_interval_end("03/08/2026", str(he), str(iv), dst) for he, iv, dst in schedule]
    assert len(stamps) == 92
    assert len(set(stamps)) == 92
    for left, right in zip(stamps, stamps[1:], strict=False):
        assert right - left == timedelta(minutes=15)
    # HE=02 IV=4 starts 01:45 CST (07:45Z) -> ends 08:00Z (03:00 CDT).
    assert _mis_interval_end("03/08/2026", "2", "4", "N") == datetime(2026, 3, 8, 8, 0, tzinfo=timezone.utc)


@pytest.mark.unit
def test_mis_csv_repeated_hour_prices_stay_distinct_in_tag_store():
    csv_text = "\n".join(
        [
            "DeliveryDate,DeliveryHour,DeliveryInterval,SettlementPointName,SettlementPointType,SettlementPointPrice,DSTFlag",
            "11/01/2026,2,1,HB_HOUSTON,HU,21.00,N",
            "11/01/2026,2,2,HB_HOUSTON,HU,22.00,N",
            "11/01/2026,2,3,HB_HOUSTON,HU,23.00,N",
            "11/01/2026,2,4,HB_HOUSTON,HU,24.00,N",
            "11/01/2026,2,1,HB_HOUSTON,HU,31.00,Y",
            "11/01/2026,2,2,HB_HOUSTON,HU,32.00,Y",
            "11/01/2026,2,3,HB_HOUSTON,HU,33.00,Y",
            "11/01/2026,2,4,HB_HOUSTON,HU,34.00,Y",
        ]
    )
    rows = _samples_from_csv(csv_text)
    assert len(rows) == 8
    store = TagStore()
    store.upsert(
        [
            TagSample(
                tag=row["tag"],
                ts_utc=row["ts"],
                value=row["value"],
                unit=row["unit"],
                quality=QUALITY_GOOD,
                source="ercot",
            )
            for row in rows
        ]
    )
    series = store.series(
        ercot_lmp_tag("HB_HOUSTON"),
        datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 1, 8, 15, tzinfo=timezone.utc),
    )
    assert [(s.ts_utc, s.value) for s in series] == [
        (datetime(2026, 11, 1, 6, 15, tzinfo=timezone.utc), 21.0),
        (datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc), 22.0),
        (datetime(2026, 11, 1, 6, 45, tzinfo=timezone.utc), 23.0),
        (datetime(2026, 11, 1, 7, 0, tzinfo=timezone.utc), 24.0),
        (datetime(2026, 11, 1, 7, 15, tzinfo=timezone.utc), 31.0),
        (datetime(2026, 11, 1, 7, 30, tzinfo=timezone.utc), 32.0),
        (datetime(2026, 11, 1, 7, 45, tzinfo=timezone.utc), 33.0),
        (datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc), 34.0),
    ]


@pytest.mark.unit
def test_dashboard_repeated_hour_offsets_abbreviations_flags_and_naive_sequences():
    # 1. Explicit offsets (-0500 vs -0600)
    offset_samples = _samples_from_dashboard(
        {
            "rtSppData": [
                {"timestamp": "2026-11-01 01:15:00-0500", "hbHouston": 25.0},
                {"timestamp": "2026-11-01 01:15:00-0600", "hbHouston": 45.0},
            ]
        }
    )
    assert [(s["ts"], s["value"]) for s in offset_samples] == [
        (datetime(2026, 11, 1, 6, 15, tzinfo=timezone.utc), 25.0),
        (datetime(2026, 11, 1, 7, 15, tzinfo=timezone.utc), 45.0),
    ]

    # 2. CDT vs CST suffixes
    abbr_samples = _samples_from_dashboard(
        {
            "rtSppData": [
                {"timestamp": "2026-11-01 01:30:00 CDT", "hbHouston": 26.0},
                {"timestamp": "2026-11-01 01:30:00 CST", "hbHouston": 46.0},
            ]
        }
    )
    assert [(s["ts"], s["value"]) for s in abbr_samples] == [
        (datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc), 26.0),
        (datetime(2026, 11, 1, 7, 30, tzinfo=timezone.utc), 46.0),
    ]

    # 3. Naive timestamps with dstFlag
    flag_samples = _samples_from_dashboard(
        {
            "rtSppData": [
                {"timestamp": "2026-11-01 01:45:00", "dstFlag": "N", "hbHouston": 27.0},
                {"timestamp": "2026-11-01 01:45:00", "dstFlag": "Y", "hbHouston": 47.0},
            ]
        }
    )
    assert [(s["ts"], s["value"]) for s in flag_samples] == [
        (datetime(2026, 11, 1, 6, 45, tzinfo=timezone.utc), 27.0),
        (datetime(2026, 11, 1, 7, 45, tzinfo=timezone.utc), 47.0),
    ]

    # 4. Naive sequence without dstFlag (ascending)
    asc_rows = [
        {"timestamp": "2026-11-01 00:45:00", "hbHouston": 10.0},
        {"timestamp": "2026-11-01 01:00:00", "hbHouston": 11.0},
        {"timestamp": "2026-11-01 01:15:00", "hbHouston": 12.0},
        {"timestamp": "2026-11-01 01:30:00", "hbHouston": 13.0},
        {"timestamp": "2026-11-01 01:45:00", "hbHouston": 14.0},
        {"timestamp": "2026-11-01 01:00:00", "hbHouston": 21.0},
        {"timestamp": "2026-11-01 01:15:00", "hbHouston": 22.0},
        {"timestamp": "2026-11-01 01:30:00", "hbHouston": 23.0},
        {"timestamp": "2026-11-01 01:45:00", "hbHouston": 24.0},
        {"timestamp": "2026-11-01 02:00:00", "hbHouston": 25.0},
    ]
    asc_samples = _samples_from_dashboard({"rtSppData": asc_rows})
    asc_ts = [s["ts"] for s in asc_samples]
    assert len(set(asc_ts)) == 10
    for left, right in zip(asc_ts, asc_ts[1:], strict=False):
        assert right - left == timedelta(minutes=15)

    # 5. Naive sequence without dstFlag (descending)
    desc_samples = _samples_from_dashboard({"rtSppData": list(reversed(asc_rows))})
    desc_ts = [s["ts"] for s in desc_samples]
    assert desc_ts == list(reversed(asc_ts))
    assert [s["value"] for s in desc_samples] == [r["hbHouston"] for r in reversed(asc_rows)]


@pytest.mark.unit
def test_mis_backfill_and_display_labels_distinguish_cdt_and_cst():
    cdt_ts = _mis_name_ts(
        "cdr.00012301.0000000000000000.20261101.011505.SPPHLZNP6905_20261101_0115_csv.zip",
        publish_date="2026-11-01T01:15:05-05:00",
    )
    cst_ts = _mis_name_ts(
        "cdr.00012301.0000000000000000.20261101.011505.SPPHLZNP6905_20261101_0115_csv.zip",
        publish_date="2026-11-01T01:15:05-06:00",
    )
    assert cdt_ts == datetime(2026, 11, 1, 6, 15, tzinfo=timezone.utc)
    assert cst_ts == datetime(2026, 11, 1, 7, 15, tzinfo=timezone.utc)

    # Display labels never collapse CDT and CST into identical "01:15 CT".
    assert _clock(cdt_ts) == "01:15 CDT"
    assert _clock(cst_ts) == "01:15 CST"
    assert _as_of_label(cdt_ts, daily=False) == "01:15 CDT"
    assert _as_of_label(cst_ts, daily=False) == "01:15 CST"

    store = TagStore()
    store.set_health([{"source": "ercot", "ok": True, "state": "ok"}])
    store.upsert([TagSample(ercot_lmp_tag("HB_HOUSTON"), cdt_ts, 25.0, "USD/MWh", QUALITY_GOOD, "ercot")])
    chip_cdt = _feed_chip_html(evaluate_source("ercot", store=store, now=cdt_ts + timedelta(minutes=1)))
    assert "01:15 CDT" in chip_cdt

    store.upsert([TagSample(ercot_lmp_tag("HB_HOUSTON"), cst_ts, 45.0, "USD/MWh", QUALITY_GOOD, "ercot")])
    chip_cst = _feed_chip_html(evaluate_source("ercot", store=store, now=cst_ts + timedelta(minutes=1)))
    assert "01:15 CST" in chip_cst

    # Grid _observed_at prefers unambiguous epoch over naive repeated-hour lastUpdated.
    cst_epoch = cst_ts.timestamp()
    observed = _observed_at({"lastUpdated": "2026-11-01 01:15:00"}, {"datetime": cst_epoch})
    assert observed == cst_ts


@pytest.mark.unit
def test_backfill_ercot_around_selects_correct_repeated_hour_doc():
    class _Resp:
        def __init__(self, *, json_body=None, content=b"") -> None:
            self._json = json_body
            self.content = content

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return self._json

    csv_cdt = (
        "DeliveryDate,DeliveryHour,DeliveryInterval,SettlementPointName,SettlementPointType,SettlementPointPrice,DSTFlag\n"
        "11/01/2026,2,1,HB_HOUSTON,HU,25.00,N\n"
    ).encode("utf-8")
    csv_cst = (
        "DeliveryDate,DeliveryHour,DeliveryInterval,SettlementPointName,SettlementPointType,SettlementPointPrice,DSTFlag\n"
        "11/01/2026,2,1,HB_HOUSTON,HU,45.00,Y\n"
    ).encode("utf-8")

    class _Client:
        def __init__(self) -> None:
            self.downloaded: list[str] = []

        def get(self, url: str, params: dict | None = None, headers: dict | None = None) -> _Resp:
            if "IceDocListJsonWS" in url:
                return _Resp(
                    json_body={
                        "ListDocsByRptTypeRes": {
                            "DocumentList": [
                                {
                                    "Document": {
                                        "DocID": "doc-cdt",
                                        "FriendlyName": "SPPHLZNP6905_20261101_0115_csv",
                                        "PublishDate": "2026-11-01T01:15:05-05:00",
                                    }
                                },
                                {
                                    "Document": {
                                        "DocID": "doc-cst",
                                        "FriendlyName": "SPPHLZNP6905_20261101_0115_csv",
                                        "PublishDate": "2026-11-01T01:15:05-06:00",
                                    }
                                },
                            ]
                        }
                    }
                )
            doc_id = (params or {}).get("doclookupId")
            self.downloaded.append(str(doc_id))
            return _Resp(content=csv_cdt if doc_id == "doc-cdt" else csv_cst)

    client = _Client()
    got_cdt = backfill_ercot_around(datetime(2026, 11, 1, 6, 20, tzinfo=timezone.utc), client=client)
    got_cst = backfill_ercot_around(datetime(2026, 11, 1, 7, 20, tzinfo=timezone.utc), client=client)
    assert client.downloaded == ["doc-cdt", "doc-cst"]
    assert got_cdt[0]["value"] == 25.0
    assert got_cdt[0]["ts"] == datetime(2026, 11, 1, 6, 15, tzinfo=timezone.utc)
    assert got_cst[0]["value"] == 45.0
    assert got_cst[0]["ts"] == datetime(2026, 11, 1, 7, 15, tzinfo=timezone.utc)


@pytest.mark.unit
def test_tag_store_preserves_and_orders_zoneinfo_fold_twins():
    from zoneinfo import ZoneInfo

    ct = ZoneInfo("America/Chicago")
    first_twin = datetime(2026, 11, 1, 1, 15, tzinfo=ct, fold=0)
    second_twin = datetime(2026, 11, 1, 1, 15, tzinfo=ct, fold=1)
    store = TagStore()
    store.upsert(
        [
            TagSample(ercot_lmp_tag("HB_HOUSTON"), second_twin, 45.0, "USD/MWh", QUALITY_GOOD, "ercot"),
            TagSample(ercot_lmp_tag("HB_HOUSTON"), first_twin, 25.0, "USD/MWh", QUALITY_GOOD, "ercot"),
        ]
    )
    series = store.series(
        ercot_lmp_tag("HB_HOUSTON"),
        datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc),
    )
    assert [(s.ts_utc, s.value) for s in series] == [
        (datetime(2026, 11, 1, 6, 15, tzinfo=timezone.utc), 25.0),
        (datetime(2026, 11, 1, 7, 15, tzinfo=timezone.utc), 45.0),
    ]
    latest = store.latest(ercot_lmp_tag("HB_HOUSTON"))
    assert latest is not None
    assert latest.ts_utc == datetime(2026, 11, 1, 7, 15, tzinfo=timezone.utc)
    assert latest.value == 45.0
