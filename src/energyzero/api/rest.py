"""REST API client for EnergyZero."""

from __future__ import annotations

import asyncio
import json
import socket
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from importlib import metadata
from typing import TYPE_CHECKING, Any, overload

from aiohttp.client import ClientError, ClientSession
from aiohttp.hdrs import METH_GET
from yarl import URL

from energyzero.api.base import _normalize_price_types
from energyzero.const import Interval, PriceType
from energyzero.exceptions import (
    EnergyZeroConnectionError,
    EnergyZeroError,
    EnergyZeroNoDataError,
)
from energyzero.models import REST_PRICE_STREAMS, EnergyPrices, _parse_datetime_str

if TYPE_CHECKING:
    from collections.abc import Iterable

VERSION = metadata.version("energyzero")


@dataclass
class RESTClient:
    """REST API client for EnergyZero."""

    request_timeout: float = 10.0
    session: ClientSession | None = None

    _close_session: bool = False
    _previous_gas_day: dict[date, dict[str, Any]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    async def _request(
        self,
        uri: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Handle a request to the REST API.

        Args:
        ----
            uri: Request URI path.
            params: Query parameters.

        Returns:
        -------
            A Python dictionary with the response.

        Raises:
        ------
            EnergyZeroConnectionError: Connection error.
            EnergyZeroError: Unexpected response.

        """
        url = URL.build(
            scheme="https",
            host="public.api.energyzero.nl",
            path=f"/{uri}",
        )

        headers = {
            "Accept": "application/json",
            "User-Agent": f"PythonEnergyZero/{VERSION}",
        }

        if self.session is None:
            self.session = ClientSession()
            self._close_session = True

        try:
            async with asyncio.timeout(self.request_timeout):
                response = await self.session.request(
                    METH_GET,
                    url,
                    params=params,
                    headers=headers,
                    ssl=True,
                )
        except TimeoutError as exception:
            msg = "Timeout occurred while connecting to the API."
            raise EnergyZeroConnectionError(message=msg) from exception
        except (ClientError, socket.gaierror) as exception:
            msg = "Error occurred while communicating with the API."
            raise EnergyZeroConnectionError(message=msg) from exception

        text = await response.text()

        error_payload: dict[str, Any] | None = None
        if text:
            try:
                error_payload = json.loads(text)
            except json.JSONDecodeError:
                error_payload = None

        if response.status == 404:
            raise EnergyZeroNoDataError(
                data=error_payload,
                status=response.status,
            )

        if response.status >= 400:
            raise EnergyZeroConnectionError(
                data=error_payload,
                status=response.status,
            )

        content_type = response.headers.get("Content-Type", "")
        if "application/json" not in content_type:
            msg = "Unexpected content type response from the REST API"
            raise EnergyZeroError(
                msg,
                {"Content-Type": content_type, "response": text},
            )

        return json.loads(text)

    def _get_local_timezone(self) -> tzinfo:
        """Get the local timezone.

        Returns
        -------
            The local timezone.

        """
        return datetime.now(UTC).astimezone().tzinfo or UTC

    def _filter_data_for_local_date(
        self,
        data: dict[str, Any],
        price_type: PriceType,
        filter_date: date,
        local_tz: tzinfo,
    ) -> dict[str, Any]:
        """Keep complete price blocks overlapping the requested local date."""
        stream = REST_PRICE_STREAMS[price_type]
        day_start = datetime.combine(filter_date, time.min, local_tz).astimezone(UTC)
        day_end = datetime.combine(
            filter_date + timedelta(days=1), time.min, local_tz
        ).astimezone(UTC)
        filtered_stream = [
            item
            for item in data.get(stream, [])
            if _parse_datetime_str(item["start"]) < day_end
            and _parse_datetime_str(item["end"]) > day_start
        ]
        return {**data, stream: filtered_stream}

    @overload
    async def get_electricity_prices(  # pylint: disable=too-many-arguments
        self,
        start_date: date,
        end_date: date | None = None,
        interval: Interval | str = Interval.QUARTER,
        price_type: PriceType = PriceType.ALL_IN,
        *,
        local_tz: tzinfo | None = None,
    ) -> EnergyPrices: ...

    @overload
    async def get_electricity_prices(  # pylint: disable=too-many-arguments
        self,
        start_date: date,
        end_date: date | None,
        interval: Interval | str,
        price_type: Iterable[PriceType],
        *,
        local_tz: tzinfo | None = None,
    ) -> dict[PriceType, EnergyPrices]: ...

    @overload
    async def get_electricity_prices(  # pylint: disable=too-many-arguments
        self,
        start_date: date,
        end_date: date | None = None,
        interval: Interval | str = Interval.QUARTER,
        *,
        price_type: Iterable[PriceType],
        local_tz: tzinfo | None = None,
    ) -> dict[PriceType, EnergyPrices]: ...

    async def get_electricity_prices(  # pylint: disable=too-many-arguments
        self,
        start_date: date,
        end_date: date | None = None,
        interval: Interval | str = Interval.QUARTER,
        price_type: PriceType | Iterable[PriceType] = PriceType.ALL_IN,
        *,
        local_tz: tzinfo | None = None,
    ) -> EnergyPrices | dict[PriceType, EnergyPrices]:
        """Get electricity prices using REST API.

        All returned price values are in EUR/kWh.

        Iterable input always returns a mapping, even for one type. Duplicates
        appear once, in first-requested order. Empty iterables raise ValueError
        before any request. Invalid values raise TypeError before any request.
        All requested types use one backend request.

        Args:
        ----
            start_date: Start date (local timezone).
            end_date: Optional end date. REST API supports single-day requests
                only; when provided it must match ``start_date``.
            interval: INTERVAL_QUARTER (15 min) or INTERVAL_HOUR.
            price_type: One PriceType or an iterable of types (default: ALL_IN).
            local_tz: Timezone used to interpret the requested local date range.

        Returns:
        -------
            One EnergyPrices for a single PriceType; a mapping for an iterable.

        Raises:
        ------
            EnergyZeroNoDataError: No data found.

        """
        requested_types = _normalize_price_types(price_type)

        if end_date and end_date != start_date:
            msg = "REST API supports single-day requests. Use identical dates."
            raise ValueError(msg)

        date_str = start_date.strftime("%d-%m-%Y")

        interval_value = interval.value if isinstance(interval, Interval) else interval

        data = await self._request(
            "public/v1/prices",
            params={
                "energyType": "ENERGY_TYPE_ELECTRICITY",
                "date": date_str,
                "interval": interval_value,
            },
        )

        if not data or len(data.get("base", [])) == 0:
            msg = "No electricity prices found for this period."
            raise EnergyZeroNoDataError(message=msg)

        local_tz = local_tz or self._get_local_timezone()
        results: dict[PriceType, EnergyPrices] = {}
        for requested_type in requested_types:
            filtered_data = self._filter_data_for_local_date(
                data,
                requested_type,
                start_date,
                local_tz,
            )

            prices = EnergyPrices.from_rest_dict(filtered_data, requested_type)

            if len(prices.prices) == 0:
                msg = f"No electricity prices found for {start_date}"
                raise EnergyZeroNoDataError(message=msg)

            results[requested_type] = prices

        return results[price_type] if isinstance(price_type, PriceType) else results

    async def _request_gas_day(self, day: date) -> dict[str, Any]:
        """Request all gas price streams for one date."""
        return await self._request(
            "public/v1/prices",
            params={
                "energyType": "ENERGY_TYPE_GAS",
                "date": day.strftime("%d-%m-%Y"),
                "interval": "INTERVAL_DAY",
            },
        )

    @overload
    async def get_gas_prices(  # pylint: disable=too-many-arguments
        self,
        start_date: date,
        end_date: date | None = None,
        price_type: PriceType = PriceType.ALL_IN,
        *,
        local_tz: tzinfo | None = None,
    ) -> EnergyPrices: ...

    @overload
    async def get_gas_prices(  # pylint: disable=too-many-arguments
        self,
        start_date: date,
        end_date: date | None,
        price_type: Iterable[PriceType],
        *,
        local_tz: tzinfo | None = None,
    ) -> dict[PriceType, EnergyPrices]: ...

    @overload
    async def get_gas_prices(  # pylint: disable=too-many-arguments
        self,
        start_date: date,
        end_date: date | None = None,
        *,
        price_type: Iterable[PriceType],
        local_tz: tzinfo | None = None,
    ) -> dict[PriceType, EnergyPrices]: ...

    async def get_gas_prices(  # pylint: disable=too-many-arguments
        self,
        start_date: date,
        end_date: date | None = None,
        price_type: PriceType | Iterable[PriceType] = PriceType.ALL_IN,
        *,
        local_tz: tzinfo | None = None,
    ) -> EnergyPrices | dict[PriceType, EnergyPrices]:
        """Get gas prices using REST API.

        All returned price values are in EUR/m³.

        Iterable input always returns a mapping, even for one type. Duplicates
        appear once, in first-requested order. Empty iterables raise ValueError
        before any request. Invalid values raise TypeError before any request.
        All types share the same requests. REST may also fetch the previous
        day to cover local midnight.

        Args:
        ----
            start_date: Start date (local timezone).
            end_date: Optional end date. REST API supports single-day requests
                only; when provided it must match ``start_date``.
            price_type: One PriceType or an iterable of types (default: ALL_IN).
            local_tz: Timezone used to interpret the requested local date range.

        Returns:
        -------
            One EnergyPrices for a single PriceType; a mapping for an iterable.

        Raises:
        ------
            EnergyZeroNoDataError: No data found.

        """
        requested_types = _normalize_price_types(price_type)

        if end_date and end_date != start_date:
            msg = "REST API supports single-day requests. Use identical dates."
            raise ValueError(msg)

        data = await self._request_gas_day(start_date)
        if not data or len(data.get("base", [])) == 0:
            msg = "No gas prices found for this period."
            raise EnergyZeroNoDataError(message=msg)

        local_tz = local_tz or self._get_local_timezone()
        midnight = datetime.combine(start_date, time.min, local_tz).astimezone(UTC)
        previous_date = start_date - timedelta(days=1)
        previous = self._previous_gas_day.get(previous_date)
        complete = True
        results: dict[PriceType, EnergyPrices] = {}
        for requested_type in requested_types:
            filtered_data = self._filter_data_for_local_date(
                data,
                requested_type,
                start_date,
                local_tz,
            )

            # Some responses start at the gas day boundary instead of midnight.
            stream = REST_PRICE_STREAMS[requested_type]
            blocks = filtered_data[stream]
            if not blocks:
                msg = f"No gas prices found for {start_date}"
                raise EnergyZeroNoDataError(message=msg)

            first = min(_parse_datetime_str(block["start"]) for block in blocks)
            if first > midnight:
                if previous is None:
                    try:
                        previous = await self._request_gas_day(previous_date) or {}
                    except (EnergyZeroNoDataError, EnergyZeroConnectionError):
                        # A failed supplemental lookup must not discard today's prices.
                        previous = {}
                matching = [
                    block
                    for block in previous.get(stream, [])
                    if _parse_datetime_str(block["start"])
                    <= midnight
                    < _parse_datetime_str(block["end"])
                    <= first
                ]
                if not matching:
                    complete = False
                filtered_data[stream] = matching + blocks

            results[requested_type] = EnergyPrices.from_rest_dict(
                filtered_data, requested_type
            )

        # Keep just one supplemental day and retry incomplete lookups on the next poll.
        if previous is not None:
            self._previous_gas_day = {previous_date: previous} if complete else {}

        return results[price_type] if isinstance(price_type, PriceType) else results

    async def close(self) -> None:
        """Close the client session."""
        if self.session and self._close_session:
            await self.session.close()
