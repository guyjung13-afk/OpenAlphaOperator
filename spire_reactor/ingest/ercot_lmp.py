"""
ERCOT real-time hub and load-zone prices. No API key.

Primary: the public dashboard JSON (interval-ending settlement point prices).
Fallback: public MIS report 12301 (NP6-905-CD), hubs and load zones only.
Resource-node rows in that report are skipped and never stored.
"""

from __future__ import annotations

import csv
import io
import os
import re
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from spire_reactor.tags.schema import (
    ERCOT_DASHBOARD_FIELDS,
    QUALITY_GOOD,
    ercot_lmp_tag,
)

ERCOT_PRICES_URL = os.getenv(
    "ERCOT_PRICES_URL",
    "https://www.ercot.com/api/1/services/read/dashboards/system-wide-prices.json",
)
ERCOT_DOC_LIST_URL = "https://www.ercot.com/misapp/servlets/IceDocListJsonWS"
ERCOT_DOWNLOAD_URL = "https://www.ercot.com/misdownload/servlets/mirDownload"
ERCOT_REPORT_TYPE_ID = os.getenv("ERCOT_REPORT_TYPE_ID", "12301")
_CT = ZoneInfo("America/Chicago")
_ALLOWED = set(ERCOT_DASHBOARD_FIELDS.values())
_HEADERS = {
    "User-Agent": "OpenAlphaOperator/0.1 (public ERCOT price desk)",
    "Accept": "application/json, text/csv, application/zip, */*",
}


def _sample(entity: str, moment: datetime, value: Any) -> dict[str, Any] | None:
    if entity not in _ALLOWED or value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return {
        "tag": ercot_lmp_tag(entity),
        "ts": moment.astimezone(timezone.utc),
        "value": number,
        "unit": "USD/MWh",
        "quality": QUALITY_GOOD,
    }


_TZ_OFFSETS: tuple[tuple[str, str], ...] = (
    (" CDT", "-05:00"),
    (" CST", "-06:00"),
    (" UTC", "+00:00"),
    (" GMT", "+00:00"),
)
_DST_FLAG_KEYS = ("dstFlag", "DSTFlag", "repeatHourFlag", "repeatHour", "dst_flag")


def _is_dst_repeat(flag: Any) -> bool:
    if isinstance(flag, bool):
        return flag
    return str(flag or "").strip().upper() in {"Y", "YES", "TRUE", "1"}


def _is_ambiguous_ct(naive: datetime) -> bool:
    """True when a naive local America/Chicago clock time falls in the fall-back repeated hour."""
    t0 = naive.replace(tzinfo=_CT, fold=0)
    t1 = naive.replace(tzinfo=_CT, fold=1)
    return t0.utcoffset() != t1.utcoffset()


def _clean_ts_text(text: str) -> str:
    cleaned = text.strip().replace("Z", "+00:00")
    upper = cleaned.upper()
    for suffix, offset in _TZ_OFFSETS:
        if upper.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].strip() + offset
            break
    if len(cleaned) >= 5 and cleaned[-5] in "+-" and cleaned[-3] != ":":
        cleaned = cleaned[:-2] + ":" + cleaned[-2:]
    if " " in cleaned and "T" not in cleaned:
        cleaned = cleaned.replace(" ", "T", 1)
    return cleaned


def _parse_offset_ts(text: str, *, fold: int = 0) -> datetime:
    cleaned = _clean_ts_text(text)
    moment = datetime.fromisoformat(cleaned)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_CT, fold=1 if fold else 0)
    return moment.astimezone(timezone.utc)


def _row_dst_flag(row: dict[str, Any]) -> Any:
    for key in _DST_FLAG_KEYS:
        if key in row and row[key] is not None and str(row[key]).strip() != "":
            return row[key]
    return None


