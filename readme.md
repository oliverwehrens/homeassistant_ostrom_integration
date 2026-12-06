# OStrom Price Monitoring and History Energy usage

This integration allows you to monitor the price of electricity in your area. It pulls data from the Ostrom Energy API (https://production.ostrom-api.io/spot-prices) and displays it as sensors in Home Assistant. The documentation of the API can be found here: https://docs.ostrom-api.io/reference/api-access.

The API seems to provide prices until 11pm of that day. After 2pm it provides prices for up to 11pm of the day after.

This integration will poll the API every hour (full hour) and update the sensors accordingly.

Additionaly it fetches the data for electricty contract and electricity usage for it and stores it in the statistical data, so that it can be referenced and used in Home Assistant Energy ![Home assistant Energy Ostrom](images/ostrom-usage-history.png?raw=true)

## ⚡ Energy Dashboard and Cost Tracking

The integration imports two hourly statistics into Home Assistant:

| Statistic | ID | Unit |
|---|---|---|
| Ostrom Hourly Energy Consumption | `ostrom:ostrom_hourly_consumption_energy` | Wh |
| Ostrom Hourly Energy Cost | `ostrom:ostrom_hourly_consumption_cost` | EUR |

Ostrom publishes consumption data per full day after the day has ended, so the previous day's hours become available during the current day. The integration checks for new hours on every update (about every 10 minutes) and imports them as soon as the API returns them. Today's consumption is not available until tomorrow.

### Setup

1. Go to **Settings → Dashboards → Energy**.
2. Under **Electricity grid → Grid consumption**, add a consumption source and select **Ostrom Hourly Energy Consumption**.
3. Under cost tracking, choose **Use an entity tracking the total costs** and select **Ostrom Hourly Energy Cost**.

The options "Use a static price" and "Use an entity with current price" are disabled for this source. Home Assistant offers them only for entity-based sources, not for imported statistics. That is why the integration provides the cost as its own statistic.

### How the cost is calculated

For each hour: `kWh × (grossKwhPrice + grossKwhTaxAndLevies) / 100` EUR, using the hourly spot price for your ZIP code from the Ostrom API (incl. VAT, taxes and levies).

- The monthly Ostrom base fee and grid fees are **not** included.
- On first start the cost is calculated for the full existing consumption history (backfill). Hours without a spot price are skipped and logged as a warning.
- The cost statistic is derived from the stored consumption statistic. Newly imported consumption hours get their cost in the same update.

### Wrong history from versions before 1.2

Versions before 1.2 stored hourly consumption in the wrong unit and counted some hours several times. If your history was imported by such a version, monthly consumption can be many times too high and the cost close to zero.

The integration checks this on startup. If it finds such data, it shows a repair under **Settings → System → Repairs** ("Ostrom consumption history is wrong"). Submitting it deletes the Ostrom consumption and cost statistics and imports the full history again from the Ostrom API. This takes a few minutes.

You can also start this manually with the action `ostrom.rebuild_statistics` (**Developer tools → Actions**).

## ⚙️ Sensors

![Ostrom Sensors](https://github.com/oliverwehrens/homeassistant_ostrom_integration/blob/main/images/ostrom_sensors.png?raw=true)

- OstromForecastSensor - current forecasted price
- OstromAveragePriceSensor - average price of the day
- OstromMinPriceSensor - lowest price of the day
- OstromMaxPriceSensor - highest price of the day
- OstromNextPriceSensor - next price of the day
- OstromLowestPriceTimeSensor - time of the lowest price of the day
- OstromHighestPriceTimeSensor - time of the highest price of the day

## 📈Charts

[thomsbe](https://github.com/thomsbe) added a nice apexcharts card. Thanks a lot for the '[Issue](https://github.com/oliverwehrens/homeassistant_ostrom_integration/issues/1)'.

```yaml
type: custom:apexcharts-card
graph_span: 23h
span:
  start: hour
  offset: "-1h"
header:
  title: Strompreise Zukunft(€/kWh)
  show: true
apex_config:
  xaxis:
    type: datetime
    labels:
      datetimeFormatter:
        hour: HH:mm
        day: dd MMM
  plotOptions:
    bar:
      colors:
        ranges:
          - from: 0
            to: 0.15
            color: "#2ecc71"
          - from: 0.15
            to: 0.2
            color: "#a6d96a"
          - from: 0.2
            to: 0.25
            color: "#ffff99"
          - from: 0.25
            to: 0.3
            color: "#fdae61"
          - from: 0.3
            to: 0.35
            color: "#f46d43"
          - from: 0.35
            to: 1
            color: "#d73027"
series:
  - entity: sensor.ostrom_energy_spotpreis
    attribute: prices
    float_precision: 3
    type: column
    name: Preis
    data_generator: |
      const prices = entity.attributes.prices;
      return Object.entries(prices).map(([timestamp, value]) => {
        const date = new Date(timestamp);
        return [date, value];
      });
    show:
      datalabels: false
      in_header: true
yaxis:
  - min: 0
    max: 0.5
```

```yaml
 type: custom:apexcharts-card
graph_span: 24h
header:
  title: Strompreise (€/kWh)
  show: true
apex_config:
  xaxis:
    type: datetime
    labels:
      datetimeFormatter:
        hour: HH:mm
        day: dd MMM
  plotOptions:
    bar:
      colors:
        ranges:
          - from: 0
            to: 0.15
            color: "#2ecc71"
          - from: 0.15
            to: 0.2
            color: "#a6d96a"
          - from: 0.2
            to: 0.25
            color: "#ffff99"
          - from: 0.25
            to: 0.3
            color: "#fdae61"
          - from: 0.3
            to: 0.35
            color: "#f46d43"
          - from: 0.35
            to: 1
            color: "#d73027"
series:
  - entity: sensor.ostrom_energy_spotpreis
    type: column
    name: Preis
    float_precision: 3
    group_by:
      duration: 1h
      func: avg
    show:
      datalabels: false
      in_header: false
yaxis:
  - min: 0
    max: 0.5
  ```

![](https://github.com/oliverwehrens/homeassistant_ostrom_integration/blob/main/images/chart1.png?raw=true)


## 📊 Example Dashboard

A complete dashboard with current prices, prices for today and tomorrow, the price history, and consumption and cost per hour, day and month.

Requirements:
- [ApexCharts Card](https://github.com/RomRider/apexcharts-card) (install it through HACS)
- Home Assistant 2024.11 or newer (sections view)

Setup:
1. **Settings → Dashboards → Add dashboard → New dashboard from scratch**, name it "Ostrom".
2. Open it, then **✏️ Edit → ⋮ → Raw configuration editor**.
3. Replace the content with the YAML below and save.

Notes:
- The entity IDs depend on the language Home Assistant used when the integration was set up (e.g. `sensor.ostrom_energy_spotpreis` in German). Check yours under **Settings → Devices & services → Entities** and adjust them.
- The bar colors of the price chart use fixed thresholds in €/kWh (`plotOptions.bar.colors.ranges`). Adjust them to your price level.
- The consumption and cost charts read the statistics directly with `data_generator`, so they show kWh even though the statistic is stored in Wh. The `entity` of those series is only a placeholder that ApexCharts requires.
- Consumption is available up to the end of the previous day (see above).

<details>
<summary>Dashboard YAML</summary>

```yaml
title: Ostrom
views:
- title: Ostrom
  path: ostrom
  icon: mdi:flash
  type: sections
  max_columns: 3
  sections:
  - type: grid
    cards:
    - type: heading
      heading: Now
      icon: mdi:flash
    - type: tile
      entity: sensor.ostrom_energy_spot_price
      name: Now
      grid_options:
        columns: 6
    - type: tile
      entity: sensor.ostrom_ostrom_integration_next_hour_price
      name: Next hour
      grid_options:
        columns: 6
    - type: tile
      entity: sensor.ostrom_energy_lowest_price
      name: Minimum
      grid_options:
        columns: 4
    - type: tile
      entity: sensor.ostrom_energy_average_price
      name: Average
      grid_options:
        columns: 4
    - type: tile
      entity: sensor.ostrom_energy_highest_price
      name: Maximum
      grid_options:
        columns: 4
    - type: tile
      entity: sensor.ostrom_energy_lowest_price_time
      name: Cheapest hour
      grid_options:
        columns: 6
    - type: tile
      entity: sensor.ostrom_energy_highest_price_time
      name: Most expensive hour
      grid_options:
        columns: 6
  - type: grid
    column_span: 2
    cards:
    - type: heading
      heading: Prices
      icon: mdi:chart-bar
    - type: custom:apexcharts-card
      header:
        show: true
        title: Prices today & tomorrow (€/kWh)
        show_states: true
        colorize_states: true
      graph_span: 48h
      span:
        start: day
      now:
        show: true
        label: Now
      apex_config:
        plotOptions:
          bar:
            colors:
              ranges:
              - from: 0
                to: 0.45
                color: '#2ecc71'
              - from: 0.45
                to: 0.5
                color: '#a6d96a'
              - from: 0.5
                to: 0.6
                color: '#fdd835'
              - from: 0.6
                to: 0.8
                color: '#fb8c00'
              - from: 0.8
                to: 10
                color: '#e53935'
        xaxis:
          labels:
            datetimeFormatter:
              hour: HH:mm
              day: dd MMM
        tooltip:
          x:
            format: dd MMM HH:mm
      yaxis:
      - min: 0
        decimals: 2
      series:
      - entity: sensor.ostrom_energy_spot_price
        name: Price
        type: column
        float_precision: 4
        show:
          in_header: true
        data_generator: |
          return Object.entries(entity.attributes.prices || {}).map(([t, v]) => [new Date(t).getTime() + 30*60*1000, v]);
      grid_options:
        columns: full
    - type: custom:apexcharts-card
      header:
        show: true
        title: Price history, last 7 days (€/kWh)
      graph_span: 7d
      span:
        end: hour
      yaxis:
      - min: 0
        decimals: 2
      series:
      - entity: sensor.ostrom_energy_spot_price
        name: Spot price
        type: line
        curve: stepline
        stroke_width: 2
        group_by:
          func: avg
          duration: 1h
      - entity: sensor.ostrom_energy_average_price
        name: Daily average
        type: line
        curve: stepline
        stroke_width: 1
        opacity: 0.6
        group_by:
          func: last
          duration: 1h
      grid_options:
        columns: full
  - type: grid
    column_span: 3
    cards:
    - type: heading
      heading: Consumption & cost
      icon: mdi:home-lightning-bolt
    - type: custom:apexcharts-card
      header:
        show: true
        title: Consumption per hour (kWh)
      graph_span: 3d
      span:
        end: day
      update_interval: 15min
      yaxis:
      - id: kwh
        min: 0
        decimals: 1
        apex_config:
          title:
            text: kWh
      apex_config:
        chart:
          height: 320
        tooltip:
          x:
            format: dd MMM HH:mm
        legend:
          show: false
      series:
      - entity: sensor.ostrom_energy_spot_price
        name: Consumption
        type: column
        unit: kWh
        yaxis_id: kwh
        float_precision: 2
        show:
          in_header: false
          legend_value: false
        data_generator: |
          const r = await hass.callWS({
            type: 'recorder/statistics_during_period',
            start_time: start.toISOString(),
            end_time: end.toISOString(),
            statistic_ids: ['ostrom:ostrom_hourly_consumption_energy'],
            period: 'hour',
            types: ['change'],
            units: {energy: 'kWh'},
          });
          return (r['ostrom:ostrom_hourly_consumption_energy'] || []).map(s => [s.start, s.change]);
      grid_options:
        columns: full
    - type: custom:apexcharts-card
      header:
        show: true
        title: Consumption & cost per day
      graph_span: 30d
      span:
        end: day
      update_interval: 15min
      yaxis:
      - id: kwh
        min: 0
        decimals: 1
        apex_config:
          title:
            text: kWh
      - id: eur
        min: 0
        decimals: 2
        opposite: true
        apex_config:
          title:
            text: €
      apex_config:
        chart:
          height: 320
        tooltip:
          x:
            format: dd MMM yyyy
        legend:
          show: true
      series:
      - entity: sensor.ostrom_energy_spot_price
        name: Consumption
        type: column
        unit: kWh
        yaxis_id: kwh
        float_precision: 2
        show:
          in_header: false
          legend_value: false
        data_generator: |
          const r = await hass.callWS({
            type: 'recorder/statistics_during_period',
            start_time: start.toISOString(),
            end_time: end.toISOString(),
            statistic_ids: ['ostrom:ostrom_hourly_consumption_energy'],
            period: 'day',
            types: ['change'],
            units: {energy: 'kWh'},
          });
          return (r['ostrom:ostrom_hourly_consumption_energy'] || []).map(s => [s.start, s.change]);
      - entity: sensor.ostrom_energy_spot_price
        name: Cost
        type: line
        unit: €
        yaxis_id: eur
        stroke_width: 2
        float_precision: 2
        show:
          in_header: false
          legend_value: false
        data_generator: |
          const r = await hass.callWS({
            type: 'recorder/statistics_during_period',
            start_time: start.toISOString(),
            end_time: end.toISOString(),
            statistic_ids: ['ostrom:ostrom_hourly_consumption_cost'],
            period: 'day',
            types: ['change'],
            units: {energy: 'kWh'},
          });
          return (r['ostrom:ostrom_hourly_consumption_cost'] || []).map(s => [s.start, s.change]);
      grid_options:
        columns: full
    - type: custom:apexcharts-card
      header:
        show: true
        title: Consumption & cost per month
      graph_span: 365d
      span:
        end: month
      update_interval: 15min
      yaxis:
      - id: kwh
        min: 0
        decimals: 1
        apex_config:
          title:
            text: kWh
      - id: eur
        min: 0
        decimals: 2
        opposite: true
        apex_config:
          title:
            text: €
      apex_config:
        chart:
          height: 320
        tooltip:
          x:
            format: MMM yyyy
        legend:
          show: true
      series:
      - entity: sensor.ostrom_energy_spot_price
        name: Consumption
        type: column
        unit: kWh
        yaxis_id: kwh
        float_precision: 2
        show:
          in_header: false
          legend_value: false
        data_generator: |
          const r = await hass.callWS({
            type: 'recorder/statistics_during_period',
            start_time: start.toISOString(),
            end_time: end.toISOString(),
            statistic_ids: ['ostrom:ostrom_hourly_consumption_energy'],
            period: 'month',
            types: ['change'],
            units: {energy: 'kWh'},
          });
          return (r['ostrom:ostrom_hourly_consumption_energy'] || []).map(s => [s.start, s.change]);
      - entity: sensor.ostrom_energy_spot_price
        name: Cost
        type: line
        unit: €
        yaxis_id: eur
        stroke_width: 2
        float_precision: 2
        show:
          in_header: false
          legend_value: false
        data_generator: |
          const r = await hass.callWS({
            type: 'recorder/statistics_during_period',
            start_time: start.toISOString(),
            end_time: end.toISOString(),
            statistic_ids: ['ostrom:ostrom_hourly_consumption_cost'],
            period: 'month',
            types: ['change'],
            units: {energy: 'kWh'},
          });
          return (r['ostrom:ostrom_hourly_consumption_cost'] || []).map(s => [s.start, s.change]);
      grid_options:
        columns: full
```

</details>

## 🔐 Credentials

- You need to provide a client id and client secret to use this integration. You can get these from the Ostrom Developer Portal (https://developer.ostrom-api.io/).
![Ostrom Developer Portal](https://github.com/oliverwehrens/homeassistant_ostrom_integration/blob/main/images/ostrom_client.png?raw=true)

## 👨🏻‍🔧 Installation

### Via HACS

[Add to Home Assistant](https://my.home-assistant.io/redirect/hacs_repository/?owner=oliverwehrens&repository=homeassistant_ostrom_integration&category=integration)


Add it to HACS manually:

- Home Assistant → HACS > Integrations
- Top-right ⋮ → Custom repositories
- URL: https://github.com/oliverwehrens/homeassistant_ostrom_integration
- Category: Integration

### Manually

- Copy the `ostrom_integration` folder to your `config/custom_components` folder.
- Restart Home Assistant.
- Configure the integration in the Home Assistant configuration.
- Use your client id, client secret and Zip Codefrom the Ostrom Developer Portal to configure the client


## 📋 TODO

- Add the forecasted price as statistic diagram, not only as attributes of the sensor.

## ❤️ Pull Request

Are welcome!

## 🪪 License

This project is licensed under the MIT License. See the LICENSE file for details.

## Other Integrations

Not tested yet.

- https://github.com/ChrisCarde/homeassistant-ostrom
- https://github.com/melmager/ha_ostrom

## Questions ?

Contact me on [🦋Bluesky](https://bsky.app/profile/owehrens.com). 
