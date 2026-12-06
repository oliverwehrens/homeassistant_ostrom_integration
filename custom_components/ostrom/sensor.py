import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import logging
from typing import Optional, Dict, Any, cast
import aiohttp
from homeassistant.components.sensor import (
    SensorEntity, SensorStateClass, SensorDeviceClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity, DataUpdateCoordinator, UpdateFailed,
)
from homeassistant.const import CURRENCY_EURO, UnitOfEnergy
from homeassistant.util import dt
from homeassistant.util.unit_conversion import EnergyConverter
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData, StatisticMetaData, StatisticMeanType
)
from homeassistant.components.recorder.statistics import (
    async_import_statistics, async_add_external_statistics,
    get_last_statistics, statistics_during_period)

from . import DOMAIN
from .auth import get_access_token
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers import issue_registry as ir

_LOGGER = logging.getLogger(__name__)
SCAN_INTERVAL_MIN = 10  # Update more frequently for better graphs
MAX_DAYS_PER_REQUEST = 30 # Max days to use when fetching historical usage data
# Ostrom publishes consumption per full day once the day is over, so hours appear in
# batches. Fetch up to the current hour minus a small margin; the API only returns
# hours it already has, and later updates continue from the last stored hour.
CONSUMPTION_SAFETY_MARGIN_HOURS = 1
# Extra hours requested beyond each price chunk (see _update_cost_statistics)
PRICE_RANGE_OVERLAP_HOURS = 3
# Versions before 1.2 stored hourly consumption in kWh in a Wh statistic and
# double counted hours in the running sum. More fractional Wh values than this
# means the stored history comes from such a version.
LEGACY_MIN_FRACTIONAL_ROWS = 24
LEGACY_ISSUE_ID = "legacy_statistics"
ENERGY_STATISTIC_ID = f"{DOMAIN}:ostrom_hourly_consumption_energy"
COST_STATISTIC_ID = f"{DOMAIN}:ostrom_hourly_consumption_cost"

