"""StudentPad adapter (``*.studentpad.co.uk``).

StudentPad ("pad-group") powers many official university accommodation sites,
including the University of Bath's `bathstudentpad.co.uk`. It is an
ASP.NET/WebForms application whose search is **not** a plain URL:

1. The search page builds an XML ``oLocal`` packet (a ``<collection>`` per
   filter group) and posts it to ``Webservices/wsProperty.asmx/searchProperties``.
   That webservice stores the criteria in the ASP.NET session and answers
   ``<status>OKAY</status><value>…/SearchResults/1</value>``.
2. The results page is rendered server-side (10 cards per page). Further pages
   are fetched from ``/propertyLisings/{pfs}/{page}/{requestId}/{auth}`` and
   return card fragments, ``complete`` (no more) or ``error``.

This adapter performs that flow against ``HF_STUDENTPAD_URL`` (default: the Bath
site) and maps each ``PropertyListingPanel`` card to a
:class:`~house_finder.schemas.RawListing`.

Prices on the card are usually quoted **per room** (``Per room per month`` /
``Per room per week``) or **per person**; the whole-property monthly figure is
derived here and the pipeline re-checks it. ``data-georef``/``data-coords``
give coordinates, and the ``inc*`` classes on the card flag bills-inclusive
adverts.

Some StudentPad sites only return listings to a signed-in student session — the
Bath site, for example, says *"The search results are restricted to university
students only"*. Two ways in:

* ``HF_STUDENTPAD_EMAIL`` + ``HF_STUDENTPAD_PASSWORD`` — sign in through
  ``wsAccount.Login`` on each sync (the auth cookie lands on the same ASP.NET
  session as the search); or
* ``HF_STUDENTPAD_COOKIE`` — paste a ``Cookie`` header copied from a
  signed-in browser, when you would rather not store a password.

Without either, the search simply returns no listings.
"""

from __future__ import annotations

import html as html_lib
import logging
import random
import re
import string

import httpx

from ..normalize import (
    detect_area,
    detect_furnished,
    parse_postcode,
    parse_price,
)
from ..schemas import RawListing, SearchQuery
from .base import BaseSource, SourceError

log = logging.getLogger(__name__)

#: Opening tag of a single result card. The server renders the id as
#: ``ctl00_ContentPlaceHolder1_…_PropertyListingPanel`` on a results page and
#: ``ctl00_PropertyListingPanel`` inside a paging fragment, so match both.
_CARD_RE = re.compile(r'<div id="[^"]*PropertyListingPanel"[^>]*>', re.IGNORECASE)
_ATTR_RE = re.compile(r'data-([a-z0-9]+)="([^"]*)"', re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ROOMS_RE = re.compile(r"(\d+)\s*Rooms?", re.IGNORECASE)
_COORDS_RE = re.compile(r'data-coords="(-?[\d.]+),\s*(-?[\d.]+)"')
_SKIP_TRANSLATE_RE = re.compile(r'class="[^"]*skiptranslate[^"]*"[^>]*>(.*?)</', re.DOTALL)
_INCLUDES_CLASS_RE = re.compile(r"\binc[A-Z][A-Za-z]*\b")
_LOGIN_GATE_RE = re.compile(r"restricted to university students only", re.IGNORECASE)
_EMPTY_RE = re.compile(r"no properties matching your criteria", re.IGNORECASE)

_AUTH_CHARS = string.ascii_letters + string.digits


def _random_token(length: int = 12) -> str:
    """A random token in the shape the site's ``makeid`` produces."""
    return "".join(random.choice(_AUTH_CHARS) for _ in range(length))


def _strip_tags(text: str) -> str:
    return _WS_RE.sub(" ", html_lib.unescape(_TAG_RE.sub(" ", text or ""))).strip()


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("'", "&apos;")
        .replace('"', "&quot;")
    )


def _class_text(segment: str, cls: str) -> str:
    """Text of the first element whose class list contains ``cls``."""
    pattern = (
        r'class="[^"]*(?<![A-Za-z0-9_-])'
        + re.escape(cls)
        + r'(?![A-Za-z0-9_-])[^"]*"[^>]*>(.*?)</'
    )
    m = re.search(pattern, segment, re.DOTALL)
    return _strip_tags(m.group(1)) if m else ""


