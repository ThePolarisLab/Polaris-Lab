"""Minimized fleet evidence from durable, tenant-bound Motive observations."""
import json
from datetime import datetime, timedelta, timezone

from mcp_types import CallToolResult, TextContent, Tool, ToolAnnotations
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, select

from app.chatgpt_mcp.security import readonly_session
from app.models.motive import MotiveVehicleRecord as Vehicle
from app.models.motive_location import MotiveLocationObservation as Observation
from app.security.models import Permission
from app.security.service import SecurityService
from app.services.location_evidence import utc

PERMISSION = Permission.MOTIVE_FLEET_READ
MAX_FLEET_ROWS = 1000
RECENT_HOURS = 36


class FleetInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


FLEET_TOOL = Tool(
    name="get_motive_fleet_snapshot",
    title="Read Motive fleet location coverage",
    description=(
        "Returns aggregate vehicle counts and timestamped location coverage from Polaris's saved Motive observations, "
        "not a live GPS query. No drivers, truck IDs, individual locations, or raw provider payloads are returned."
    ),
    input_schema=FleetInput.model_json_schema(),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    meta={"securitySchemes": [{"type": "oauth2", "scopes": [PERMISSION.value]}]},
)


class FleetLimitError(ValueError):
    pass


def fleet_result(_arguments, principal):
    SecurityService.require(principal, PERMISSION)
    org = principal.organization_id
    with readonly_session() as session:
        rows = session.execute(
            select(Vehicle.status, Observation.signal_status, Observation.location_observed_at)
            .select_from(Vehicle)
            .outerjoin(Observation, and_(Observation.vehicle_id == Vehicle.id, Observation.organization_id == org))
            .where(Vehicle.organization_id == org, Vehicle.provider == "motive")
            .limit(MAX_FLEET_ROWS + 1)
        ).all()

    if len(rows) > MAX_FLEET_ROWS:
        raise FleetLimitError
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=RECENT_HOURS)
    active = inactive = recent = older = unavailable = 0
    latest = None
    for raw_status, signal, value in rows:
        status = " ".join((raw_status or "").strip().casefold().replace("_", " ").replace("-", " ").split())
        if status in {"inactive", "deactivated", "out of service"}:
            inactive += 1
        if status not in {"active", "in service"}:
            continue
        active += 1
        observed_at = utc(value) if value is not None else None
        if signal != "observed" or observed_at is None or observed_at > now:
            unavailable += 1
            continue
        latest = observed_at if latest is None else max(latest, observed_at)
        if observed_at >= cutoff:
            recent += 1
        else:
            older += 1

    result = {
        "status": "success",
        "source": "polaris_saved_motive_observations",
        "vehicles_known": len(rows),
        "vehicles_active": active,
        "vehicles_inactive": inactive,
        "vehicles_unknown_status": len(rows) - active - inactive,
        "active_with_recent_location": recent,
        "active_with_older_location": older,
        "active_without_valid_location": unavailable,
        "latest_active_location_observed_at": latest.isoformat() if latest else None,
        "recent_window_hours": RECENT_HOURS,
    }
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(result))], structured_content=result)
