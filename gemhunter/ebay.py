"""eBay Browse API client: one seller's auctions, and single-item lookups."""

from __future__ import annotations

import base64
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

from . import authguard
from .models import Listing

OAUTH_URL = "https://api.ebay.com/identity/v1/oauth2/token"
BROWSE_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
ITEM_URL = "https://api.ebay.com/buy/browse/v1/item/"
SCOPE = "https://api.ebay.com/oauth/api_scope"
WRISTWATCH_CATEGORY = "31387"


class EbayClient:
    """Real client against the eBay Browse API (active listings only)."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        marketplace: str = "EBAY_US",
        buyer_country: str = "",
        buyer_postal_code: str = "",
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.marketplace = marketplace
        self.buyer_country = (buyer_country or "").upper()
        self.buyer_postal_code = buyer_postal_code or ""
        self._token = ""
        self._token_expiry = 0.0

    def _get_token(self) -> str:
        if self._token and time.time() < self._token_expiry - 60:
            return self._token
        creds = f"{self.client_id}:{self.client_secret}".encode()
        headers = {
            "Authorization": f"Basic {base64.b64encode(creds).decode()}",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        data = {"grant_type": "client_credentials", "scope": SCOPE}
        resp = requests.post(OAUTH_URL, headers=headers, data=data, timeout=30)
        resp.raise_for_status()
        payload = resp.json()
        self._token = payload["access_token"]
        self._token_expiry = time.time() + int(payload.get("expires_in", 7200))
        return self._token

    def _headers(self) -> dict:
        headers = {
            "Authorization": f"Bearer {self._get_token()}",
            "X-EBAY-C-MARKETPLACE-ID": self.marketplace,
        }
        if self.buyer_country and self.buyer_postal_code:
            loc = quote(f"country={self.buyer_country},zip={self.buyer_postal_code}", safe="")
            headers["X-EBAY-C-ENDUSERCTX"] = f"contextualLocation={loc}"
        return headers

    def seller_auctions(self, seller: str, category: str = WRISTWATCH_CATEGORY,
                        max_pages: int = 3) -> list[Listing]:
        """Every active auction one seller is running, soonest-ending first.

        Browse requires a search anchor (q / category_ids / …) even when the
        sellers filter alone defines the result set, so the category rides
        along. Paged because a big consignment house lists in the hundreds.
        """
        headers = self._headers()
        listings: list[Listing] = []
        for page in range(max_pages):
            params = {
                "category_ids": category,
                "filter": "buyingOptions:{AUCTION},sellers:{" + seller + "}",
                "sort": "endingSoonest",
                "limit": 200,
                "offset": page * 200,
            }
            resp = requests.get(BROWSE_URL, headers=headers, params=params, timeout=30)
            resp.raise_for_status()
            payload = resp.json()
            batch = self._parse(payload, f"seller:{seller}")
            listings.extend(batch)
            if len(batch) < 200:
                break
        return listings

    def search_summaries(self, query: str, category: str = WRISTWATCH_CATEGORY,
                         filters: list[str] | None = None, aspect_filter: str = "",
                         max_pages: int = 2) -> list[dict]:
        """Raw itemSummaries for one keyword search, newest first.

        Reference Hunt reads fields `_parse` drops (itemCreationDate,
        conditionId alongside qualifiedPrograms, …), so it gets the payload.
        """
        headers = self._headers()
        out: list[dict] = []
        for page in range(max_pages):
            params = {
                "category_ids": category,
                "sort": "newlyListed",
                "limit": 200,
                "offset": page * 200,
            }
            # Wild Cards follows a maker by Brand aspect alone, with no keyword.
            if query:
                params["q"] = query
            if filters:
                params["filter"] = ",".join(filters)
            if aspect_filter:
                params["aspect_filter"] = aspect_filter
            resp = requests.get(BROWSE_URL, headers=headers, params=params, timeout=30)
            resp.raise_for_status()
            batch = resp.json().get("itemSummaries", []) or []
            out.extend(batch)
            if len(batch) < 200:
                break
        return out

    def count(self, query: str = "", category: str = WRISTWATCH_CATEGORY,
              filters: list[str] | None = None, aspect_filter: str = "") -> int:
        """How many live listings match, without fetching them.

        Wild Cards uses this to measure a maker: the number of listings in
        Wristwatches carrying a given Brand is how well known it is.
        """
        params = {"category_ids": category, "limit": 1}
        if query:
            params["q"] = query
        if filters:
            params["filter"] = ",".join(filters)
        if aspect_filter:
            params["aspect_filter"] = aspect_filter
        resp = requests.get(BROWSE_URL, headers=self._headers(), params=params, timeout=30)
        resp.raise_for_status()
        return int(resp.json().get("total") or 0)

    def aspect_values(self, category: str = WRISTWATCH_CATEGORY,
                      filters: list[str] | None = None,
                      aspect_filter: str = "") -> dict[str, list[tuple[str, int]]]:
        """eBay's own census of a search: {aspect: [(value, live listings)]}.

        One call, no listings fetched. Wild Cards reads the Brand column of it
        to learn who makes manual watches with an exhibition caseback.
        """
        params = {"category_ids": category, "limit": 1,
                  "fieldgroups": "ASPECT_REFINEMENTS"}
        if filters:
            params["filter"] = ",".join(filters)
        if aspect_filter:
            params["aspect_filter"] = aspect_filter
        resp = requests.get(BROWSE_URL, headers=self._headers(), params=params, timeout=30)
        resp.raise_for_status()
        out = {}
        for a in (resp.json().get("refinement") or {}).get("aspectDistributions") or []:
            out[a.get("localizedAspectName", "")] = [
                (v.get("localizedAspectValue", ""), int(v.get("matchCount") or 0))
                for v in a.get("aspectValueDistributions") or []]
        return out

    def get_item(self, item_id: str) -> dict:
        headers = self._headers()
        resp = requests.get(ITEM_URL + item_id, headers=headers, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def get_item_by_legacy_id(self, legacy_id: str) -> dict:
        """Look up by the plain numeric id that appears in an ebay.com/itm/ URL.

        Browse's own item ids look like `v1|123456789|0`; the number a human
        can copy off a listing page is the *legacy* id and needs this endpoint.
        """
        resp = requests.get(
            ITEM_URL + "get_item_by_legacy_id",
            headers=self._headers(),
            params={"legacy_item_id": legacy_id},
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _money_value(money: dict | None) -> float:
        if not isinstance(money, dict):
            return 0.0
        try:
            return float(money.get("value") or money.get("convertedFromValue") or 0)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _parse_time(value: str) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None

    @classmethod
    def _availability(cls, item: dict) -> tuple[bool, str, str]:
        item_end_date = item.get("itemEndDate") or ""
        end = cls._parse_time(item_end_date)
        if end and end <= datetime.now(timezone.utc):
            return False, item_end_date, "ended"
        for availability in item.get("estimatedAvailabilities", []) or []:
            if not isinstance(availability, dict):
                continue
            status = str(availability.get("estimatedAvailabilityStatus") or "").upper()
            if status == "OUT_OF_STOCK":
                return False, item_end_date, "out of stock"
        return True, item_end_date, ""

    @classmethod
    def _shipping_amounts(cls, item: dict) -> tuple[float, bool, float, bool]:
        """Return the cheapest shipping/import option and whether eBay actually provided it."""
        shipping_options = item.get("shippingOptions", []) or []
        if not isinstance(shipping_options, list):
            return 0.0, False, 0.0, False
        pairs = []
        for option in shipping_options:
            if not isinstance(option, dict):
                continue
            shipping_known = isinstance(option.get("shippingCost"), dict)
            import_known = isinstance(option.get("importCharges"), dict)
            ship = cls._money_value(option.get("shippingCost")) if shipping_known else 0.0
            imp = cls._money_value(option.get("importCharges")) if import_known else 0.0
            pairs.append((ship, shipping_known, imp, import_known))
        if not pairs:
            return 0.0, False, 0.0, False
        return min(pairs, key=lambda pair: pair[0] + pair[2])

    @staticmethod
    def _parse(payload: dict, search_name: str) -> list[Listing]:
        listings = []
        for item in payload.get("itemSummaries", []):
            options = item.get("buyingOptions", ["FIXED_PRICE"])
            is_auction = "AUCTION" in options
            # Auctions carry the live bid in currentBidPrice; BIN uses price.
            money = (item.get("currentBidPrice") if is_auction else item.get("price")) \
                or item.get("price") or {}
            seller = item.get("seller", {}) or {}
            try:
                pct = float(seller.get("feedbackPercentage") or 0)
            except (TypeError, ValueError):
                pct = 0.0
            loc = item.get("itemLocation", {}) or {}
            shipping_cost, shipping_known, import_charges, import_known = EbayClient._shipping_amounts(item)
            active, item_end_date, inactive_reason = EbayClient._availability(item)
            # Search hands back qualifiedPrograms and conditionId on every
            # summary, so whether eBay authenticates this watch is known now,
            # for nothing. The description is not in a search response, so the
            # arbitrage read stays AG_UNKNOWN until a getItem reads the prose.
            verdict = authguard.classify(item)
            listings.append(
                Listing(
                    item_id=item.get("itemId", ""),
                    title=item.get("title", ""),
                    price=float(money.get("value", 0) or 0),
                    currency=money.get("currency", "USD"),
                    buying_option="AUCTION" if is_auction else "FIXED_PRICE",
                    url=item.get("itemWebUrl", ""),
                    shipping_cost=shipping_cost,
                    shipping_known=shipping_known,
                    import_charges=import_charges,
                    import_charges_known=import_known,
                    active=active,
                    item_end_date=item_end_date,
                    inactive_reason=inactive_reason,
                    condition=item.get("condition", ""),
                    search_name=search_name,
                    seller_username=seller.get("username", ""),
                    seller_feedback_pct=pct,
                    seller_feedback_score=int(seller.get("feedbackScore") or 0),
                    item_location=", ".join(
                        x for x in [loc.get("city"), loc.get("country")] if x),
                    country=(loc.get("country") or "").upper(),
                    image_url=(item.get("image", {}) or {}).get("imageUrl", ""),
                    bid_count=int(item.get("bidCount") or 0),
                    condition_id=verdict["condition_id"],
                    auth_guarantee=verdict["has_authenticity_guarantee"],
                    description_indicates_as_is=verdict["description_indicates_as_is"],
                    auth_arbitrage_class=verdict["auth_arbitrage_class"],
                )
            )
        return listings
