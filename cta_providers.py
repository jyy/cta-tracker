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
import struct
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import requests
except ImportError:
    requests = None

BUSTIME_API_URL = "http://www.ctabustracker.com/bustime/api/v2/getpredictions"
BUSTIME_VEHICLES_URL = "http://www.ctabustracker.com/bustime/api/v2/getvehicles"
GTFS_TRIP_UPDATES_URL = "https://transitdata.transitchicago.com/GtfsRealtime/TripUpdates.pb"
GTFS_VEHICLE_POSITIONS_URL = "https://transitdata.transitchicago.com/GtfsRealtime/VehiclePositions.pb"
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
    lat: float | None = None
    lon: float | None = None
    gps_timestamp: int | None = None
    gps_state: str = ""  # "active" (on predicted trip), "pre_trip" (northbound/layover), or ""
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
            yield field_num, 5, (pos, pos + 4)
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
    max_origin_minutes: int = 60,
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

            # TripDescriptor: 1=trip_id, 4=schedule_relationship, 5=route_id, 7=modified_trip
            route_id = ""
            trip_id = ""
            mod_trip_id = ""
            trip_sched_rel = 0
            for trf, trw, trv in _iter_pb_fields(pb_bytes, *trip_span):
                if trf == 1 and trw == 2:
                    trip_id = pb_bytes[trv[0] : trv[1]].decode("utf-8", "replace").strip()
                elif trf == 4 and trw == 0:
                    trip_sched_rel = trv
                elif trf == 5 and trw == 2:
                    route_id = pb_bytes[trv[0] : trv[1]].decode("utf-8", "replace")
                elif trf == 7 and trw == 2:
                    for mf, mw, mv in _iter_pb_fields(pb_bytes, *trv):
                        if mf == 2 and mw == 2:
                            mod_trip_id = pb_bytes[mv[0] : mv[1]].decode("utf-8", "replace").strip()

            if route_id.strip().upper() != target_route:
                continue
            if trip_sched_rel in _TRIP_CANCELED_OR_DELETED:
                continue

            vehicle_id = ""
            if vehicle_span is not None:
                for vf, vw, vv in _iter_pb_fields(pb_bytes, *vehicle_span):
                    if vf == 1 and vw == 2:
                        vehicle_id = pb_bytes[vv[0] : vv[1]].decode("utf-8", "replace").strip()

            # CTA emits unassigned static detour templates (modified_trip only, no vehicle_id or trip_id)
            # hours in advance; skip those unlinked placeholders so only real/active trips appear.
            if not vehicle_id and not trip_id and mod_trip_id:
                continue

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

            uid = vehicle_id or trip_id or mod_trip_id or entity_id
            max_origin_sec = max(60, int(max_origin_minutes) * 60)
            if origin_epoch is not None and -30 <= (origin_epoch - ref_ts) <= max_origin_sec:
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


def parse_gtfs_vehicle_positions(
    pb_bytes: bytes,
    route: str,
) -> tuple[
    dict[str, tuple[float, float, int | None, str, float | None]],
    dict[str, tuple[float, float, int | None, str, float | None]],
]:
    """Parse GTFS-Realtime ``VehiclePositions.pb`` into ``(by_vehicle_id, by_trip_id)`` GPS maps.

    Each entry is ``(lat, lon, timestamp, vp_trip_id, bearing)`` so callers can verify
    a vehicle is actually running the predicted trip rather than an opposite-direction run.
    """
    target_route = str(route).strip()
    by_vid: dict[str, tuple[float, float, int | None, str, float | None]] = {}
    by_trip: dict[str, tuple[float, float, int | None, str, float | None]] = {}

    for fn, wt, val in _iter_pb_fields(pb_bytes):
        if fn != 2 or wt != 2:
            continue
        for efn, ewt, eval_ in _iter_pb_fields(pb_bytes, *val):
            if efn != 4 or ewt != 2:  # FeedEntity.vehicle
                continue
            route_id = ""
            trip_id = ""
            vehicle_id = ""
            lat = None
            lon = None
            bearing = None
            v_ts = None

            for vfn, vwt, vval in _iter_pb_fields(pb_bytes, *eval_):
                if vfn == 1 and vwt == 2:  # TripDescriptor
                    for tfn, twt, tval in _iter_pb_fields(pb_bytes, *vval):
                        if tfn == 1 and twt == 2:
                            trip_id = pb_bytes[tval[0] : tval[1]].decode("utf-8", "replace").strip()
                        elif tfn == 5 and twt == 2:
                            route_id = pb_bytes[tval[0] : tval[1]].decode("utf-8", "replace").strip()
                elif vfn == 8 and vwt == 2:  # VehicleDescriptor
                    for dfn, dwt, dval in _iter_pb_fields(pb_bytes, *vval):
                        if dfn == 1 and dwt == 2:
                            vehicle_id = pb_bytes[dval[0] : dval[1]].decode("utf-8", "replace").strip()
                elif vfn == 2 and vwt == 2:  # Position
                    for pfn, pwt, pval in _iter_pb_fields(pb_bytes, *vval):
                        if pfn == 1 and pwt == 5:
                            lat = struct.unpack_from("<f", pb_bytes, pval[0])[0]
                        elif pfn == 2 and pwt == 5:
                            lon = struct.unpack_from("<f", pb_bytes, pval[0])[0]
                        elif pfn == 3 and pwt == 5:
                            bearing = float(struct.unpack_from("<f", pb_bytes, pval[0])[0])
                elif vfn == 5 and vwt == 0:  # timestamp
                    v_ts = vval

            if route_id and route_id != target_route:
                continue
            if lat is None or lon is None:
                continue
            entry = (float(lat), float(lon), v_ts, trip_id, bearing)
            if vehicle_id:
                by_vid[vehicle_id] = entry
            if trip_id:
                by_trip[trip_id] = entry

    return by_vid, by_trip