class StudentPadSource(BaseSource):
    name = "studentpad"
    base_url = "https://www.bathstudentpad.co.uk"

    def __init__(self) -> None:
        super().__init__()
        self.base_url = (self.settings.studentpad_url or self.base_url).rstrip("/")
        self._client_obj: httpx.Client | None = None
        self._session_ready = False

    # ---- human-facing ------------------------------------------------
    def search_url(self, query: SearchQuery) -> str:
        return f"{self.base_url}/Accommodation"

    # ---- HTTP session -----------------------------------------------
    def _client(self) -> httpx.Client:
        """A single client so the ASP.NET session cookie is reused."""
        if self._client_obj is None:
            headers = self._headers()
            cookie = (self.settings.studentpad_cookie or "").strip()
            if cookie:
                headers["Cookie"] = cookie
            self._client_obj = httpx.Client(
                headers=headers,
                follow_redirects=True,
                timeout=self.settings.request_timeout,
                **self._proxy(),
            )
        return self._client_obj

    def _get(self, url: str) -> str:
        return self._send(url, lambda: self._client().get(url)).text

    def _ensure_session(self) -> None:
        if self._session_ready:
            return
        # The webservice stores the search in the ASP.NET session, so a session
        # cookie must exist before the search is posted.
        try:
            self._get(f"{self.base_url}/Accommodation")
        except SourceError as exc:  # pragma: no cover - network issues
            log.debug("studentpad: could not prime session: %s", exc)
        if not self.settings.studentpad_cookie and self.settings.studentpad_email:
            self._login()
        self._session_ready = True

    def _login(self) -> bool:
        """Sign in with a university account so gated results are returned.

        The Bath site restricts searches to signed-in students. ``wsAccount.Login``
        stores the auth cookie on the same ASP.NET session the search uses.
        """
        email = (self.settings.studentpad_email or "").strip()
        password = self.settings.studentpad_password or ""
        if not email or not password:
            return False
        url = f"{self.base_url}/Webservices/wsAccount.asmx/Login"
        if not self._robots_allows(url):
            return False
        self._throttle()
        try:
            resp = self._client().post(url, json={"email": email, "password": password})
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            self.login_ok = False
            log.warning("studentpad: login request failed: %s", exc)
            return False
        payload = data.get("d") if isinstance(data, dict) else None
        if isinstance(payload, str) and "<status>OKAY</status>" in payload:
            self.login_ok = True
            log.info("studentpad: signed in as %s", email)
            return True
        detail = _strip_tags(payload or "") if isinstance(payload, str) else "no response"
        self.login_ok = False
        log.warning("studentpad: login rejected (%s)", detail[:160])
        return False

    @staticmethod
    def _login_gate(html: str) -> bool:
        """True when the results page is the signed-in-students-only wall."""
        return bool(_LOGIN_GATE_RE.search(html or ""))

    @staticmethod
    def _no_results(html: str) -> bool:
        """True when the site rendered its empty-results page."""
        return bool(_EMPTY_RE.search(html or ""))

    # ---- search packet ----------------------------------------------
    def _sizes(self, query: SearchQuery) -> list[str]:
        """Map a bed range onto the site's fixed property-size checkboxes."""
        min_beds = query.min_beds or 0
        max_beds = query.max_beds or 0
        if not min_beds:
            return []
        sizes = [str(n) for n in range(min_beds, 9) if not max_beds or n <= max_beds]
        if not sizes:
            sizes = [str(min(min_beds, 8))]
        if not max_beds or max_beds >= 8:
            sizes.append("8plus")
        return sizes

    def _packet(self, query: SearchQuery) -> str:
        parts = ["<xml><data>"]
        if query.keywords:
            parts.append(
                f"<search_all_box type='text'>{_xml_escape(query.keywords)}</search_all_box>"
            )
        sizes = self._sizes(query)
        if sizes:
            parts.append("<collection collection_type='property_size'>")
            for size in sizes:
                parts.append(
                    f"<val_property_size_{size} type='checkbox' cid='val_property_size_{size}'"
                    " password_required_id='' override_filter='' restriction=''"
                    f" override_search_field='' val='{size}' feature_id=''>on"
                    f"</val_property_size_{size}>"
                )
            parts.append("</collection>")
        parts.append("</data></xml>")
        return "".join(parts)

    def _post_search(self, packet: str) -> str:
        """POST the packet and return the results URL (``""`` when empty)."""
        url = f"{self.base_url}/Webservices/wsProperty.asmx/searchProperties"
        if not self._robots_allows(url):
            raise SourceError(f"robots.txt disallows fetching {url}")
        self._throttle()
        try:
            resp = self._client().post(
                url,
                json={"xmlPacket": packet},
                headers={
                    "Content-Type": "application/json",
                    "X-Requested-With": "XMLHttpRequest",
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SourceError(f"searchProperties failed: {exc}") from exc
        payload = data.get("d") if isinstance(data, dict) else None
        if not isinstance(payload, str) or "<status>OKAY</status>" not in payload:
            return ""
        m = re.search(r"<value>\s*([^<]+?)\s*</value>", payload)
        return m.group(1).strip() if m else ""

    # ---- fetch -------------------------------------------------------
    def fetch(self, query: SearchQuery) -> list[RawListing]:
        self.fetch_complete = False
        self._ensure_session()
        results_url = self._post_search(self._packet(query))
        if not results_url:
            log.info("studentpad: search returned no results page")
            return []

        html = self._get(results_url)
        listings = self._parse_cards(html)
        if not listings and self._login_gate(html):
            log.warning(
                "studentpad: results are restricted to signed-in students \u2014 set "
                "HF_STUDENTPAD_EMAIL/HF_STUDENTPAD_PASSWORD or HF_STUDENTPAD_COOKIE"
            )
            return []
        if not listings and _EMPTY_RE.search(html):
            # The server rendered its "no properties matching" page; there is
            # nothing to page through, so skip the fragment requests.
            log.info("studentpad: the site returned no matching properties")
            self.fetch_complete = True
            return []
        request_id, pfs = self._paging_tokens(html)

        completed = True
        page = 2
        max_pages = max(1, self.settings.max_pages_per_source)
        while request_id and not self._at_cap(len(listings), query) and page <= max_pages:
            fragment_url = (
                f"{self.base_url}/propertyLisings/{pfs or '0'}/{page}/"
                f"{request_id}/{_random_token()}"
            )
            body = self._get(fragment_url).strip()
            if body == "complete":
                break
            if body in ("error", "") or not body.lstrip().startswith("<"):
                completed = False
                break
            page_cards = self._parse_cards(body)
            if not page_cards:
                completed = False
                break
            listings.extend(page_cards)
            page += 1
        if page > max_pages or self._at_cap(len(listings), query):
            completed = False
        self.fetch_complete = completed

        # De-duplicate on the advert id, preserving order.
        out: list[RawListing] = []
        seen: set[str] = set()
        for item in listings:
            if item.source_id in seen:
                continue
            seen.add(item.source_id)
            out.append(item)
            if self._at_cap(len(out), query):
                break
        return out

    @staticmethod
    def _paging_tokens(html: str) -> tuple[str, str]:
        request_id = ""
        pfs = ""
        m = re.search(r'id="[^"]*hdn_requestId"[^>]*value="([^"]*)"', html)
        if m:
            request_id = m.group(1)
        m = re.search(r'id="[^"]*hdn_pfs"[^>]*value="([^"]*)"', html)
        if m:
            pfs = m.group(1)
        return request_id, pfs

    # ---- parsing -----------------------------------------------------
    def _parse_cards(self, html: str) -> list[RawListing]:
        out: list[RawListing] = []
        marks = list(_CARD_RE.finditer(html))
        for i, m in enumerate(marks):
            start = m.start()
            end = marks[i + 1].start() if i + 1 < len(marks) else min(len(html), start + 12000)
            card = html[start:end]
            try:
                listing = self._from_card(card, m.group(0))
            except Exception:  # pragma: no cover - defensive
                log.debug("studentpad: skipping malformed card", exc_info=True)
                continue
            if listing is not None:
                out.append(listing)
        return out

    def _from_card(self, card: str, root_tag: str) -> RawListing | None:
        attrs = {k.lower(): v for k, v in _ATTR_RE.findall(root_tag)}
        adref = attrs.get("adref", "").strip()
        pid = attrs.get("pid", "").strip()
        if not adref:
            return None

        title = _class_text(card, "skiptranslate")
        price = parse_price(_class_text(card, "price_from_large"))
        unit = _class_text(card, "price_from_range").lower()
        rooms_text = _class_text(card, "rooms")
        available = _class_text(card, "available")
        area_text = _class_text(card, "area")
        prop_type = _class_text(card, "type")
        includes = _class_text(card, "rentIncludes")

        is_private_hall = "private hall" in prop_type.lower()
        if "," in prop_type:
            prop_type = prop_type.split(",")[-1].strip()

        beds = None
        m = _ROOMS_RE.search(rooms_text)
        if m:
            beds = int(m.group(1))
        if is_private_hall:
            # A private-hall advert is a single room; ``N Rooms`` is the size
            # of the whole hall, not the advertised unit.
            beds = 1

        # Normalise the advertised price to a whole-property monthly figure.
        price_pcm = price
        if price is not None:
            if "week" in unit:
                price_pcm = int(price * 52 / 12)
            if "whole property" not in unit and beds:
                price_pcm = price_pcm * beds if price_pcm else price_pcm

        area = detect_area(title)
        if not area and area_text and area_text.upper() != "N/A":
            area = area_text

        latitude = longitude = None
        coords = _COORDS_RE.search(card)
        if coords:
            try:
                longitude = float(coords.group(1))
                latitude = float(coords.group(2))
            except ValueError:  # pragma: no cover - defensive
                latitude = longitude = None

        bills_included = bool(_INCLUDES_CLASS_RE.search(root_tag)) or "rent includes" in (
            includes.lower()
        )

        description = " ".join(
            filter(None, ["StudentPad advert", prop_type, includes, rooms_text, area_text])
        )

        return RawListing(
            source=self.name,
            source_id=adref,
            url=f"{self.base_url}/Advert/{adref}",
            title=title or "StudentPad property",
            price_pcm=price_pcm,
            beds=beds,
            property_type=prop_type or "Student property",
            address=title,
            area=area,
            postcode=parse_postcode(title),
            latitude=latitude,
            longitude=longitude,
            furnished=detect_furnished(description),
            bills_included=bills_included or None,
            available_from=available,
            description=description,
            image_url=(
                f"{self.base_url}/PropertyPhoto/{pid}/0/0/main_{pid}.gif" if pid else ""
            ),
            raw=attrs,
        )
