"""Accommodation for Students adapter.

``accommodationforstudents.com`` is a UK student-letting portal. Its search
endpoint answers with JSON directly::

    GET /search?location=bath&minBedrooms=6&skip=0
    -> {"criteria": ..., "properties": [...], "numberOfResults": 83, ...}

Each property carries coordinates, a structured address, the occupancy (bed
count) and a per-person weekly rent. Results page with ``skip`` (24 at a time);
``numberOfResults`` tells us when we have them all, so the fetch can report
completeness for delisting. Only ``/search-results*`` is disallowed by
robots.txt, which this endpoint does not match.
"""

from __future__ import annotations

import json
import logging
import re

from ..normalize import detect_area, parse_postcode
from ..schemas import RawListing, SearchQuery
from .base import BaseSource, SourceError

log = logging.getLogger(__name__)

_PAYLOAD_RE = re.compile(r'\{\s*"criteria"\s*:')
_PAGE_SIZE = 24


def _extract_payload(text: str) -> dict | None:
    """Parse the search JSON, whether it is the body or embedded in a page."""
    if not text:
        return None
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            return json.loads(stripped)
        except ValueError:
            pass
    match = _PAYLOAD_RE.search(text)
    if not match:
        return None
    start = match.start()
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : index + 1])
                except ValueError:
                    return None
    return None


class AccommodationForStudentsSource(BaseSource):
    name = "afs"
    base_url = "https://www.accommodationforstudents.com"

    @staticmethod
    def _city(query: SearchQuery) -> str:
        return (query.location or "Bath, UK").split(",")[0].strip().lower()

    def search_url(self, query: SearchQuery) -> str:
        return f"{self.base_url}/search?location={self._city(query)}"

    def _params(self, query: SearchQuery, skip: int) -> dict[str, object]:
        params: dict[str, object] = {"location": self._city(query), "limit": _PAGE_SIZE}
        if skip:
            params["skip"] = skip
        if query.min_beds:
            params["minBedrooms"] = query.min_beds
        if query.max_beds:
            params["maxBedrooms"] = query.max_beds
        return params

    def fetch(self, query: SearchQuery) -> list[RawListing]:
        out: list[RawListing] = []
        seen: set[str] = set()
        completed = False
        total: int | None = None
        skip = 0
        max_pages = max(1, self.settings.max_pages_per_source)
        for _ in range(max_pages):
            if self._at_cap(len(out), query):
                break
            text = self.get_text(
                f"{self.base_url}/search", params=self._params(query, skip)
            )
            payload = _extract_payload(text)
            if payload is None:
                raise SourceError("accommodationforstudents: unexpected response body")
            if total is None:
                value = payload.get("numberOfResults")
                total = int(value) if isinstance(value, (int, float)) else None
            props = payload.get("properties") or []
            if not props:
                completed = True
                break
            for prop in props:
                item = self._from_property(prop)
                if item is None or item.source_id in seen:
                    continue
                seen.add(item.source_id)
                out.append(item)
            skip += len(props)
            if total is not None and skip >= total:
                completed = True
                break
        self.fetch_complete = completed
        return self._apply_cap(out, query)

    def _from_property(self, prop: dict) -> RawListing | None:
        pid = str(prop.get("id") or "").strip()
        if not pid:
            return None
        address = prop.get("address") or {}
        occupancy = prop.get("occupancy") or {}
        terms = prop.get("terms") or {}
        coords = prop.get("coordinates") or {}

        beds = occupancy.get("total")
        try:
            beds = int(beds) if beds is not None else None
        except (TypeError, ValueError):
            beds = None

        rent_ppw = (terms.get("rentPpw") or {}).get("value")
        price_pcm = None
        try:
            if rent_ppw and beds:
                price_pcm = int(round(float(rent_ppw) * beds * 52 / 12))
        except (TypeError, ValueError):
            price_pcm = None

        area = str(address.get("area") or "").strip()
        postcode = parse_postcode(str(address.get("postcode") or ""))
        full_address = ", ".join(
            filter(
                None,
                [
                    str(address.get("address1") or "").strip(),
                    str(address.get("address2") or "").strip(),
                    area,
                    postcode,
                ],
            )
        )
        property_type = str(prop.get("propertyType") or "Property").strip().title()
        street = str(address.get("address2") or area or "Bath").strip()
        if beds:
            title = f"{beds} bed {property_type.lower()}, {street}"
        else:
            title = f"{property_type}, {street}"

        bills = terms.get("bills") or []
        bills_included = terms.get("billsIncluded") == "all" or bool(bills)

        contracts = prop.get("contracts") or []
        available = ""
        if contracts and isinstance(contracts[0], dict):
            available = str(contracts[0].get("startDate") or "")[:10]

        images = prop.get("images") or []
        image_url = ""
        if images and isinstance(images[0], dict):
            image_url = str(images[0].get("url") or "")

        sold_out = bool(prop.get("isSoldOut")) or occupancy.get("available") == 0

        url = str(prop.get("url") or "").strip()
        if url.startswith("/"):
            url = self.absolute(url)
        if not url:
            url = f"{self.base_url}/property/{pid}"

        provider = (prop.get("accommodationProvider") or {}).get("name") or ""
        description = " ".join(
            filter(None, ["Accommodation for Students advert", provider, area])
        )

        return RawListing(
            source=self.name,
            source_id=pid,
            url=url,
            title=title,
            price_pcm=price_pcm,
            beds=beds,
            baths=prop.get("numberOfBathrooms"),
            property_type=property_type,
            address=full_address,
            area=area or detect_area(full_address),
            postcode=postcode,
            latitude=coords.get("lat"),
            longitude=coords.get("lon"),
            bills_included=True if bills_included else None,
            available_from=available,
            tenancy_start=available,
            let_agreed=True if sold_out else None,
            description=description,
            image_url=image_url,
            raw=prop,
        )