class PowerPriceData:
    """Stores power price data for forecasting."""
    def __init__(self, local_tz):
        self.prices = {}  # Dictionary of datetime -> price (UTC)
        self._min_price = None
        self._max_price = None
        self._avg_price = None
        self.current_price = None
        self.next_price = None
        self.lowest_price_time = None
        self.highest_price_time = None
        self.local_tz = local_tz

    def add_entry(self, timestamp: datetime, price: float) -> None:
        """Add a price entry and update statistics."""
        # Ensure timestamp is in UTC
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=ZoneInfo("UTC"))
        else:
            timestamp = timestamp.astimezone(ZoneInfo("UTC"))
        
        # Round to the start of the hour
        clean_timestamp = timestamp.replace(minute=0, second=0, microsecond=0)
        self.prices[clean_timestamp] = price
        self._update_statistics()

    def _update_statistics(self) -> None:
        """Update price statistics."""
        if not self.prices:
            return

        now = datetime.now(ZoneInfo("UTC")).replace(minute=0, second=0, microsecond=0)
        
        # Calculate statistics for all prices
        prices = list(self.prices.values())
        self._min_price = min(prices)
        self._max_price = max(prices)
        self._avg_price = sum(prices) / len(prices)
        
        # Get current and next price
        self.current_price = self.prices.get(now)
        next_hour = now + timedelta(hours=1)
        self.next_price = self.prices.get(next_hour)
        
        # Find times for min/max prices, ensuring we keep timezone info
        self.lowest_price_time = None
        self.highest_price_time = None
        for time, price in self.prices.items():
            if price == self._min_price and (self.lowest_price_time is None or time < self.lowest_price_time):
                self.lowest_price_time = time 
            if price == self._max_price and (self.highest_price_time is None or time < self.highest_price_time):
                self.highest_price_time = time 

        # change highest and lowest price time to local timezone
        self.lowest_price_time = self.lowest_price_time.astimezone(self.local_tz)
        self.highest_price_time = self.highest_price_time.astimezone(self.local_tz)

    def get_current_price(self) -> Optional[float]:
        """Get the current hour's price."""
        now = datetime.now(ZoneInfo("UTC")).replace(minute=0, second=0, microsecond=0)
        return self.prices.get(now)

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Ostrom sensor platform."""
    coordinator = OstromDataCoordinator(hass, entry)
    
    # Create entities first
    entities = [
        OstromForecastSensor(coordinator, entry),
        OstromAveragePriceSensor(coordinator, entry),
        OstromMinPriceSensor(coordinator, entry),
        OstromMaxPriceSensor(coordinator, entry),
        OstromNextPriceSensor(coordinator, entry),
        OstromLowestPriceTimeSensor(coordinator, entry),
        OstromHighestPriceTimeSensor(coordinator, entry),
    ]
    
    # Add entities before the first refresh
    async_add_entities(entities)
    
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    # Stop a running statistics sync when the entry is unloaded
    entry.async_on_unload(coordinator.async_cancel_statistics_sync)

    # First refresh only fetches prices; statistics sync runs in the background
    await coordinator.async_refresh()

class OstromDataCoordinator(DataUpdateCoordinator):
    """Coordinator to fetch Ostrom price data."""
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        """Initialize coordinator."""
        # Calculate time until next hour
        now = dt.now()
        next_hour = (now + timedelta(minutes=SCAN_INTERVAL_MIN)).replace(minute=0, second=0, microsecond=0)
        # Set initial update interval to time until next hour
        initial_update_interval = (next_hour - now).total_seconds()

        super().__init__(
            hass,
            _LOGGER,
            name="Ostrom Price Data",
            update_interval=timedelta(seconds=initial_update_interval),
        )
        # Options (set via "Configure") override the values from initial setup.
        config = {**entry.data, **entry.options}
        self.client_id = config["client_id"]
        self.client_secret = config["client_secret"]
        self.zip_code = config["zip_code"]
        self.environment = config["environment"]
        self._access_token = None
        self._token_expiration = None
        self._env_prefix = "sandbox.ostrom-api.io" if self.environment == "sandbox" else "production.ostrom-api.io"
        self.local_tz = ZoneInfo(hass.config.time_zone)
        
        # Add device info
        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Ostrom Energy",
            manufacturer="Ostrom API",
            model="Price Monitoring",
            sw_version="0.8",
        )
        self.contract_id = None
        self._statistics_task: Optional[asyncio.Task] = None
        self._legacy_checked = False

    async def _async_update_data(self) -> PowerPriceData:
        """Fetch and process price data with proper error handling."""
        try:
            _LOGGER.debug("Starting data update for Ostrom integration")
            
            # After each update, set the update interval to 1 hour
            self.update_interval = timedelta(minutes=SCAN_INTERVAL_MIN)
            
            if not self._access_token or datetime.now(ZoneInfo("UTC")) >= self._token_expiration:
                _LOGGER.info("Access token expired or missing, requesting new token")
                await self._get_access_token()

            raw_data = await self._fetch_prices()
            processed_data = self._process_price_data(raw_data)
            
            if self.contract_id is None:
                self.contract_id = await self._fetch_contracts()
            
            self._start_statistics_sync()

            _LOGGER.debug("Successfully updated Ostrom price data")
            return processed_data
        except aiohttp.ClientResponseError as err:
            if err.status == 429:
                _LOGGER.warning(
                    "Ostrom API rate limit reached (HTTP 429). "
                    "Keeping last valid data if available."
                )
                if self.data is not None:
                    return self.data

            _LOGGER.error(
                "HTTP error while fetching Ostrom data: %s",
                err,
                exc_info=True,
            )
            raise UpdateFailed(f"HTTP error fetching Ostrom data. {err}") from err

        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.error(
                "Network or timeout error while fetching Ostrom data: %s",
                err,
                exc_info=True,
            )

            if self.data is not None:
                _LOGGER.info("Keeping last valid Ostrom data despite the error")
                return self.data

            raise UpdateFailed(f"Network error fetching Ostrom data: {err}") from err

        except UpdateFailed as err:
            _LOGGER.error("Ostrom update failed: %s", err)
            if self.data is not None:
                _LOGGER.info("Keeping last valid Ostrom data despite the error")
                return self.data
            raise

        except Exception as err:
            _LOGGER.error(
                "Unexpected error updating Ostrom price data",
                exc_info=True,
            )

            if self.data is not None:
                _LOGGER.debug(
                    "Unexpected error, but cached Ostrom data is available. "
                    "Continuing with last known values."
                )
                return self.data

            raise UpdateFailed(f"Unexpected error fetching Ostrom data: {err}") from err

    def _start_statistics_sync(self) -> None:
        """Import consumption and cost statistics in the background.

        The first sync can backfill months of history and take minutes. Running it
        inside the update would block integration setup and the price sensors.
        """
        if self._statistics_task and not self._statistics_task.done():
            _LOGGER.debug("Statistics sync still running, not starting another")
            return
        self._statistics_task = self.hass.async_create_background_task(
            self._sync_statistics(),
            name="ostrom_statistics_sync",
        )

    async def _sync_statistics(self) -> None:
        """Check stored history once, then import new consumption and cost."""
        if not self._legacy_checked:
            self._legacy_checked = True
            try:
                await self._check_legacy_statistics()
            except Exception as e:
                _LOGGER.error("Error checking stored Ostrom statistics: %s", e)
        await self._fetch_historical_data_if_needed()

    async def _check_legacy_statistics(self) -> None:
        """Raise a repair issue if the consumption history was written by a version before 1.2.

        Such history has hourly values in kWh instead of Wh (fractional Wh values)
        and a broken running sum. It cannot be corrected in place; it has to be
        deleted and imported again.
        """
        recorder = get_instance(self.hass)
        stats = await recorder.async_add_executor_job(
            statistics_during_period,
            self.hass,
            datetime(2000, 1, 1, tzinfo=ZoneInfo("UTC")),
            None,
            {ENERGY_STATISTIC_ID},
            "hour",
            None,
            {"state"},
        )
        fractional = sum(
            1
            for row in stats.get(ENERGY_STATISTIC_ID, [])
            if row.get("state") is not None
            and abs(row["state"] - round(row["state"])) > 0.01
        )

        if fractional >= LEGACY_MIN_FRACTIONAL_ROWS:
            _LOGGER.warning(
                "Ostrom consumption history contains %d hours stored by a version "
                "before 1.2 and is wrong. Use the repair or the "
                "ostrom.rebuild_statistics action to import it again.",
                fractional,
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                LEGACY_ISSUE_ID,
                is_fixable=True,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=LEGACY_ISSUE_ID,
                translation_placeholders={"hours": str(fractional)},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, LEGACY_ISSUE_ID)

    async def async_rebuild_statistics(self) -> None:
        """Delete consumption and cost statistics and import them again."""
        task = self._statistics_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        done = asyncio.Event()
        get_instance(self.hass).async_clear_statistics(
            [ENERGY_STATISTIC_ID, COST_STATISTIC_ID],
            on_done=lambda: self.hass.loop.call_soon_threadsafe(done.set),
        )
        await asyncio.wait_for(done.wait(), timeout=120)
        _LOGGER.info("Deleted Ostrom statistics, importing history again")

        ir.async_delete_issue(self.hass, DOMAIN, LEGACY_ISSUE_ID)
        self._legacy_checked = True
        self._start_statistics_sync()

    @callback
    def async_cancel_statistics_sync(self) -> None:
        """Cancel a running statistics sync."""
        if self._statistics_task and not self._statistics_task.done():
            self._statistics_task.cancel()

    def _process_price_data(self, prices) -> PowerPriceData:
        """Process the raw price data into PowerPriceData structure."""
        price_data = PowerPriceData(self.local_tz)

        for price_entry in prices:
            try:
                # Parse timestamp and ensure UTC timezone
                timestamp = datetime.fromisoformat(price_entry["date"].replace('Z', '+00:00'))
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=ZoneInfo("UTC"))
                else:
                    timestamp = timestamp.astimezone(ZoneInfo("UTC"))

                total_price = (price_entry["grossKwhPrice"] + price_entry["grossKwhTaxAndLevies"]) / 100
                
                price_data.add_entry(
                    timestamp=timestamp,
                    price=round(total_price, 4)
                )
            except Exception as e:
                _LOGGER.error("Error processing price entry: %s", e)

        return price_data

    async def _get_access_token(self):
        """Get access token."""
        try:
            token_data = await get_access_token(self.client_id, self.client_secret, self.environment)
            if token_data is None:
                raise UpdateFailed(
                    "Could not obtain an Ostrom access token. Check the client ID and "
                    "secret under the integration's Configure options."
                )
            self._access_token = token_data["access_token"]
            expires_in = token_data.get("expires_in", 3600)
            self._token_expiration = datetime.now(ZoneInfo("UTC")) + timedelta(seconds=expires_in)
        except Exception as e:
            _LOGGER.error("Failed to get access token: %s", str(e))
            raise

    async def _fetch_prices(self):
        """Fetch price data including future prices."""
        today = datetime.now(self.local_tz).replace(hour=0,minute=0, second=0, microsecond=0).astimezone(ZoneInfo("UTC"))
        tomorrow_end = today + timedelta(days=2)
        return await self._fetch_price_range(today, tomorrow_end)

    async def _fetch_price_range(self, start_utc: datetime, end_utc: datetime):
        """Fetch hourly spot prices for [start_utc, end_utc). Works for past dates too."""
        url = f"https://{self._env_prefix}/spot-prices"
        headers = {"Authorization": f"Bearer {self._access_token}"}
        params = {
            "startDate": start_utc.strftime("%Y-%m-%dT%H:00:00.000Z"),
            "endDate": end_utc.strftime("%Y-%m-%dT%H:00:00.000Z"),
            "resolution": "HOUR",
            "zip": self.zip_code
        }

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, params=params) as response:
                response.raise_for_status()
                data = await response.json()
                return data.get("data") or []

    async def _fetch_contracts(self):
        """Fetch available contracts and get the first electricity contract ID."""
        url = f"https://{self._env_prefix}/contracts"
        headers = {"Authorization": f"Bearer {self._access_token}"}

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers) as response:
                response.raise_for_status()
                data = await response.json()

                # Find the first active electricity contract
                for contract in data.get("data", []):
                    if (
                        contract.get("type") == "ELECTRICITY"
                        and contract.get("status") == "ACTIVE"
                    ):
                        return contract.get("id")

                return None

    def _calculate_end_time(self, delta_hours: int = 24) -> datetime:
        """Calculate end time based on current time minus delta hours, rounded to hour."""
        now = datetime.now(self.local_tz)
        end_time = now - timedelta(hours=delta_hours)
        return end_time.replace(minute=0, second=0, microsecond=0)

    async def _fetch_consumption(self, start_datetime=None, end_datetime=None):
        """Fetch energy consumption data for a specific time range."""
        if not self.contract_id:
            _LOGGER.warning("No contract ID available for consumption data")
            return None

        # Calculate default start and end times if not provided
        if start_datetime is None or end_datetime is None:
            end_time = self._calculate_end_time(24)  # 24h ago from now
            start_time = end_time - timedelta(hours=1)  # 1 hour before end_time

            if start_datetime is None:
                start_datetime = start_time
            if end_datetime is None:
                end_datetime = end_time

        # Ensure both datetimes are in UTC for API call
        if start_datetime.tzinfo is None:
            start_datetime = start_datetime.replace(tzinfo=self.local_tz)
        start_datetime_utc = start_datetime.astimezone(ZoneInfo("UTC"))

        if end_datetime.tzinfo is None:
            end_datetime = end_datetime.replace(tzinfo=self.local_tz)
        end_datetime_utc = end_datetime.astimezone(ZoneInfo("UTC"))

        url = f"https://{self._env_prefix}/contracts/{self.contract_id}/energy-consumption"
        headers = {"Authorization": f"Bearer {self._access_token}"}
        params = {
            "startDate": start_datetime_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "endDate": end_datetime_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "resolution": "HOUR",
        }

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, params=params) as response:
                response.raise_for_status()
                data = await response.json()
                return data

    async def _store_usage_to_stats(self, consumption_data, initial_sum = 0):
        """Process historical consumption data and add hourly statistics to recorder."""
        # if not isinstance(consumption_data, dict) or "data" not in consumption_data:
        #     return

        # hourly_data = consumption_data["data"]
        hourly_data = consumption_data
        if not isinstance(hourly_data, list) or len(hourly_data) == 0:
            return

        # Create statistics for hourly consumption
        statistic_id = ENERGY_STATISTIC_ID

        # Prepare statistics data - each hour is an individual measurement
        statistics = []
        sum_overall = initial_sum
        seen_timestamps = set()
        
        for entry in hourly_data:
            if not isinstance(entry, dict) or "date" not in entry or "kWh" not in entry:
                continue

            try:
                # Parse timestamp
                date_str = entry["date"]
                if date_str.endswith("Z"):
                    date_str = date_str[:-1] + "+00:00"
                timestamp = datetime.fromisoformat(date_str)
                # Ensure timestamp is in UTC for statistics
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=ZoneInfo("UTC"))
                else:
                    timestamp = timestamp.astimezone(ZoneInfo("UTC"))

                # Skip duplicate timestamps to prevent double-counting
                ts_key = timestamp.replace(minute=0, second=0, microsecond=0)
                if ts_key in seen_timestamps:
                    continue
                seen_timestamps.add(ts_key)
                    
                # Each hour's consumption as individual statistic
                kwh = cast(float, entry["kWh"])
                wh = kwh * 1000  # Convert kWh to Wh for statistics
                sum_overall = sum_overall + wh
                
                # Create statistic data point for this hour's consumption
                # _LOGGER.debug("Creating statistic data point for %s: %s kWh : %s Wh", timestamp, kwh, sum_overall)

                statistics.append(
                    StatisticData(
                        start=timestamp,
                        state=wh,  # State must be in Wh to match unit_of_measurement
                        sum=sum_overall,  # Use sum for energy consumption
                    )
                )

            except Exception as e:
                _LOGGER.error("Error processing consumption entry: %s", e)

        if statistics:
            # Add statistics to recorder
            metadata = StatisticMetaData(
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name="Ostrom Hourly Energy Consumption",
                source=DOMAIN,
                statistic_id=statistic_id,
                unit_of_measurement=UnitOfEnergy.WATT_HOUR,
                unit_class=EnergyConverter.UNIT_CLASS,
            )

            try:
                async_add_external_statistics(self.hass, metadata, statistics)
                _LOGGER.info(
                    "Added %d hourly consumption statistics", len(statistics)
                )
            except Exception as e:
                _LOGGER.error("Failed to add hourly statistics: %s", e)

    async def _fetch_data_in_chunks(self, start_time, end_time, max_days_per_chunk):
        """Fetch data in chunks of maximum max_days_per_chunk days."""
        current_start = start_time
        consumption_data_all = []
        _LOGGER.info("Fetching data in chunks from %s to %s", current_start, end_time)

        while current_start < end_time:
            # Calculate chunk end time (max_days_per_chunk days after current_start or end_time, whichever is smaller)
            chunk_end = min(
                current_start + timedelta(days=max_days_per_chunk), end_time
            )

            try:
                _LOGGER.debug("Fetching data chunk from %s to %s", current_start, chunk_end)
                # Fetch data for this chunk
                consumption_data = await self._fetch_consumption(
                    current_start, chunk_end
                )

                if consumption_data and consumption_data.get("data"):
                    # Count hours fetched
                    hourly_data = consumption_data["data"]
                    consumption_data_all.extend(hourly_data)

                    _LOGGER.debug(
                        "Fetched %d hours of delta data from %s to %s",
                        len(hourly_data),
                        current_start,
                        chunk_end,
                    )

                # Move to the next chunk
                current_start = chunk_end

            except Exception as e:
                _LOGGER.error(
                    "Error fetching delta chunk from %s to %s: %s",
                    current_start,
                    chunk_end,
                    e,
                )
                # Move to next chunk even if this one failed
                current_start = chunk_end

            # Avoid throttling
            await asyncio.sleep(3)

        return consumption_data_all

    async def _fetch_historical_data_if_needed(self):
        """Check if historical data exists and fetch missing data walking backwards from yesterday."""
        if not self.contract_id:
            _LOGGER.warning("No contract ID available for historical data fetching")
            return

        try:
            _LOGGER.debug("Fetching historical data for %s", self.contract_id)

            # Check if we have any statistics for this sensor
            statistic_id = ENERGY_STATISTIC_ID

            # Get the last recorded statistic to see what data we already have
            recorder = get_instance(self.hass)
            last_stats = await recorder.async_add_executor_job(
                get_last_statistics, self.hass, 1, statistic_id, True, set()
            )
            
            end_time = self._calculate_end_time(CONSUMPTION_SAFETY_MARGIN_HOURS)

            consumption_sum = 0.0
            last_stats_time = None
            consumption_data_all = []
            
            if not last_stats:
                _LOGGER.debug("Updating statistic for the first time")
                # usage = await self._async_get_energy_usage(meter)
                consumption_sum = 0.0
                last_stats_time = None
                
                # Start from end_time and go backwards in chunks
                current_end = end_time

                while True:
                    # Calculate chunk start time
                    chunk_start = current_end - timedelta(days=30) # 1 months chunks
                    
                    # Set always chunk_start to start of day
                    chunk_start = chunk_start.replace(hour=0, minute=0, second=0, microsecond=0)

                    try:
                        # Fetch data for this chunk
                        consumption_data = await self._fetch_data_in_chunks(
                            chunk_start, current_end, MAX_DAYS_PER_REQUEST
                        )
                        if len(consumption_data) == 0:
                            break;

                        consumption_data_all.extend(consumption_data)

                        _LOGGER.debug(
                            "Fetched %d hours of data from %s to %s",
                            len(consumption_data),
                            chunk_start,
                            current_end,
                        )

                        # Move to the next chunk (earlier time period)
                        current_end = chunk_start

                    except Exception as e:
                        _LOGGER.error(
                            "Error fetching historical chunk from %s to %s: %s",
                            chunk_start,
                            current_end,
                            e,
                        )
                        break
                # Sort consumption data by timestamp
                consumption_data_all.sort(key=lambda x: x["date"])
                
            else:
                last_stat_entry = list(last_stats.values())[0][
                    0
                ]  # First (and only) statistic entry
                last_stats_time = last_stat_entry["start"]
                
                # Convert timestamp to datetime if it's a float/int
                if isinstance(last_stats_time, (int, float)):
                    last_stats_time = datetime.fromtimestamp(last_stats_time, tz=self.local_tz)
                elif isinstance(last_stats_time, datetime):
                    # Convert to UTC for API call
                    if last_stats_time.tzinfo is None:
                        last_stats_time = last_stats_time.replace(tzinfo=self.local_tz)
                else:
                    # Fallback: parse as ISO string if it's a string
                    if isinstance(last_stats_time, str):
                        last_stats_time = datetime.fromisoformat(last_stats_time)
                        if last_stats_time.tzinfo is None:
                            last_stats_time = last_stats_time.replace(tzinfo=self.local_tz)
                _LOGGER.debug("Using last recorded time: %s", last_stats_time)
                # def statistics_during_period(
                #     hass: HomeAssistant,
                #     start_time: datetime,
                #     end_time: datetime | None,
                #     statistic_ids: set[str] | None,
                #     period: Literal["5minute", "day", "hour", "week", "month"],
                #     units: dict[str, str] | None,
                #     types: set[Literal["change", "last_reset", "max", "mean", "min", "state", "sum"]],
                # ) -> dict[str, list[StatisticsRow]]
                stats = await recorder.async_add_executor_job(
                    statistics_during_period,
                    self.hass,
                    last_stats_time,
                    None,
                    {statistic_id},
                    "hour",
                    None,
                    {"sum"},
                )
                consumption_sum = cast(float, stats[statistic_id][-1]["sum"])
                start_time = last_stats_time.astimezone(self.local_tz) + timedelta(hours=1)
            
                # Fetch data from last recorded time to end_time in chunks
                consumption_data_all = await self._fetch_data_in_chunks(
                    start_time, end_time, MAX_DAYS_PER_REQUEST
                )
                
            # Store the fetched data
            await self._store_usage_to_stats(consumption_data_all, initial_sum=consumption_sum)

        except Exception as e:
            _LOGGER.error("Error in historical data fetching: %s", e)

        # Consumption is written by the recorder thread. Wait until it is stored,
        # so the cost is computed in this sync instead of the next update.
        await self._wait_for_recorder()

        try:
            await self._update_cost_statistics()
        except Exception as e:
            _LOGGER.error("Error updating cost statistics: %s", e)

    async def _wait_for_recorder(self) -> None:
        """Wait until the recorder has written all queued statistics."""
        recorder = get_instance(self.hass)
        block_till_done = getattr(recorder, "async_block_till_done", None)
        if block_till_done is None:
            return
        try:
            await asyncio.wait_for(block_till_done(), timeout=60)
        except Exception as e:
            _LOGGER.debug("Could not wait for the recorder: %s", e)

    @staticmethod
    def _row_start_utc(start) -> datetime:
        """Convert a statistics row 'start' (timestamp or datetime) to an aware UTC datetime."""
        if isinstance(start, (int, float)):
            return datetime.fromtimestamp(start, tz=ZoneInfo("UTC"))
        if isinstance(start, str):
            start = datetime.fromisoformat(start)
        if start.tzinfo is None:
            start = start.replace(tzinfo=ZoneInfo("UTC"))
        return start.astimezone(ZoneInfo("UTC"))

    async def _update_cost_statistics(self):
        """Derive the hourly cost statistic from the stored energy statistic and spot prices.

        Cost per hour = kWh * (grossKwhPrice + grossKwhTaxAndLevies) / 100 in EUR.
        Monthly base and grid fees are not included.

        The energy statistic in the recorder is the source, so the cost history is
        backfilled automatically for installations that already have consumption data.
        Energy rows imported in the same update may only become visible in the next update.
        """
        recorder = get_instance(self.hass)

        last_cost = await recorder.async_add_executor_job(
            get_last_statistics, self.hass, 1, COST_STATISTIC_ID, True, {"sum"}
        )
        if last_cost and last_cost.get(COST_STATISTIC_ID):
            last_row = last_cost[COST_STATISTIC_ID][0]
            start = self._row_start_utc(last_row["start"]) + timedelta(hours=1)
            cost_sum = float(last_row.get("sum") or 0.0)
        else:
            start = datetime(2000, 1, 1, tzinfo=ZoneInfo("UTC"))
            cost_sum = 0.0

        energy_stats = await recorder.async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            None,
            {ENERGY_STATISTIC_ID},
            "hour",
            None,
            {"state"},
        )
        energy_rows = []
        for row in energy_stats.get(ENERGY_STATISTIC_ID, []):
            if row.get("state") is None:
                continue
            energy_rows.append((self._row_start_utc(row["start"]), float(row["state"])))

        if not energy_rows:
            _LOGGER.debug("No new energy statistics for cost calculation")
            return

        energy_rows.sort(key=lambda r: r[0])
        statistics = []
        index = 0

        while index < len(energy_rows):
            chunk_start = energy_rows[index][0]
            chunk_end = chunk_start + timedelta(days=MAX_DAYS_PER_REQUEST)

            try:
                # Request past chunk_end: during summer time the API leaves out
                # the hour just before endDate. Extra hours are ignored below.
                prices = await self._fetch_price_range(
                    chunk_start, chunk_end + timedelta(hours=PRICE_RANGE_OVERLAP_HOURS)
                )
            except Exception as e:
                # Stop here; the remaining hours are retried on the next update.
                _LOGGER.warning(
                    "Could not fetch spot prices from %s to %s for cost statistics: %s",
                    chunk_start, chunk_end, e,
                )
                break

            price_by_hour = {}
            for price in prices:
                try:
                    ts = datetime.fromisoformat(price["date"].replace("Z", "+00:00"))
                    price_by_hour[ts.astimezone(ZoneInfo("UTC"))] = (
                        price["grossKwhPrice"] + price["grossKwhTaxAndLevies"]
                    ) / 100
                except (KeyError, TypeError, ValueError) as e:
                    _LOGGER.debug("Skipping invalid price entry %s: %s", price, e)

            missing = 0
            while index < len(energy_rows) and energy_rows[index][0] < chunk_end:
                hour, wh = energy_rows[index]
                index += 1
                eur_per_kwh = price_by_hour.get(hour)
                if eur_per_kwh is None:
                    missing += 1
                    continue
                cost = round(wh / 1000 * eur_per_kwh, 6)
                cost_sum += cost
                statistics.append(
                    StatisticData(start=hour, state=cost, sum=round(cost_sum, 6))
                )

            if missing:
                _LOGGER.warning(
                    "No spot price for %d hour(s) between %s and %s; their cost is skipped",
                    missing, chunk_start, chunk_end,
                )

            if index < len(energy_rows):
                # Avoid throttling
                await asyncio.sleep(3)

        if not statistics:
            return

        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name="Ostrom Hourly Energy Cost",
            source=DOMAIN,
            statistic_id=COST_STATISTIC_ID,
            unit_of_measurement=CURRENCY_EURO,
            unit_class=None,
        )
        async_add_external_statistics(self.hass, metadata, statistics)
        _LOGGER.info("Added %d hourly cost statistics", len(statistics))


class OstromForecastSensor(CoordinatorEntity, SensorEntity):
    """Sensor for price forecasting."""
    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_has_entity_name = True
        self._attr_translation_key = "ostrom_integration_spot_price"
        self._attr_unique_id = f"ostrom_spot_price_{entry.data['zip_code']}"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = "€/kWh"
        self._attr_should_poll = False
        self._attr_suggested_display_precision = 2
        self._attr_device_info = coordinator.device_info

    @property
    def force_update(self) -> bool:
        """Force update for every update interval."""
        return True

    @property
    def state_attributes(self):
        """Return the state attributes."""
        attrs = super().state_attributes or {}
        attrs["last_reset"] = None
        return attrs

    @property
    def native_value(self) -> Optional[float]:
        """Return the current price."""
        if not self.coordinator.data:
            return None
        current_price = self.coordinator.data.get_current_price()
        return round(current_price, 4) if current_price is not None else None

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return additional state attributes."""
        if not self.coordinator.data:
            return {}

        data = self.coordinator.data
        
        # Add all prices to attributes for easy querying
        prices = {}
        for timestamp, price in data.prices.items():
            # Convert UTC to local time for easier use in automations
            local_time = timestamp.astimezone(self.coordinator.local_tz)
            prices[local_time.isoformat()] = round(price, 4)

        attributes = {
            "average_price": round(data._avg_price, 4),
            "min_price": round(data._min_price, 4),
            "max_price": round(data._max_price, 4),
            "next_price": round(data.next_price, 4) if data.next_price else None,
            "lowest_price_time": data.lowest_price_time.astimezone(self.coordinator.local_tz).isoformat() if data.lowest_price_time else None,
            "highest_price_time": data.highest_price_time.astimezone(self.coordinator.local_tz).isoformat() if data.highest_price_time else None,
            "prices": prices,  # Add all prices
            "current_hour": datetime.now(self.coordinator.local_tz).strftime("%H:00"),
        }

        return attributes

    def get_price_at_time(self, time_str: str) -> Optional[float]:
        """Get price for a specific time (format: HH:MM)."""
        if not self.coordinator.data:
            return None

        try:
            # Parse the time string
            now = datetime.now(self.coordinator.local_tz)
            hour, minute = map(int, time_str.split(':'))
            target_time = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            
            # If the time is in the past for today, assume tomorrow
            if target_time < now:
                target_time += timedelta(days=1)

            # Convert to UTC for lookup
            utc_time = target_time.astimezone(ZoneInfo("UTC"))
            utc_time = utc_time.replace(minute=0)  # Round to hour

            return self.coordinator.data.prices.get(utc_time)
        except (ValueError, TypeError):
            return None

    def is_price_below(self, price_threshold: float, time_str: Optional[str] = None) -> bool:
        """Check if price is below threshold at given time or current time."""
        if time_str:
            price = self.get_price_at_time(time_str)
        else:
            price = self.native_value
            
        if price is None:
            return False
            
        return price <= price_threshold