def parse_bustime_vehicles(data: dict) -> dict[str, tuple[float, float, int | None, str, float | None]]:
    """Parse CTA BusTime v2 ``getvehicles`` JSON into ``{vid: (lat, lon, None, tatripid, hdg)}``."""
    resp = data.get("bustime-response") if isinstance(data, dict) else None
    if not isinstance(resp, dict):
        return {}
    raw_vehs = resp.get("vehicle", [])
    if isinstance(raw_vehs, dict):
        raw_vehs = [raw_vehs]
    by_vid: dict[str, tuple[float, float, int | None, str, float | None]] = {}
    for v in raw_vehs:
        if not isinstance(v, dict):
            continue
        vid = str(v.get("vid") or "").strip()
        if not vid:
            continue
        try:
            lat = float(v["lat"])
            lon = float(v["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        tatripid = str(v.get("tatripid") or "").strip()
        try:
            hdg = float(v["hdg"]) if v.get("hdg") not in (None, "") else None
        except (TypeError, ValueError):
            hdg = None
        by_vid[vid] = (lat, lon, None, tatripid, hdg)
    return by_vid


def _trip_ids_match(pred_trip_id: str, veh_trip_id: str) -> bool:
    """Return True if a TripUpdate trip_id matches a VehiclePosition trip_id.

    CTA GTFS-Realtime prefixes VehiclePosition trip_ids with a 6-digit block/schedule
    prefix (e.g. TripUpdate ``9368070`` vs VehiclePosition ``6820009368070``).
    """
    a = (pred_trip_id or "").strip()
    b = (veh_trip_id or "").strip()
    if not a or not b:
        return True
    if a == b:
        return True
    if len(a) >= 5 and b.endswith(a):
        return True
    if len(b) >= 5 and a.endswith(b):
        return True
    return False


def _attach_gps(
    preds: list[BusPrediction],
    by_vid: dict[str, tuple[float, float, int | None, str, float | None]],
    by_trip: dict[str, tuple[float, float, int | None, str, float | None]] | None = None,
) -> None:
    """Attach GPS coordinates onto ``BusPrediction`` entries only when the vehicle is on that trip.

    If a vehicle is found in ``VehiclePositions`` on a different trip (e.g. still driving
    northbound or waiting on layover before starting this southbound trip), marks
    ``pred.gps_state = "pre_trip"`` so the corridor display pins it at the top (y=0).
    """
    by_trip = by_trip or {}
    for pred in preds:
        pos = None
        seen_on_other_trip = False
        if pred.vehicle_id and pred.vehicle_id in by_vid:
            cand = by_vid[pred.vehicle_id]
            if _trip_ids_match(pred.trip_id, cand[3]):
                pos = cand
            else:
                seen_on_other_trip = True
        elif pred.uid and pred.uid in by_vid:
            cand = by_vid[pred.uid]
            if _trip_ids_match(pred.trip_id, cand[3]):
                pos = cand
            else:
                seen_on_other_trip = True

        if pos is None and pred.trip_id:
            if pred.trip_id in by_trip:
                pos = by_trip[pred.trip_id]
            elif len(pred.trip_id) >= 5:
                for vp_tid, cand in by_trip.items():
                    if vp_tid.endswith(pred.trip_id):
                        pos = cand
                        break

        if pos is not None:
            pred.lat, pred.lon, pred.gps_timestamp = pos[0], pos[1], pos[2]
            pred.gps_state = "active"
        elif seen_on_other_trip and not pred.past_origin:
            pred.gps_state = "pre_trip"
        else:
            pred.gps_state = ""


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
    """CTA GTFS-Realtime ``TripUpdates.pb`` (+ optional ``VehiclePositions.pb``) provider."""

    name = "gtfs"

    def __init__(
        self,
        api_key: str,
        feed_url: str = GTFS_TRIP_UPDATES_URL,
        vehicles_url: str = GTFS_VEHICLE_POSITIONS_URL,
    ):
        self.api_key = api_key
        self.feed_url = feed_url
        self.vehicles_url = vehicles_url
        self._cache: dict[str, tuple[str | None, str | None, bytes | None]] = {}

    def _fetch_pb_bytes(self, url_base: str, timeout: int = 12, retries: int = 1) -> bytes:
        sep = "&" if "?" in url_base else "?"
        url = f"{url_base}{sep}key={urllib.parse.quote(self.api_key)}"
        last_mod, etag, cached_pb = self._cache.get(url_base, (None, None, None))
        headers = {
            "Accept-Encoding": "gzip",
            "User-Agent": "cta-tracker/1.0",
        }
        if last_mod and cached_pb is not None:
            headers["If-Modified-Since"] = last_mod
        if etag and cached_pb is not None:
            headers["If-None-Match"] = etag

        last_err: Exception | None = None
        for attempt in range(retries + 1):
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read()
                    enc = (resp.headers.get("Content-Encoding") or "").lower()
                    pb_bytes = gzip.decompress(raw) if enc == "gzip" else raw
                    if not pb_bytes:
                        raise ValueError("Empty GTFS-Realtime response body")
                    new_lm = resp.headers.get("Last-Modified") or last_mod
                    new_et = resp.headers.get("ETag") or etag
                    self._cache[url_base] = (new_lm, new_et, pb_bytes)
                    return pb_bytes
            except urllib.error.HTTPError as e:
                if e.code == 304 and cached_pb is not None:
                    return cached_pb
                if e.code in (401, 403):
                    raise RuntimeError(f"CTA GTFS API key rejected (HTTP {e.code})") from e
                last_err = e
                if attempt < retries and (e.code >= 500 or e.code == 429):
                    time.sleep(1.0)
                    continue
                raise
            except Exception as e:
                last_err = e
                if attempt < retries:
                    time.sleep(1.0)
                    continue
                raise
        raise last_err if last_err is not None else RuntimeError("GTFS fetch failed")

    def fetch_predictions(
        self,
        route: str,
        stop_id: str,
        timeout: int = 12,
        now_ts: float | None = None,
        dest_stop_id: str | None = None,
        include_gps: bool = False,
    ) -> list[BusPrediction]:
        pb_bytes = self._fetch_pb_bytes(self.feed_url, timeout=timeout)
        preds = parse_gtfs_trip_updates(
            pb_bytes,
            route=route,
            stop_id=stop_id,
            now_ts=now_ts,
            dest_stop_id=dest_stop_id,
        )
        if include_gps and preds:
            try:
                vp_bytes = self._fetch_pb_bytes(self.vehicles_url, timeout=timeout)
                by_vid, by_trip = parse_gtfs_vehicle_positions(vp_bytes, route=route)
                _attach_gps(preds, by_vid, by_trip)
            except Exception as e:
                print(f"Warning: GTFS VehiclePositions fetch failed (using ETA fallback): {e}")
        return preds


class BusTimeProvider:
    """Legacy CTA Bus Tracker v2 REST JSON provider."""

    name = "bustime"

    def __init__(
        self,
        api_key: str,
        api_url: str = BUSTIME_API_URL,
        vehicles_url: str = BUSTIME_VEHICLES_URL,
    ):
        self.api_key = api_key
        self.api_url = api_url
        self.vehicles_url = vehicles_url

    def _get_json(self, url: str, params: dict, timeout: int) -> dict:
        if requests is not None:
            resp = requests.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        query = urllib.parse.urlencode(params)
        with urllib.request.urlopen(f"{url}?{query}", timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def fetch_predictions(
        self,
        route: str,
        stop_id: str,
        timeout: int = 10,
        now_ts: float | None = None,
        dest_stop_id: str | None = None,
        include_gps: bool = False,
    ) -> list[BusPrediction]:
        stpid_param = f"{stop_id},{dest_stop_id}" if dest_stop_id else stop_id
        params = {
            "key": self.api_key,
            "rt": route,
            "stpid": stpid_param,
            "format": "json",
        }
        data = self._get_json(self.api_url, params, timeout=timeout)
        preds = parse_bustime_predictions(data, origin_stop_id=stop_id, dest_stop_id=dest_stop_id)
        if include_gps and preds:
            try:
                v_data = self._get_json(
                    self.vehicles_url,
                    {"key": self.api_key, "rt": route, "format": "json"},
                    timeout=timeout,
                )
                _attach_gps(preds, parse_bustime_vehicles(v_data))
            except Exception as e:
                print(f"Warning: BusTime getvehicles fetch failed (using ETA fallback): {e}")
        return preds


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