def _is_descending_rows(rows: list[Any]) -> bool:
    """Infer whether dashboard rows are ordered newest-first from unambiguous timestamps."""
    parsed: list[datetime] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("timestamp"):
            continue
        try:
            moment = datetime.fromisoformat(_clean_ts_text(str(row["timestamp"])))
        except ValueError:
            continue
        if moment.tzinfo is not None:
            parsed.append(moment.astimezone(timezone.utc))
        elif not _is_ambiguous_ct(moment):
            parsed.append(moment.replace(tzinfo=_CT).astimezone(timezone.utc))
    if len(parsed) >= 2:
        return parsed[0] > parsed[-1]
    return False


def _samples_from_dashboard(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = payload.get("rtSppData") or []
    samples: list[dict[str, Any]] = []
    if not isinstance(rows, list):
        return samples
    descending = _is_descending_rows(rows)
    seen_ambiguous: set[datetime] = set()
    second_pass = False
    prev_naive: datetime | None = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_ts = row.get("timestamp")
        flag = _row_dst_flag(row)
        moment: datetime | None = None
        if raw_ts:
            try:
                parsed = datetime.fromisoformat(_clean_ts_text(str(raw_ts)))
            except ValueError:
                continue
            if parsed.tzinfo is not None:
                moment = parsed.astimezone(timezone.utc)
            elif (
                row.get("deliveryDate")
                and row.get("deliveryHour") is not None
                and row.get("deliveryInterval") is not None
                and flag is not None
            ):
                try:
                    moment = _mis_interval_end(
                        str(row["deliveryDate"]),
                        str(row["deliveryHour"]),
                        str(row["deliveryInterval"]),
                        str(flag),
                    )
                except (TypeError, ValueError):
                    moment = parsed.replace(tzinfo=_CT, fold=1 if _is_dst_repeat(flag) else 0).astimezone(timezone.utc)
            elif flag is not None:
                moment = parsed.replace(tzinfo=_CT, fold=1 if _is_dst_repeat(flag) else 0).astimezone(timezone.utc)
            elif _is_ambiguous_ct(parsed):
                if descending:
                    if parsed in seen_ambiguous or (prev_naive is not None and parsed > prev_naive):
                        second_pass = True
                    fold = 0 if second_pass else 1
                else:
                    if parsed in seen_ambiguous or (prev_naive is not None and parsed < prev_naive):
                        second_pass = True
                    fold = 1 if second_pass else 0
                seen_ambiguous.add(parsed)
                moment = parsed.replace(tzinfo=_CT, fold=fold).astimezone(timezone.utc)
            else:
                moment = parsed.replace(tzinfo=_CT, fold=0).astimezone(timezone.utc)
            if parsed.tzinfo is None:
                prev_naive = parsed
        elif (
            row.get("deliveryDate")
            and row.get("deliveryHour") is not None
            and row.get("deliveryInterval") is not None
        ):
            try:
                moment = _mis_interval_end(
                    str(row["deliveryDate"]),
                    str(row["deliveryHour"]),
                    str(row["deliveryInterval"]),
                    str(flag or "N"),
                )
            except (TypeError, ValueError):
                continue
        if moment is None:
            continue
        for field, entity in ERCOT_DASHBOARD_FIELDS.items():
            sample = _sample(entity, moment, row.get(field))
            if sample:
                samples.append(sample)
    return samples


def _mis_interval_end(date_s: str, hour_ending: str, interval: str, dst_flag: str) -> datetime:
    """
    Convert ERCOT DeliveryDate / DeliveryHour / DeliveryInterval / DSTFlag to interval-ending UTC.

    Anchor the 15-minute interval start in America/Chicago with the DST repeat fold,
    convert to UTC, then add 15 minutes. That keeps HE 02 interval 4 (DSTFlag=N,
    01:45-02:00 CDT -> 07:00Z / 01:00 CST) distinct from its repeated twin
    (DSTFlag=Y, 01:45-02:00 CST -> 08:00Z / 02:00 CST), and avoids nonexistent
    02:00 wall-clock times on spring-forward days.
    """
    raw_date = date_s.strip()
    if "-" in raw_date:
        day = datetime.strptime(raw_date, "%Y-%m-%d")
    else:
        day = datetime.strptime(raw_date, "%m/%d/%Y")
    start = day + timedelta(hours=int(hour_ending) - 1, minutes=(int(interval) - 1) * 15)
    fold = 1 if _is_dst_repeat(dst_flag) else 0
    local_start = datetime(
        start.year,
        start.month,
        start.day,
        start.hour,
        start.minute,
        tzinfo=_CT,
        fold=fold,
    )
    return local_start.astimezone(timezone.utc) + timedelta(minutes=15)


def _samples_from_csv(text: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(text))
    samples: list[dict[str, Any]] = []
    for row in reader:
        name = (row.get("SettlementPointName") or "").strip()
        if name not in _ALLOWED:
            continue
        try:
            moment = _mis_interval_end(
                row.get("DeliveryDate") or "",
                row.get("DeliveryHour") or "",
                row.get("DeliveryInterval") or "",
                row.get("DSTFlag") or "N",
            )
        except (TypeError, ValueError):
            continue
        sample = _sample(name, moment, row.get("SettlementPointPrice"))
        if sample:
            samples.append(sample)
    return samples


def _csv_from_download(content: bytes) -> str:
    if content[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(content)) as bundle:
            names = [name for name in bundle.namelist() if name.lower().endswith(".csv")]
            if not names:
                raise ValueError("MIS zip has no csv")
            return bundle.read(names[0]).decode("utf-8", "replace")
    return content.decode("utf-8", "replace")


def _latest_mis_docs(client: httpx.Client, limit: int) -> list[str]:
    response = client.get(
        ERCOT_DOC_LIST_URL,
        params={"reportTypeId": ERCOT_REPORT_TYPE_ID},
        headers=_HEADERS,
    )
    response.raise_for_status()
    payload = response.json()
    docs = (payload.get("ListDocsByRptTypeRes") or {}).get("DocumentList") or []
    if isinstance(docs, dict):
        docs = [docs]
    rows: list[tuple[str, str]] = []
    for item in docs:
        doc = item.get("Document") if isinstance(item, dict) else None
        if not isinstance(doc, dict):
            continue
        ext = str(doc.get("Extension") or "").lower()
        friendly = str(doc.get("FriendlyName") or "")
        if ext not in {"zip", "csv"} and not friendly.lower().endswith("csv"):
            continue
        doc_id = str(doc.get("DocID") or "").strip()
        published = str(doc.get("PublishDate") or "")
        if doc_id:
            rows.append((published, doc_id))
    rows.sort(reverse=True)
    return [doc_id for _published, doc_id in rows[:limit]]


_MIS_CSV_NAME = re.compile(r"SPPHLZNP6905_(\d{8})_(\d{4})_csv", re.IGNORECASE)


def _mis_name_ts(friendly: str, *, publish_date: str | None = None) -> datetime | None:
    matched = _MIS_CSV_NAME.search(friendly)
    if not matched:
        return None
    day = datetime.strptime(matched.group(1), "%Y%m%d")
    hourmin = matched.group(2)
    hour, minute = int(hourmin[:2]), int(hourmin[2:])
    try:
        naive = datetime(day.year, day.month, day.day, hour, minute)
    except ValueError:
        return None
    if _is_ambiguous_ct(naive) and publish_date:
        try:
            pub_utc = _parse_offset_ts(publish_date)
        except ValueError:
            pub_utc = None
        if pub_utc is not None:
            utc0 = naive.replace(tzinfo=_CT, fold=0).astimezone(timezone.utc)
            utc1 = naive.replace(tzinfo=_CT, fold=1).astimezone(timezone.utc)
            if abs((pub_utc - utc1).total_seconds()) < abs((pub_utc - utc0).total_seconds()):
                return utc1
            return utc0
    return naive.replace(tzinfo=_CT, fold=0).astimezone(timezone.utc)


def backfill_ercot_around(at: datetime, *, client: httpx.Client | None = None) -> list[dict[str, Any]]:
    """Download the public MIS interval at or just before ``at``. Used for 24h deltas."""
    own = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(20.0, connect=5.0), follow_redirects=True)
    try:
        response = client.get(
            ERCOT_DOC_LIST_URL,
            params={"reportTypeId": ERCOT_REPORT_TYPE_ID},
            headers=_HEADERS,
        )
        response.raise_for_status()
        payload = response.json()
        docs = (payload.get("ListDocsByRptTypeRes") or {}).get("DocumentList") or []
        if isinstance(docs, dict):
            docs = [docs]
        target = at.astimezone(timezone.utc)
        best: tuple[datetime, str] | None = None
        for item in docs:
            doc = item.get("Document") if isinstance(item, dict) else None
            if not isinstance(doc, dict):
                continue
            friendly = str(doc.get("FriendlyName") or "")
            published = str(doc.get("PublishDate") or "")
            moment = _mis_name_ts(friendly, publish_date=published or None)
            doc_id = str(doc.get("DocID") or "").strip()
            if moment is None or not doc_id or moment > target:
                continue
            if best is None or moment > best[0]:
                best = (moment, doc_id)
        if best is None:
            return []
        response = client.get(
            ERCOT_DOWNLOAD_URL,
            params={"doclookupId": best[1]},
            headers=_HEADERS,
        )
        response.raise_for_status()
        return _samples_from_csv(_csv_from_download(response.content))
    except Exception:  # noqa: BLE001 — a missed 24h point must not drop live prices
        return []
    finally:
        if own:
            client.close()