class OstromAveragePriceSensor(CoordinatorEntity, SensorEntity):
    """Sensor for average price."""
    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_has_entity_name = True
        self._attr_translation_key = "ostrom_integration_average_price"
        self._attr_unique_id = f"ostrom_average_price_{entry.data['zip_code']}"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = "€/kWh"
        self._attr_suggested_display_precision = 2
        self._attr_device_info = coordinator.device_info

    @property
    def native_value(self) -> Optional[float]:
        if not self.coordinator.data:
            return None
        return round(self.coordinator.data._avg_price, 4) if self.coordinator.data._avg_price else None

class OstromMinPriceSensor(CoordinatorEntity, SensorEntity):
    """Sensor for minimum price."""
    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_has_entity_name = True
        self._attr_translation_key = "ostrom_integration_lowest_price"
        self._attr_unique_id = f"ostrom_min_price_{entry.data['zip_code']}"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = "€/kWh"
        self._attr_suggested_display_precision = 2
        self._attr_device_info = coordinator.device_info

    @property
    def native_value(self) -> Optional[float]:
        if not self.coordinator.data:
            return None
        return round(self.coordinator.data._min_price, 4) if self.coordinator.data._min_price else None

class OstromMaxPriceSensor(CoordinatorEntity, SensorEntity):
    """Sensor for maximum price."""
    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_has_entity_name = True
        self._attr_translation_key = "ostrom_integration_highest_price"
        self._attr_unique_id = f"ostrom_max_price_{entry.data['zip_code']}"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = "€/kWh"
        self._attr_suggested_display_precision = 2
        self._attr_device_info = coordinator.device_info

    @property
    def native_value(self) -> Optional[float]:
        if not self.coordinator.data:
            return None
        return round(self.coordinator.data._max_price, 4) if self.coordinator.data._max_price else None

