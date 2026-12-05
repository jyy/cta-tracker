"""Pluggable CTA transit prediction providers (GTFS-Realtime & Legacy BusTime).

Supports driving the LED matrix from either:
1. ``GtfsRealtimeProvider`` — Official CTA GTFS-Realtime ``TripUpdates.pb`` feed
   (``https://transitdata.transitchicago.com/GtfsRealtime/TripUpdates.pb``),
   decoded with a fast zero-dependency pure-Python Protobuf parser and retaining
   downstream stop arrival timestamps for destination-arrival filtering.
2. ``BusTimeProvider`` — Legacy CTA Bus Tracker REST v2 JSON API
   (``http://www.ctabustracker.com/bustime/api/v2/getpredictions``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import gzip
import json
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import requests
except ImportError:
    requests = None

BUSTIME_API_URL = "http://www.ctabustracker.com/bustime/api/v2/getpredictions"
GTFS_TRIP_UPDATES_URL = "https://transitdata.transitchicago.com/GtfsRealtime/TripUpdates.pb"
GTFS_SERVICE_ALERTS_URL = "https://transitdata.transitchicago.com/GtfsRealtime/ServiceAlerts.pb"

# Informational CTA BusTime messages that indicate an empty schedule/feed rather than an API failure
BENIGN_CTA_ERRORS = frozenset({
    "no arrival times",
    "no service scheduled",
})

# GTFS-Realtime ScheduleRelationship enum values
_TRIP_CANCELED_OR_DELETED = frozenset({3, 5})  # 3 = CANCELED, 5 = DELETED
_STOP_SKIPPED = 1  # 1 = SKIPPED


@dataclass
class BusPrediction:
    """Normalized prediction record returned by any CTA API provider."""

    uid: str
    formatted_time: str
    sort_val: int
    provider: str = ""
    vehicle_id: str = ""
    trip_id: str = ""
    arrival_epoch: int | None = None
    dest_arrival_epoch: int | None = None
    past_origin: bool = False
    origin_seconds: float | None = None
    dest_seconds: float | None = None
    # Downstream stop_id -> predicted unix epoch timestamp along the same trip
    downstream_arrivals: dict[str, int] = field(default_factory=dict)

    def as_tuple(self) -> tuple[str, str, int]:
        """Backward-compatible ``(uid, formatted_time, sort_val)`` tuple."""
        return (self.uid, self.formatted_time, self.sort_val)


# --- Pure-Python GTFS-Realtime Protobuf Wire Decoder ---

def _read_varint(buf: bytes, pos: int, end: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while pos < end:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ValueError("Malformed protobuf varint")
    raise ValueError("Truncated protobuf varint")


def _iter_pb_fields(buf: bytes, start: int = 0, end: int | None = None):
    if end is None:
        end = len(buf)
    pos = start
    while pos < end:
        tag, pos = _read_varint(buf, pos, end)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0:
            raise ValueError("Invalid protobuf field number 0")
        if wire_type == 0:  # Varint
            val, pos = _read_varint(buf, pos, end)
            yield field_num, 0, val
        elif wire_type == 2:  # Length-delimited
            ln, pos = _read_varint(buf, pos, end)
            nxt = pos + ln
            if nxt > end:
                raise ValueError("Truncated length-delimited protobuf field")
            yield field_num, 2, (pos, nxt)
            pos = nxt
        elif wire_type == 5:  # 32-bit fixed/float
            if pos + 4 > end:
                raise ValueError("Truncated 32-bit protobuf field")
            pos += 4
        elif wire_type == 1:  # 64-bit fixed/double
            if pos + 8 > end:
                raise ValueError("Truncated 64-bit protobuf field")
            pos += 8
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type}")


def _parse_stop_time_event_epoch(buf: bytes, start: int, end: int) -> int | None:
    # StopTimeEvent: field 1 = delay (int32), field 2 = time (int64 unix epoch)
    for fn, wt, val in _iter_pb_fields(buf, start, end):
        if fn == 2 and wt == 0:
            return val
    return None


def parse_gtfs_trip_updates(
    pb_bytes: bytes,
    route: str,
    stop_id: str,
    now_ts: float | None = None,
    dest_stop_id: str | None = None,
) -> list[BusPrediction]:
    """Decode GTFS-Realtime ``TripUpdates.pb`` bytes and extract arrivals for ``(route, stop_id)``.

    When ``dest_stop_id`` is provided (e.g. ``8193`` for Western & Addison / Lane Tech),
    also populates ``dest_arrival_epoch`` and includes buses that have passed ``stop_id``
    and are currently between ``stop_id`` and ``dest_stop_id`` (``past_origin=True``).
    """
    if not pb_bytes:
        raise ValueError("Empty GTFS-Realtime payload")

    target_route = str(route).strip().upper()
    target_stop = str(stop_id).strip()
    target_dest = str(dest_stop_id).strip() if dest_stop_id else ""
    ref_ts = float(now_ts) if now_ts is not None else time.time()

    has_header = False
    raw_matches: list[BusPrediction] = []

    for fn, wt, val in _iter_pb_fields(pb_bytes):
        if fn == 1 and wt == 2:  # FeedHeader
            has_header = True
        elif fn == 2 and wt == 2:  # FeedEntity
            tu_span = None
            entity_id = ""
            is_deleted = False
            for ef, ew, ev in _iter_pb_fields(pb_bytes, *val):
                if ef == 1 and ew == 2:
                    entity_id = pb_bytes[ev[0] : ev[1]].decode("utf-8", "replace")
                elif ef == 2 and ew == 0:
                    is_deleted = bool(ev)
                elif ef == 3 and ew == 2:  # trip_update
                    tu_span = ev

            if is_deleted or tu_span is None:
                continue

            trip_span = None
            vehicle_span = None
            stu_spans = []
            for tf, tw, tv in _iter_pb_fields(pb_bytes, *tu_span):
                if tf == 1 and tw == 2:
                    trip_span = tv
                elif tf == 2 and tw == 2:
                    stu_spans.append(tv)
                elif tf == 3 and tw == 2:
                    vehicle_span = tv

            if trip_span is None or not stu_spans:
                continue

            # TripDescriptor: 1=trip_id, 4=schedule_relationship, 5=route_id
            route_id = ""
            trip_id = ""
            trip_sched_rel = 0
            for trf, trw, trv in _iter_pb_fields(pb_bytes, *trip_span):
                if trf == 1 and trw == 2:
                    trip_id = pb_bytes[trv[0] : trv[1]].decode("utf-8", "replace")
                elif trf == 4 and trw == 0:
                    trip_sched_rel = trv
                elif trf == 5 and trw == 2:
                    route_id = pb_bytes[trv[0] : trv[1]].decode("utf-8", "replace")

            if route_id.strip().upper() != target_route:
                continue
            if trip_sched_rel in _TRIP_CANCELED_OR_DELETED:
                continue

            vehicle_id = ""
            if vehicle_span is not None:
                for vf, vw, vv in _iter_pb_fields(pb_bytes, *vehicle_span):
                    if vf == 1 and vw == 2:
                        vehicle_id = pb_bytes[vv[0] : vv[1]].decode("utf-8", "replace").strip()

            origin_epoch = None
            dest_epoch = None
            downstream: dict[str, int] = {}

            for stu_span in stu_spans:
                stu_stop_id = ""
                arr_epoch = None
                dep_epoch = None
                stu_rel = 0
                for sf, sw, sv in _iter_pb_fields(pb_bytes, *stu_span):
                    if sf == 4 and sw == 2:
                        stu_stop_id = pb_bytes[sv[0] : sv[1]].decode("utf-8", "replace").strip()
                    elif sf == 2 and sw == 2:
                        arr_epoch = _parse_stop_time_event_epoch(pb_bytes, *sv)
                    elif sf == 3 and sw == 2:
                        dep_epoch = _parse_stop_time_event_epoch(pb_bytes, *sv)
                    elif sf == 5 and sw == 0:
                        stu_rel = sv

                if stu_rel == _STOP_SKIPPED:
                    continue

                pred_epoch = arr_epoch if arr_epoch is not None else dep_epoch
                if pred_epoch is None or not stu_stop_id:
                    continue

                if stu_stop_id == target_stop and origin_epoch is None:
                    origin_epoch = pred_epoch
                    downstream[stu_stop_id] = pred_epoch
                elif origin_epoch is not None:
                    downstream[stu_stop_id] = pred_epoch

                if target_dest and stu_stop_id == target_dest and dest_epoch is None:
                    dest_epoch = pred_epoch

            uid = vehicle_id or trip_id or entity_id
            if origin_epoch is not None and (origin_epoch - ref_ts) >= -30:
                delta_sec = origin_epoch - ref_ts
                mins = max(0, int(delta_sec // 60))
                formatted = "DUE" if mins == 0 else f"{mins}m"
                dest_sec = (dest_epoch - ref_ts) if dest_epoch is not None else None
                raw_matches.append(
                    BusPrediction(
                        uid=uid or str(mins),
                        formatted_time=formatted,
                        sort_val=mins,
                        provider="gtfs",
                        vehicle_id=vehicle_id,
                        trip_id=trip_id,
                        arrival_epoch=origin_epoch,
                        dest_arrival_epoch=dest_epoch,
                        past_origin=False,
                        origin_seconds=max(0.0, delta_sec),
                        dest_seconds=dest_sec,
                        downstream_arrivals=downstream,
                    )
                )
            elif target_dest and dest_epoch is not None:
                # Bus has already passed origin_stop (e.g. Berteau) and is heading to dest_stop (e.g. Lane Tech)
                dest_sec = dest_epoch - ref_ts
                if -15 <= dest_sec <= 360:
                    raw_matches.append(
                        BusPrediction(
                            uid=uid or f"dest-{int(dest_sec)}",
                            formatted_time="",
                            sort_val=-max(1, 360 - int(max(0.0, dest_sec))),
                            provider="gtfs",
                            vehicle_id=vehicle_id,
                            trip_id=trip_id,
                            arrival_epoch=None,
                            dest_arrival_epoch=dest_epoch,
                            past_origin=True,
                            origin_seconds=None,
                            dest_seconds=max(0.0, dest_sec),
                            downstream_arrivals={target_dest: dest_epoch},
                        )
                    )

    if not has_header:
        raise ValueError("Invalid GTFS-Realtime payload: missing FeedHeader")

    by_uid: dict[str, BusPrediction] = {}
    for pred in raw_matches:
        prev = by_uid.get(pred.uid)
        if prev is None or pred.sort_val < prev.sort_val:
            by_uid[pred.uid] = pred

    result = list(by_uid.values())
    result.sort(key=lambda p: (p.sort_val, p.dest_arrival_epoch or p.arrival_epoch or 0))
    return result


# --- Legacy CTA BusTime v2 JSON Parser ---

def parse_bustime_predictions(
    data: dict,
    origin_stop_id: str | None = None,
    dest_stop_id: str | None = None,
) -> list[BusPrediction]:
    """Parse CTA BusTime v2 ``getpredictions`` JSON into ``BusPrediction`` objects."""
    if not isinstance(data, dict) or "bustime-response" not in data:
        raise ValueError("Invalid response payload: missing 'bustime-response'")

    resp = data["bustime-response"]
    if not isinstance(resp, dict):
        raise ValueError("Invalid 'bustime-response' payload")

    raw_errors = resp.get("error", [])
    if isinstance(raw_errors, dict):
        raw_errors = [raw_errors]

    api_errors = []
    for err in raw_errors:
        if isinstance(err, dict):
            msg = str(err.get("msg", "")).strip()
        else:
            msg = str(err).strip()
        if not msg:
            api_errors.append("Unknown CTA API error")
        elif msg.lower() not in BENIGN_CTA_ERRORS:
            api_errors.append(msg)

    raw_prds = resp.get("prd", [])
    if isinstance(raw_prds, dict):
        raw_prds = [raw_prds]

    if api_errors and not raw_prds:
        raise RuntimeError("; ".join(api_errors))
    if api_errors:
        print(f"CTA API partial error: {'; '.join(api_errors)}")

    origin_prds = []
    dest_by_uid: dict[str, tuple[int | None, int | None, str, str]] = {}

    for prd in raw_prds:
        stpid = str(prd.get("stpid", "")).strip()
        vid = str(prd.get("vid", "")).strip()
        prdctdn = str(prd.get("prdctdn", "")).strip()
        trip_id = str(prd.get("tatripid", "")).strip()
        uid = vid if vid else str(prd.get("tablockid", "")).strip()

        arr_epoch = None
        prdtm = str(prd.get("prdtm", "")).strip()
        if prdtm:
            try:
                arr_epoch = int(datetime.strptime(prdtm, "%Y%m%d %H:%M").timestamp())
            except ValueError:
                pass

        if dest_stop_id and stpid == str(dest_stop_id).strip():
            d_mins = 0 if prdctdn == "DUE" else (int(prdctdn) if prdctdn.lstrip("-").isdigit() else None)
            if uid and (d_mins is None or d_mins >= 0):
                dest_by_uid[uid] = (arr_epoch, d_mins, vid, trip_id)
            continue

        if origin_stop_id and stpid and stpid != str(origin_stop_id).strip():
            continue

        origin_prds.append((prd, vid, trip_id, uid, prdctdn, arr_epoch))

    parsed: list[BusPrediction] = []
    seen_uids = set()
    for prd, vid, trip_id, uid, prdctdn, arr_epoch in origin_prds:
        try:
            val = int(prdctdn)
            if val < 0:
                continue
            formatted_time = f"{val}m"
            sort_val = val
        except ValueError:
            if prdctdn == "DUE":
                formatted_time = "DUE"
                sort_val = 0
            elif prdctdn == "DLY":
                formatted_time = "DLY"
                sort_val = 99
            else:
                formatted_time = prdctdn
                sort_val = 99

        final_uid = uid or str(sort_val)
        seen_uids.add(final_uid)
        dest_info = dest_by_uid.get(final_uid)
        dest_epoch = dest_info[0] if dest_info else None
        dest_sec = (dest_info[1] * 60.0) if (dest_info and dest_info[1] is not None) else None
        downstream = {str(dest_stop_id): dest_epoch} if (dest_stop_id and dest_epoch) else {}

        parsed.append(
            BusPrediction(
                uid=final_uid,
                formatted_time=formatted_time,
                sort_val=sort_val,
                provider="bustime",
                vehicle_id=vid,
                trip_id=trip_id,
                arrival_epoch=arr_epoch,
                dest_arrival_epoch=dest_epoch,
                past_origin=False,
                origin_seconds=float(sort_val * 60) if sort_val < 99 else None,
                dest_seconds=dest_sec,
                downstream_arrivals=downstream,
            )
        )

    # Include buses that have already passed origin_stop and are heading to dest_stop (<= 6 min away)
    if dest_stop_id:
        for uid, (dest_epoch, d_mins, vid, trip_id) in dest_by_uid.items():
            if uid in seen_uids:
                continue
            if d_mins is not None and 0 <= d_mins <= 6:
                dest_sec = float(d_mins * 60)
                parsed.append(
                    BusPrediction(
                        uid=uid,
                        formatted_time="",
                        sort_val=-max(1, 360 - int(dest_sec)),
                        provider="bustime",
                        vehicle_id=vid,
                        trip_id=trip_id,
                        arrival_epoch=None,
                        dest_arrival_epoch=dest_epoch,
                        past_origin=True,
                        origin_seconds=None,
                        dest_seconds=dest_sec,
                        downstream_arrivals={str(dest_stop_id): dest_epoch} if dest_epoch else {},
                    )
                )

    parsed.sort(key=lambda p: p.sort_val)
    return parsed


# --- Pluggable Provider Classes ---

class GtfsRealtimeProvider:
    """CTA GTFS-Realtime ``TripUpdates.pb`` provider with gzip + HTTP 304 caching."""

    name = "gtfs"

    def __init__(self, api_key: str, feed_url: str = GTFS_TRIP_UPDATES_URL):
        self.api_key = api_key
        self.feed_url = feed_url
        self._last_modified: str | None = None
        self._etag: str | None = None
        self._cached_pb: bytes | None = None

    def _fetch_pb_bytes(self, timeout: int = 12) -> bytes:
        sep = "&" if "?" in self.feed_url else "?"
        url = f"{self.feed_url}{sep}key={urllib.parse.quote(self.api_key)}"
        headers = {
            "Accept-Encoding": "gzip",
            "User-Agent": "cta-tracker/1.0",
        }
        if self._last_modified and self._cached_pb is not None:
            headers["If-Modified-Since"] = self._last_modified
        if self._etag and self._cached_pb is not None:
            headers["If-None-Match"] = self._etag

        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                enc = (resp.headers.get("Content-Encoding") or "").lower()
                pb_bytes = gzip.decompress(raw) if enc == "gzip" else raw
                if resp.headers.get("Last-Modified"):
                    self._last_modified = resp.headers.get("Last-Modified")
                if resp.headers.get("ETag"):
                    self._etag = resp.headers.get("ETag")
                self._cached_pb = pb_bytes
                return pb_bytes
        except urllib.error.HTTPError as e:
            if e.code == 304 and self._cached_pb is not None:
                return self._cached_pb
            if e.code in (401, 403):
                raise RuntimeError(f"CTA GTFS API key rejected (HTTP {e.code})") from e
            raise

    def fetch_predictions(
        self,
        route: str,
        stop_id: str,
        timeout: int = 12,
        now_ts: float | None = None,
        dest_stop_id: str | None = None,
    ) -> list[BusPrediction]:
        pb_bytes = self._fetch_pb_bytes(timeout=timeout)
        return parse_gtfs_trip_updates(
            pb_bytes,
            route=route,
            stop_id=stop_id,
            now_ts=now_ts,
            dest_stop_id=dest_stop_id,
        )


class BusTimeProvider:
    """Legacy CTA Bus Tracker v2 REST JSON provider."""

    name = "bustime"

    def __init__(self, api_key: str, api_url: str = BUSTIME_API_URL):
        self.api_key = api_key
        self.api_url = api_url

    def fetch_predictions(
        self,
        route: str,
        stop_id: str,
        timeout: int = 10,
        now_ts: float | None = None,
        dest_stop_id: str | None = None,
    ) -> list[BusPrediction]:
        stpid_param = f"{stop_id},{dest_stop_id}" if dest_stop_id else stop_id
        params = {
            "key": self.api_key,
            "rt": route,
            "stpid": stpid_param,
            "format": "json",
        }
        if requests is not None:
            resp = requests.get(self.api_url, params=params, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
        else:
            query = urllib.parse.urlencode(params)
            with urllib.request.urlopen(f"{self.api_url}?{query}", timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))

        return parse_bustime_predictions(data, origin_stop_id=stop_id, dest_stop_id=dest_stop_id)


def create_provider(
    provider_choice: str = "auto",
    gtfs_api_key: str | None = None,
    bustime_api_key: str | None = None,
):
    """Instantiate the requested CTA API provider ('auto', 'gtfs', or 'bustime')."""
    choice = (provider_choice or "auto").strip().lower()
    if choice == "auto":
        if gtfs_api_key:
            return GtfsRealtimeProvider(gtfs_api_key)
        if bustime_api_key:
            return BusTimeProvider(bustime_api_key)
        return None
    if choice == "gtfs":
        if not gtfs_api_key:
            raise ValueError("Provider 'gtfs' requested, but CTA_GTFS_API_KEY is not set.")
        return GtfsRealtimeProvider(gtfs_api_key)
    if choice == "bustime":
        if not bustime_api_key:
            raise ValueError("Provider 'bustime' requested, but CTA_API_KEY is not set.")
        return BusTimeProvider(bustime_api_key)
    raise ValueError(f"Unknown CTA provider '{provider_choice}'. Expected 'auto', 'gtfs', or 'bustime'.")


def format_provider_comparison(
    route: str,
    stop_id: str,
    gtfs_preds: list[BusPrediction] | Exception,
    bustime_preds: list[BusPrediction] | Exception,
) -> str:
    """Format a human-readable side-by-side validation report comparing both APIs."""
    ts_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"=== CTA Live API Comparison ({ts_str}) | Route {route} | Stop {stop_id} ==="]

    if isinstance(gtfs_preds, Exception):
        lines.append(f"  GTFS-Realtime : ERROR ({gtfs_preds})")
        gtfs_map = {}
    else:
        summary = ", ".join(f"vid={p.uid}:{p.formatted_time}" for p in gtfs_preds) or "NONE"
        lines.append(f"  GTFS-Realtime : {len(gtfs_preds)} bus(es) -> {summary}")
        gtfs_map = {p.uid: p for p in gtfs_preds}

    if isinstance(bustime_preds, Exception):
        lines.append(f"  Legacy BusTime: ERROR ({bustime_preds})")
        bt_map = {}
    else:
        summary = ", ".join(f"vid={p.uid}:{p.formatted_time}" for p in bustime_preds) or "NONE"
        lines.append(f"  Legacy BusTime: {len(bustime_preds)} bus(es) -> {summary}")
        bt_map = {p.uid: p for p in bustime_preds}

    all_vids = sorted(
        set(gtfs_map) | set(bt_map),
        key=lambda v: min(
            gtfs_map[v].sort_val if v in gtfs_map else 999,
            bt_map[v].sort_val if v in bt_map else 999,
        ),
    )

    if all_vids:
        lines.append("  Per-Vehicle Parity:")
        for vid in all_vids:
            gp = gtfs_map.get(vid)
            bp = bt_map.get(vid)
            g_str = f"{gp.formatted_time} ({len(gp.downstream_arrivals)} downstream stops)" if gp else "missing"
            b_str = bp.formatted_time if bp else "missing"
            if gp and bp:
                diff = abs(gp.sort_val - bp.sort_val)
                status = "MATCH" if diff == 0 else (f"~{diff}m rounding diff" if diff <= 1 else f"DIFF ({diff}m)")
            else:
                status = "ONLY IN GTFS" if gp else "ONLY IN BUSTIME"
            lines.append(f"    Vehicle {vid:>6s}: GTFS={g_str:<30s} | BusTime={b_str:<6s} -> {status}")

    return "\n".join(lines)
