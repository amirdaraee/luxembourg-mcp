"""Minimal dual-era MCP server (2026-07-28 stateless and 2025-11-25 handshake) for stdio and HTTP."""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import os
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any, Callable
from urllib.parse import urlsplit

from .http import UpstreamError
from .providers import LuxembourgData
from .status import StatusMonitor

# Dual-era server: "modern" revisions are stateless (per-request `_meta`, no handshake);
# "legacy" revisions use the `initialize` handshake. Both are served on one endpoint.
MODERN_PROTOCOL_VERSIONS = ("2026-07-28",)
LEGACY_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
SUPPORTED_PROTOCOL_VERSIONS = MODERN_PROTOCOL_VERSIONS + LEGACY_PROTOCOL_VERSIONS
PROTOCOL_VERSION = LEGACY_PROTOCOL_VERSIONS[0]  # offered to `initialize` requests for unknown versions
SERVER_INFO = {"name": "luxembourg-mcp", "version": "0.8.3"}
INSTRUCTIONS = "Keyless access to official Luxembourg public data through 44 tools. Results include upstream source URLs."
TOOLS_TTL_MS = 60 * 60 * 1000  # the tool list only changes between releases
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022
META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
# Methods whose Mcp-Name header mirrors a body field (2026-07-28 Streamable HTTP).
_NAMED_METHODS = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
MAX_REQUEST_BYTES = 1024 * 1024
DEFAULT_RATE_LIMIT = 60
DEFAULT_MAX_CONNECTIONS = 32
REQUEST_TIMEOUT_SECONDS = 30
# The stdlib access log escapes these; our log_message override must too.
_LOG_ESCAPES = {code: f"\\x{code:02x}" for code in (*range(0x20), 0x7F)}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _rate_limit_key(client: str) -> str:
    """Bucket IPv6 clients by /64: one subscriber routinely holds a whole /64."""
    try:
        address = ipaddress.ip_address(client)
    except ValueError:
        return client
    if address.version == 4:
        return str(address)
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(ipaddress.ip_network(f"{address}/64", strict=False))


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that drops connections beyond a concurrency cap instead of spawning unbounded threads."""

    def __init__(self, server_address: tuple[str, int], handler: type, max_connections: int):
        self._slots = threading.BoundedSemaphore(max(max_connections, 1))
        super().__init__(server_address, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Clients hanging up mid-request is routine; don't flood stderr with tracebacks.
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)


def _decode_header_value(value: str | None) -> str | None:
    """Decode an Mcp-Name/Mcp-Param value (plain header-safe ASCII or the `=?base64?...?=` sentinel)."""
    if value is None:
        return None
    if value.startswith("=?base64?") and value.endswith("?=") and len(value) >= len("=?base64??="):
        try:
            return base64.b64decode(value[len("=?base64?"):-len("?=")], validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            return None
    if not all(char == "\t" or " " <= char <= "~" for char in value):
        return None
    return value


def _header_mismatch(headers: Any, method: str, params: dict, version: str) -> str | None:
    """Return why the mirrored MCP headers disagree with the body, or None if they match."""
    def shown(value: Any) -> str:
        return repr(value)[:100]

    header_version = headers.get("MCP-Protocol-Version")
    if header_version != version:
        return f"MCP-Protocol-Version header {shown(header_version)} does not match body value {shown(version)}"
    header_method = headers.get("Mcp-Method")
    if header_method != method:
        return f"Mcp-Method header {shown(header_method)} does not match body value {shown(method)}"
    if method in _NAMED_METHODS:
        body_name = params.get(_NAMED_METHODS[method])
        header_name = _decode_header_value(headers.get("Mcp-Name"))
        if header_name is None or header_name != body_name:
            return f"Mcp-Name header {shown(headers.get('Mcp-Name'))} does not match body value {shown(body_name)}"
    return None


def catalog_html() -> bytes:
    return files("luxembourg_mcp").joinpath("static/index.html").read_bytes()


def _origin_is_local(origin: str) -> bool:
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in {"localhost", "127.0.0.1", "::1"}


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict
    function: Callable[..., dict]

    def definition(self) -> dict:
        return {"name": self.name, "description": self.description, "inputSchema": self.schema}


def _object_schema(properties: dict, required: list[str] | None = None) -> dict:
    value = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        value["required"] = required
    return value


def _json_type_matches(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def validate_schema(value: Any, schema: dict, path: str = "arguments") -> None:
    expected = schema.get("type")
    if expected and not _json_type_matches(value, expected):
        raise ValueError(f"{path} must be {expected}")
    if "enum" in schema and value not in schema["enum"]:
        choices = ", ".join(str(item) for item in schema["enum"])
        raise ValueError(f"{path} must be one of: {choices}")
    if expected == "object":
        properties = schema.get("properties", {})
        missing = [name for name in schema.get("required", []) if name not in value]
        if missing:
            raise ValueError(f"{path} is missing required field: {missing[0]}")
        if schema.get("additionalProperties") is False:
            unexpected = [name for name in value if name not in properties]
            if unexpected:
                raise ValueError(f"{path} has unexpected field: {unexpected[0]}")
        for name, item in value.items():
            if name in properties:
                validate_schema(item, properties[name], f"{path}.{name}")
    if expected == "array":
        if len(value) < schema.get("minItems", 0):
            raise ValueError(f"{path} has too few items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ValueError(f"{path} has too many items")
        if "items" in schema:
            for index, item in enumerate(value):
                validate_schema(item, schema["items"], f"{path}[{index}]")
    if expected in {"integer", "number"}:
        if "minimum" in schema and value < schema["minimum"]:
            raise ValueError(f"{path} must be at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValueError(f"{path} must be at most {schema['maximum']}")


class RateLimiter:
    def __init__(self, limit: int, window_seconds: int = 60, max_clients: int = 4096):
        self.limit = max(limit, 0)
        self.window_seconds = window_seconds
        self.max_clients = max_clients
        self._requests: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, client: str, now: float | None = None) -> bool:
        if self.limit == 0:
            return True
        current = time.monotonic() if now is None else now
        cutoff = current - self.window_seconds
        with self._lock:
            bucket = self._requests.get(client)
            if bucket is None:
                if len(self._requests) >= self.max_clients:
                    stale = [name for name, values in self._requests.items() if not values or values[-1] <= cutoff]
                    for name in stale:
                        self._requests.pop(name, None)
                    if len(self._requests) >= self.max_clients:
                        oldest = min(self._requests, key=lambda name: self._requests[name][-1])
                        self._requests.pop(oldest)
                bucket = deque()
                self._requests[client] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.limit:
                return False
            bucket.append(current)
            return True


class McpServer:
    def __init__(self, data: LuxembourgData | None = None):
        source = data or LuxembourgData()
        self._status_http = getattr(source, "http", None)
        self._status_monitor: StatusMonitor | None = None
        self._status_lock = threading.Lock()
        self.tools = {
            tool.name: tool for tool in [
                Tool("search_datasets", "Search Luxembourg's official data.public.lu catalog.", _object_schema({"query": {"type": "string"}, "page": {"type": "integer", "minimum": 1, "default": 1}, "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}}, ["query"]), source.search_datasets),
                Tool("get_dataset", "Get metadata and current download resources for an official dataset.", _object_schema({"dataset_id_or_slug": {"type": "string"}}, ["dataset_id_or_slug"]), source.get_dataset),
                Tool("geocode_address", "Resolve a Luxembourg address to official Geoportail coordinates.", _object_schema({"query": {"type": "string"}}, ["query"]), source.geocode_address),
                Tool("reverse_geocode", "Find the nearest official Luxembourg address to WGS84 coordinates.", _object_schema({"latitude": {"type": "number"}, "longitude": {"type": "number"}}, ["latitude", "longitude"]), source.reverse_geocode),
                Tool("list_geo_collections", "Search official Geoportail OGC feature collections by title, description, or keyword.", _object_schema({"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}}), source.list_geo_collections),
                Tool("get_geo_features", "Fetch GeoJSON features from an official Geoportail OGC collection.", _object_schema({"collection_id": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10}, "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4, "description": "WGS84 [west, south, east, north]"}}, ["collection_id"]), source.get_geo_features),
                Tool("get_weather_alerts", "Get current official MeteoLux weather warnings published on data.public.lu.", _object_schema({"language": {"type": "string", "enum": ["en", "fr", "de", "lu"], "default": "en"}}), source.get_weather_alerts),
                Tool("search_legislation", "Search official Luxembourg legislation and consolidated laws through Legilux.", _object_schema({"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}}, ["query"]), source.search_legislation),
                Tool("search_statistics", "Search STATEC LUSTAT statistical dataflows by topic or title.", _object_schema({"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}}, ["query"]), source.search_statistics),
                Tool("get_statistics", "Retrieve recent observations from a STATEC LUSTAT SDMX dataflow.", _object_schema({"dataflow_id": {"type": "string", "description": "Dataflow id exactly as returned by search_statistics, such as DF_D7100 or DSD_TIC_IA@DF_D8462"}, "key": {"type": "string", "default": "all", "description": "SDMX dimension key or all"}, "last_n_observations": {"type": "integer", "minimum": 1, "maximum": 100, "default": 5}, "max_rows": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 500}}, ["dataflow_id"]), source.get_statistics),
                Tool("get_city_parking", "Get current Ville de Luxembourg car-park capacity and free spaces.", _object_schema({"query": {"type": "string"}, "available_only": {"type": "boolean", "default": False}}), source.get_city_parking),
                Tool("list_cfl_parking", "List official CFL Park and Ride facilities.", _object_schema({}), source.list_cfl_parking),
                Tool("get_cfl_parking", "Get live occupancy and details for a CFL Park and Ride facility.", _object_schema({"parking_id": {"type": "string"}}, ["parking_id"]), source.get_cfl_parking),
                Tool("get_traffic", "Get live CITA motorway speed, occupancy, and flow measurements.", _object_schema({"road": {"type": "string", "enum": ["a3", "a4", "a6", "a7", "a13", "b40"], "default": "a6"}}), source.get_traffic),
                Tool("get_water_levels", "Get the latest official measured water level at Luxembourg stations.", _object_schema({"station": {"type": "string", "description": "Optional station-name filter"}}), source.get_water_levels),
                Tool("get_air_quality", "Get the latest national telemetric air-quality measurements by station.", _object_schema({"city": {"type": "string", "description": "Optional city-name filter"}}), source.get_air_quality),
                Tool("search_chamber_bodies", "Search official Chamber committees, delegations, bodies, memberships, and roles.", _object_schema({"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}}, ["query"]), source.search_chamber_bodies),
                Tool("get_accessibility_figures", "Get national Digital Accessibility Observatory key figures.", _object_schema({}), source.get_accessibility_figures),
                Tool("get_accessibility_audits", "Get the latest public-sector digital accessibility audits.", _object_schema({"limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10}}), source.get_accessibility_audits),
                Tool("search_transit_stops", "Search official nationwide public-transport stops from the current ATP GTFS feed.", _object_schema({"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}}, ["query"]), source.search_transit_stops),
                Tool("get_city_mobility", "Get Ville de Luxembourg mobility locations as GeoJSON features.", _object_schema({"category": {"type": "string", "enum": ["park_and_bike", "park_and_ride", "covered_parking", "surface_parking", "accessible_parking", "bike_rentals"]}}, ["category"]), source.get_city_mobility),
                Tool("get_weather_observations", "Get live MeteoLux weather observations at Luxembourg-Airport: temperature, wind, pressure, humidity, visibility.", _object_schema({}), source.get_weather_observations),
                Tool("get_public_holidays", "List Luxembourg legal public holidays in four languages, optionally for one year.", _object_schema({"year": {"type": "integer", "minimum": 2020, "maximum": 2100}}), source.get_public_holidays),
                Tool("search_parliamentary_questions", "Search Chamber of Deputies parliamentary questions by keyword, newest first.", _object_schema({"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}}, ["query"]), source.search_parliamentary_questions),
                Tool("get_housing_prices", "Get advertised housing sale prices by commune from the official Observatoire de l'Habitat.", _object_schema({"property_type": {"type": "string", "enum": ["apartment", "house"], "default": "apartment"}, "commune": {"type": "string", "description": "Optional commune-name filter"}, "year": {"type": "string", "description": "Four-digit year such as 2025; defaults to the latest"}}), source.get_housing_prices),
                Tool("get_election_results", "Get machine-readable 2023 legislative election results, national and per circonscription.", _object_schema({}), source.get_election_results),
                Tool("get_ev_charging", "Get Chargy public EV charging stations with live connector availability.", _object_schema({"query": {"type": "string", "description": "Optional name or address filter"}, "available_only": {"type": "boolean", "default": False}}), source.get_ev_charging),
                Tool("get_waste_collections", "Get upcoming municipal waste-collection dates for a Luxembourg commune.", _object_schema({"commune": {"type": "string"}, "street": {"type": "string", "description": "Optional street-name filter; commune-wide rows always match"}, "waste_type": {"type": "string", "description": "Optional collection-type filter such as verre, papier, biodechets"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}}, ["commune"]), source.get_waste_collections),
                Tool("get_weather_forecast", "Get the official MeteoLux forecast for a place in Luxembourg: current conditions, 24 hours, 5 days, UV index, sunrise and sunset.", _object_schema({"latitude": {"type": "number", "default": 49.6116}, "longitude": {"type": "number", "default": 6.1319}, "language": {"type": "string", "enum": ["en", "fr", "de", "lb"], "default": "en"}}), source.get_weather_forecast),
                Tool("get_fuel_prices", "Get official monthly Luxembourg prices for petrol, diesel, hydrogen, LPG, home electricity and public EV charging.", _object_schema({"months": {"type": "integer", "minimum": 1, "maximum": 24, "default": 6}}), source.get_fuel_prices),
                Tool("get_public_alerts", "Get recent LU-Alert public warnings: floods, storms, food recalls and other national alerts.", _object_schema({"limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3}, "active_only": {"type": "boolean", "default": True}, "language": {"type": "string", "enum": ["en", "fr", "de", "lb"], "default": "en"}}), source.get_public_alerts),
                Tool("get_commune_leaders", "Get the current mayor and aldermen of Luxembourg communes.", _object_schema({"commune": {"type": "string", "description": "Optional commune-name filter"}}), source.get_commune_leaders),
                Tool("get_commune_population", "Get official resident population by commune, split by adults, minors and sex.", _object_schema({"commune": {"type": "string", "description": "Optional commune-name filter"}}), source.get_commune_population),
                Tool("get_pharmacies_on_duty", "Get the pharmacies on duty in Luxembourg for a date, with address and phone number.", _object_schema({"date": {"type": "string", "description": "YYYY-MM-DD within the published window; defaults to today"}, "locality": {"type": "string", "description": "Optional locality or address filter"}}), source.get_pharmacies_on_duty),
                Tool("get_electricity_prices", "Get Luxembourg day-ahead wholesale electricity prices per quarter hour, with the cheapest and most expensive slots.", _object_schema({}), source.get_electricity_prices),
                Tool("get_carsharing", "Find currently available CFL FLEX carsharing vehicles by station, town or fuel type.", _object_schema({"query": {"type": "string", "description": "Optional station, town, address or model filter"}, "fuel_type": {"type": "string", "description": "Optional fuel filter such as electric or diesel"}}), source.get_carsharing),
                Tool("get_bike_sharing", "Get live Vel'OK bike-sharing availability at stations in southern Luxembourg.", _object_schema({"query": {"type": "string", "description": "Optional station, locality or commune filter"}, "available_only": {"type": "boolean", "default": False}}), source.get_bike_sharing),
                Tool("search_tenders", "Search calls for tender from Luxembourg public buyers (via TED, the EU Official Journal) with deadlines, buyers and CPV codes.", _object_schema({"query": {"type": "string", "description": "Optional full-text filter"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}, "open_only": {"type": "boolean", "default": True}}), source.search_tenders),
                Tool("get_plenary_votes", "Get Chamber of Deputies plenary votes, newest first, with yes/no/abstain tallies per party and optionally how one deputy voted.", _object_schema({"query": {"type": "string", "description": "Optional subject filter such as a bill number (PL 8727) or keyword"}, "deputy": {"type": "string", "description": "Optional deputy-name filter; adds that deputy's vote"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}}), source.get_plenary_votes),
                Tool("get_deputies", "List the current members of the Chamber of Deputies with party, constituency, start of mandate and official email.", _object_schema({"query": {"type": "string", "description": "Optional name, party or constituency filter"}}), source.get_deputies),
                Tool("lookup_luxembourgish", "Look up a word in the official Luxembourgish dictionary (LOD): translations into German, French, English and Portuguese, pronunciation, forms and examples.", _object_schema({"word": {"type": "string"}, "language": {"type": "string", "enum": ["lb", "de", "fr", "en", "pt", "nl"], "default": "lb", "description": "Language of the word being looked up"}, "limit": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2}}, ["word"]), source.lookup_luxembourgish),
                Tool("get_traffic_events", "Get live roadworks, lane closures, incidents and equipment faults on Luxembourg motorways from CITA.", _object_schema({"road": {"type": "string", "description": "Optional road filter such as A4 or B40"}}), source.get_traffic_events),
                Tool("get_electricity_grid", "Get Luxembourg's latest daily electricity load, generation by production type and cross-border flows (ENTSO-E actuals).", _object_schema({"include_series": {"type": "boolean", "default": False, "description": "Also return the 15-minute load and generation series"}}), source.get_electricity_grid),
                Tool("get_unemployment", "Get monthly ADEM figures: registered resident jobseekers by sex and job vacancies, nationally or for one commune.", _object_schema({"months": {"type": "integer", "minimum": 1, "maximum": 120, "default": 12}, "commune": {"type": "string", "description": "Optional commune name for local jobseeker counts"}}), source.get_unemployment),
            ]
        }

    def status(self) -> dict:
        """Upstream health for the catalogue's status lights (GET /status)."""
        with self._status_lock:
            if self._status_monitor is None:
                self._status_monitor = StatusMonitor(self._status_http)
        return self._status_monitor.snapshot()

    @staticmethod
    def _result(request_id: Any, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _error(request_id: Any, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    def _unsupported_version(self, request_id: Any, requested: str) -> dict:
        response = self._error(request_id, UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version")
        response["error"]["data"] = {"supported": list(SUPPORTED_PROTOCOL_VERSIONS), "requested": requested}
        return response

    def handle(self, request: Any) -> dict | None:
        """Transport-agnostic entry point (stdio, tests): the JSON-RPC response, or None for notifications."""
        return self.dispatch(request)[1]

    def dispatch(self, request: Any, headers: Any = None) -> tuple[int, dict | None]:
        """Serve one JSON-RPC message; returns (HTTP status, response body or None).

        `headers` is the HTTP request's case-insensitive header mapping, or None on stdio,
        where the MCP header rules do not apply.
        """
        if not isinstance(request, dict):
            return 200, self._error(None, -32600, "Invalid Request: expected a JSON object")
        request_id = request.get("id")
        if request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            return 200, self._error(request_id, -32600, "Invalid Request")
        if "id" in request and (
            isinstance(request_id, bool) or not isinstance(request_id, (str, int, float, type(None)))
        ):
            return 200, self._error(None, -32600, "Invalid Request: invalid id")
        params = request.get("params", {})
        if not isinstance(params, dict):
            return 200, self._error(request_id, -32602, "Invalid params: expected an object")
        request_meta = params.get("_meta")
        if isinstance(request_meta, dict) and META_PROTOCOL_VERSION in request_meta:
            return self._dispatch_modern(request, params, request_meta, headers)
        if headers is not None:
            # Legacy requests: clients before 2025-06-18 sent no version header.
            version = headers.get("MCP-Protocol-Version") or "2025-03-26"
            if version in MODERN_PROTOCOL_VERSIONS:
                return 400, self._error(request_id, -32602, f"Invalid params: _meta is missing {META_PROTOCOL_VERSION}")
            if version not in LEGACY_PROTOCOL_VERSIONS:
                return 400, self._unsupported_version(request_id, version)
        response = self._dispatch_legacy(request, params)
        return (202, None) if response is None else (200, response)

    def _dispatch_modern(self, request: dict, params: dict, request_meta: dict, headers: Any) -> tuple[int, dict | None]:
        request_id = request.get("id")
        method = request["method"]
        version = request_meta.get(META_PROTOCOL_VERSION)
        if not isinstance(version, str) or not isinstance(request_meta.get(META_CLIENT_CAPABILITIES), dict):
            return 400, self._error(
                request_id, -32602, f"Invalid params: _meta requires {META_PROTOCOL_VERSION} (string) and {META_CLIENT_CAPABILITIES} (object)"
            )
        if "id" not in request:
            return 202, None
        if headers is not None:
            mismatch = _header_mismatch(headers, method, params, version)
            if mismatch:
                return 400, self._error(request_id, HEADER_MISMATCH, f"Header mismatch: {mismatch}")
        if version not in MODERN_PROTOCOL_VERSIONS:
            return 400, self._unsupported_version(request_id, version)
        server_meta = {META_SERVER_INFO: SERVER_INFO}
        if method == "server/discover":
            return 200, self._result(request_id, {
                "resultType": "complete",
                "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
                "capabilities": {"tools": {"listChanged": False}},
                "instructions": INSTRUCTIONS,
                "_meta": server_meta,
                "ttlMs": TOOLS_TTL_MS,
                "cacheScope": "public",
            })
        if method == "tools/list":
            return 200, self._result(request_id, {
                "resultType": "complete",
                "tools": [tool.definition() for tool in self.tools.values()],
                "_meta": server_meta,
                "ttlMs": TOOLS_TTL_MS,
                "cacheScope": "public",
            })
        if method == "tools/call":
            response = self._call_tool(request_id, params, version)
            if "result" in response:
                response["result"] = {"resultType": "complete", **response["result"], "_meta": server_meta}
            return 200, response
        return 404, self._error(request_id, -32601, f"Method not found: {method}")

    def _dispatch_legacy(self, request: dict, params: dict) -> dict | None:
        request_id = request.get("id")
        if "id" not in request:
            return None
        method = request.get("method")
        if method == "initialize":
            requested_version = params.get("protocolVersion")
            if not isinstance(requested_version, str):
                return self._error(request_id, -32602, "Invalid params: protocolVersion is required")
            negotiated_version = requested_version if requested_version in LEGACY_PROTOCOL_VERSIONS else PROTOCOL_VERSION
            return self._result(request_id, {
                "protocolVersion": negotiated_version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS,
            })
        if method == "ping":
            return self._result(request_id, {})
        if method == "tools/list":
            return self._result(request_id, {"tools": [tool.definition() for tool in self.tools.values()]})
        if method == "tools/call":
            return self._call_tool(request_id, params, "legacy")
        return self._error(request_id, -32601, f"Method not found: {method}")

    def _call_tool(self, request_id: Any, params: dict, protocol: str) -> dict:
        name = params.get("name")
        tool = self.tools.get(name) if isinstance(name, str) else None
        if tool is None:
            return self._error(request_id, -32602, f"Unknown tool: {params.get('name')}")
        try:
            arguments = params.get("arguments", {})
            validate_schema(arguments, tool.schema)
            value = tool.function(**arguments)
            print(f"tool={tool.name} status=ok protocol={protocol}", file=sys.stderr, flush=True)
            return self._result(request_id, {
                "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False, indent=2)}],
                "structuredContent": value,
                "isError": False,
            })
        except (TypeError, ValueError) as exc:
            message = f"Invalid arguments: {exc}"
        except UpstreamError as exc:
            message = str(exc)
        except Exception as exc:
            message = f"Tool failed: {exc}"
        print(f"tool={tool.name} status=error protocol={protocol}", file=sys.stderr, flush=True)
        return self._result(request_id, {"content": [{"type": "text", "text": message}], "isError": True})

    def run_stdio(self) -> None:
        for line in sys.stdin:
            try:
                request = json.loads(line)
            except (ValueError, RecursionError):
                response = self._error(None, -32700, "Parse error")
            else:
                try:
                    response = self.handle(request)
                except Exception:
                    response = self._error(None, -32603, "Internal error")
            if response is not None:
                sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                sys.stdout.flush()

    def create_http_server(self, host: str, port: int) -> ThreadingHTTPServer:
        mcp = self
        limiter = RateLimiter(_env_int("LUXEMBOURG_MCP_RATE_LIMIT", DEFAULT_RATE_LIMIT))
        max_connections = _env_int("LUXEMBOURG_MCP_MAX_CONNECTIONS", DEFAULT_MAX_CONNECTIONS)
        allowed_origins = frozenset(
            item.strip() for item in os.environ.get("LUXEMBOURG_MCP_ALLOWED_ORIGINS", "").split(",") if item.strip()
        )
        # Only honor a client-IP header when explicitly configured (i.e. behind a trusted proxy);
        # otherwise clients could spoof it to escape the rate limit.
        client_ip_header = os.environ.get("LUXEMBOURG_MCP_CLIENT_IP_HEADER") or None

        class Handler(BaseHTTPRequestHandler):
            # Socket read/write timeout: stops idle or trickling clients from pinning a connection slot.
            timeout = REQUEST_TIMEOUT_SECONDS

            def _origin_allowed(self, origin: str) -> bool:
                return _origin_is_local(origin) or origin in allowed_origins or "*" in allowed_origins

            def _cors_headers(self) -> dict[str, str]:
                origin = self.headers.get("Origin")
                if origin and self._origin_allowed(origin):
                    return {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
                return {}

            def do_OPTIONS(self) -> None:
                self.send_response(204)
                for name, value in self._cors_headers().items():
                    self.send_header(name, value)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, MCP-Protocol-Version, Mcp-Method, Mcp-Name, Mcp-Session-Id")
                self.send_header("Access-Control-Max-Age", "86400")
                self.end_headers()

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path == "/":
                    self._send_html(200, catalog_html())
                elif path == "/health":
                    self._send(200, {"status": "ok", "server": "luxembourg-mcp"})
                elif path == "/status":
                    # Public, read-only and cached server-side, so any page (luxembourg-mcp.com) may read it.
                    headers = {"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=60"}
                    try:
                        self._send(200, mcp.status(), headers)
                    except Exception:
                        self._send(503, {"error": "Status is temporarily unavailable"}, headers)
                else:
                    self._send(405, {"error": "This stateless server does not offer an SSE stream"}, {"Allow": "POST"})

            def do_POST(self) -> None:
                if self.path.rstrip("/") != "/mcp":
                    self._send(404, {"error": "Not found"})
                    return
                origin = self.headers.get("Origin")
                if origin and not self._origin_allowed(origin):
                    self._send(403, {"error": "Origin is not allowed by this server"})
                    return
                client = (client_ip_header and self.headers.get(client_ip_header)) or self.client_address[0]
                if not limiter.allow(_rate_limit_key(client)):
                    self._send(429, {"error": "Rate limit exceeded"}, {"Retry-After": "60"})
                    return
                raw_length = self.headers.get("Content-Length")
                if raw_length is None:
                    self._send(411, {"error": "Content-Length is required"})
                    return
                try:
                    length = int(raw_length)
                    if length < 0:
                        raise ValueError
                except ValueError:
                    self._send(400, {"error": "Invalid Content-Length"})
                    return
                if length > MAX_REQUEST_BYTES:
                    self.close_connection = True
                    self._send(413, {"error": f"Request body exceeds {MAX_REQUEST_BYTES} bytes"}, {"Connection": "close"})
                    return
                try:
                    request = json.loads(self.rfile.read(length))
                except (ValueError, RecursionError):
                    response = mcp._error(None, -32700, "Parse error")
                    self._send(400, response)
                    return
                status, response = mcp.dispatch(request, self.headers)
                if response is None:
                    self.send_response(status)
                    self.end_headers()
                else:
                    self._send(status, response)

            def do_DELETE(self) -> None:
                # 2026-07-28 has no sessions to terminate; legacy clients may still send DELETE.
                self._send(405, {"error": "This stateless server has no sessions"}, {"Allow": "GET, POST, OPTIONS"})

            def do_HEAD(self) -> None:
                path = self.path.split("?", 1)[0]
                self.send_response(200 if path in ("/", "/health", "/status") else 405)
                if path not in ("/", "/health", "/status"):
                    self.send_header("Allow", "GET, POST, OPTIONS")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _send(self, status: int, body: dict, headers: dict[str, str] | None = None) -> None:
                encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                for name, value in {**self._cors_headers(), **(headers or {})}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(encoded)

            def _send_html(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=300")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: Any) -> None:
                sys.stderr.write(f"{self.address_string()} - {(fmt % args).translate(_LOG_ESCAPES)}\n")

        return _BoundedThreadingHTTPServer((host, port), Handler, max_connections)

    def run_http(self, host: str, port: int) -> None:
        server = self.create_http_server(host, port)
        print(f"luxembourg-mcp listening on http://{host}:{port}/mcp", file=sys.stderr)
        server.serve_forever()