def _samples_from_mis(client: httpx.Client) -> list[dict[str, Any]]:

    samples: list[dict[str, Any]] = []
    for doc_id in _latest_mis_docs(client, limit=6):
        response = client.get(
            ERCOT_DOWNLOAD_URL,
            params={"doclookupId": doc_id},
            headers=_HEADERS,
        )
        response.raise_for_status()
        samples.extend(_samples_from_csv(_csv_from_download(response.content)))
    return samples


def fetch_ercot_lmp(client: httpx.Client | None = None) -> dict[str, Any]:
    """Return hub/load-zone samples, or an unavailable result. Never fills prices."""
    own = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(20.0, connect=5.0), follow_redirects=True)
    try:
        return _fetch_ercot_with_client(client)
    finally:
        if own:
            client.close()


def _fetch_ercot_with_client(client: httpx.Client) -> dict[str, Any]:
    dashboard_error = "not tried"
    try:
        response = client.get(ERCOT_PRICES_URL, headers=_HEADERS)
        response.raise_for_status()
        body = response.content.lstrip()
        if body[:1] in {b"<", b""}:
            raise ValueError("dashboard response was not JSON")
        samples = _samples_from_dashboard(response.json())
        if samples:
            last = max(sample["ts"] for sample in samples)
            return {
                "source": "ercot",
                "ok": True,
                "state": "ok",
                "message": f"ERCOT public prices · {len(samples)} samples · last {last.isoformat()}",
                "samples": samples,
            }
        dashboard_error = "dashboard JSON had no hub prices"
    except Exception as exc:  # noqa: BLE001 — fall through to the public MIS report
        dashboard_error = str(exc)
    try:
        samples = _samples_from_mis(client)
        if samples:
            last = max(sample["ts"] for sample in samples)
            return {
                "source": "ercot",
                "ok": True,
                "state": "ok",
                "message": (
                    f"ERCOT MIS report {ERCOT_REPORT_TYPE_ID} · "
                    f"{len(samples)} samples · last {last.isoformat()}"
                ),
                "samples": samples,
            }
        message = f"source unavailable: {dashboard_error}; MIS report had no hub prices"
    except Exception as exc:  # noqa: BLE001
        message = f"source unavailable: {dashboard_error}; MIS {exc}"
    return {
        "source": "ercot",
        "ok": False,
        "state": "unavailable",
        "message": message,
        "samples": [],
    }