class OstromNextPriceSensor(CoordinatorEntity, SensorEntity):
    """Sensor for next hour's price."""
    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_has_entity_name = True
        self._attr_translation_key = "ostrom_integration_next_hour_price"
        self._attr_unique_id = f"ostrom_next_price_{entry.data['zip_code']}"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = "€/kWh"
        self._attr_suggested_display_precision = 2
        self._attr_device_info = coordinator.device_info
        self.entity_id = f"sensor.{DOMAIN}_{self._attr_translation_key}"

    @property
    def native_value(self) -> Optional[float]:
        if not self.coordinator.data:
            return None
        return round(self.coordinator.data.next_price, 4) if self.coordinator.data.next_price else None

class OstromLowestPriceTimeSensor(CoordinatorEntity, SensorEntity):
    """Sensor for lowest price time."""
    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"ostrom_lowest_price_time_{entry.data['zip_code']}"
        self._attr_device_class = SensorDeviceClass.TIMESTAMP
        self._attr_device_info = coordinator.device_info
        self._attr_entity_registry_enabled_default = True
        self._attr_has_entity_name = True
        self._attr_translation_key = "ostrom_integration_lowest_price_time"

    @property
    def native_value(self) -> Optional[datetime]:
        """Return the lowest price time in the device's local timezone."""
        if not self.coordinator.data or not self.coordinator.data.lowest_price_time:
            return None
        
        # Ensure UTC timezone if not set
        time = self.coordinator.data.lowest_price_time
        if time.tzinfo is None:
            time = time.replace(tzinfo=ZoneInfo("UTC"))
            
        # Convert to local timezone
        return time.astimezone(self.coordinator.local_tz)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return formatted time as an attribute."""
        if not self.native_value:
            return {}
            
        local_time = self.native_value
        return {
            "formatted_time": local_time.strftime("%I:%M %p"),
            "time_date": local_time.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "is_today": local_time.date() == datetime.now(self.coordinator.local_tz).date(),
            "is_tomorrow": local_time.date() == (datetime.now(self.coordinator.local_tz) + timedelta(days=1)).date()
        }

class OstromHighestPriceTimeSensor(CoordinatorEntity, SensorEntity):
    """Sensor for highest price time."""
    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"ostrom_highest_price_time_{entry.data['zip_code']}"
        self._attr_device_class = SensorDeviceClass.TIMESTAMP
        self._attr_device_info = coordinator.device_info
        self._attr_entity_registry_enabled_default = True
        self._attr_has_entity_name = True
        self._attr_translation_key = "ostrom_integration_highest_price_time"

    @property
    def native_value(self) -> Optional[datetime]:
        """Return the highest price time in the device's local timezone."""
        if not self.coordinator.data or not self.coordinator.data.highest_price_time:
            return None
        
        # Ensure UTC timezone if not set
        time = self.coordinator.data.highest_price_time
        if time.tzinfo is None:
            time = time.replace(tzinfo=ZoneInfo("UTC"))
            
        # Convert to local timezone
        return time.astimezone(self.coordinator.local_tz)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return formatted time as an attribute."""
        if not self.native_value:
            return {}
            
        local_time = self.native_value
        return {
            "formatted_time": local_time.strftime("%I:%M %p"),
            "time_date": local_time.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "is_today": local_time.date() == datetime.now(self.coordinator.local_tz).date(),
            "is_tomorrow": local_time.date() == (datetime.now(self.coordinator.local_tz) + timedelta(days=1)).date()
        }
