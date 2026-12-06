"""Repairs for the Ostrom integration."""
from __future__ import annotations

from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult

from . import DOMAIN


class RebuildStatisticsFlow(RepairsFlow):
    """Delete the wrong consumption history and import it again."""

    async def async_step_init(self, user_input=None) -> FlowResult:
        """Start the flow."""
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input=None) -> FlowResult:
        """Ask for confirmation, then rebuild."""
        if user_input is not None:
            coordinators = list(self.hass.data.get(DOMAIN, {}).values())
            if not coordinators:
                return self.async_abort(reason="not_loaded")
            await coordinators[0].async_rebuild_statistics()
            return self.async_create_entry(data={})

        return self.async_show_form(step_id="confirm")


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict | None
) -> RepairsFlow:
    """Create the fix flow for an issue."""
    return RebuildStatisticsFlow()
