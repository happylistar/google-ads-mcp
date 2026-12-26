
"""Milesub campaign controls; require validation and explicit user approval."""

from typing import Literal
import math
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from ads_mcp import propose_and_confirm as pac, utils

campaign_controls_mcp = FastMCP("campaign_controls")


@campaign_controls_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def update_campaign_control(
    customer_id: str,
    campaign_id: str,
    field: Literal["status", "daily_budget_micros", "target_roas"],
    value: str,
    login_customer_id: str | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Update one campaign field. Budget is in account currency micros.
    First validate, show before/after, obtain explicit owner approval, then
    repeat identical arguments with validate_only=False and returned checksum.
    Shared budgets and removed campaigns are not supported.
    """
    cid = utils.clean_customer_id(customer_id)
    if (
        cid != "8201404543"
        or not campaign_id.isascii()
        or not campaign_id.isdigit()
    ):
        raise ToolError("Unsupported account or campaign ID")
    client = utils.get_googleads_client(login_customer_id=login_customer_id)
    search = utils.get_googleads_service_from_client(
        client, "GoogleAdsService"
    )

    def read():
        rows = list(
            search.search(
                customer_id=cid,
                query=(
                    "SELECT campaign.id, campaign.name, campaign.status, "
                    "campaign_budget.resource_name, campaign_budget.amount_micros, "
                    "campaign_budget.explicitly_shared, customer.currency_code, "
                    "campaign.bidding_strategy, campaign.bidding_strategy_type, "
                    "campaign.maximize_conversion_value.target_roas, campaign.target_roas.target_roas "
                    "FROM campaign WHERE campaign.id = " + campaign_id
                ),
            )
        )
        if len(rows) != 1:
            raise ToolError("Campaign not uniquely found")
        return rows[0]

    row = read()
    if row.campaign.status.name == "REMOVED":
        raise ToolError("Removed campaign")
    if field == "status":
        if value not in ("ENABLED", "PAUSED"):
            raise ToolError("Only ENABLED and PAUSED supported")
        old = row.campaign.status.name
        op = client.get_type("CampaignOperation")
        op.update.resource_name = f"customers/{cid}/campaigns/{campaign_id}"
        op.update.status = getattr(client.enums.CampaignStatusEnum, value)
        op.update_mask.paths.append("status")
        request = client.get_type("MutateCampaignsRequest")
        service = utils.get_googleads_service_from_client(
            client, "CampaignService"
        )
        mutate = service.mutate_campaigns
    elif field == "daily_budget_micros":
        if row.campaign_budget.explicitly_shared:
            raise ToolError("Shared budget is not supported")
        if (
            not value.isascii()
            or not value.isdigit()
            or not 0 < int(value) < 2**63
        ):
            raise ToolError("Budget must be positive integer micros")
        old = str(row.campaign_budget.amount_micros)
        op = client.get_type("CampaignBudgetOperation")
        op.update.resource_name = row.campaign_budget.resource_name
        op.update.amount_micros = int(value)
        op.update_mask.paths.append("amount_micros")
        request = client.get_type("MutateCampaignBudgetsRequest")
        service = utils.get_googleads_service_from_client(
            client, "CampaignBudgetService"
        )
        mutate = service.mutate_campaign_budgets
    elif field == "target_roas":
        if row.campaign.bidding_strategy:
            raise ToolError("Portfolio bidding strategy not supported")
        strategy = row.campaign.bidding_strategy_type.name
        if strategy not in ("MAXIMIZE_CONVERSION_VALUE", "TARGET_ROAS"):
            raise ToolError("Existing value-based bidding strategy required")
        try:
            target = float(value)
        except ValueError:
            raise ToolError("ROAS must be a ratio, e.g. 4.0 for 400%")
        if not math.isfinite(target) or target <= 0:
            raise ToolError("ROAS must be positive and finite")
        attr = strategy.lower()
        old = str(getattr(row.campaign, attr).target_roas)
        value = str(target)
        op = client.get_type("CampaignOperation")
        op.update.resource_name = f"customers/{cid}/campaigns/{campaign_id}"
        getattr(op.update, attr).target_roas = target
        op.update_mask.paths.append(attr + ".target_roas")
        request = client.get_type("MutateCampaignsRequest")
        service = utils.get_googleads_service_from_client(
            client, "CampaignService"
        )
        mutate = service.mutate_campaigns
    else:
        raise ToolError("Unsupported field")
    if old == value:
        raise ToolError("No change required")
    request.customer_id = cid
    request.operations.append(op)
    payload = {
        "tool": "update_campaign_control",
        "campaign_id": campaign_id,
        "field": field,
        "old": old,
        "value": value,
        "login_customer_id": login_customer_id,
        "operation": op,
    }
    items = pac.build_change_items(
        "UPDATE",
        "Campaign",
        row.campaign.name,
        {field: value, "Currency": row.customer.currency_code},
        {field: old},
    )

    def validate():
        request.validate_only = True
        mutate(request=request)

    def read_value(current):
        if field == "status":
            return current.campaign.status.name
        if field == "target_roas":
            if (
                current.campaign.bidding_strategy
                or current.campaign.bidding_strategy_type.name != strategy
            ):
                raise ToolError("Bidding strategy changed")
            return str(getattr(current.campaign, attr).target_roas)
        return str(current.campaign_budget.amount_micros)

    def commit():
        validate()
        current = read()
        actual = read_value(current)
        if actual != old or (
            field == "daily_budget_micros"
            and (
                current.campaign_budget.explicitly_shared
                or current.campaign_budget.resource_name
                != row.campaign_budget.resource_name
            )
        ):
            raise ToolError("State changed; validate again")
        request.validate_only = False
        mutate(request=request)
        try:
            after = read()
            actual = read_value(after)
        except Exception:
            return "Mutation submitted; readback failed. Do not retry before checking state."
        return f"Mutation submitted. Readback: {actual}; expected: {value}."

    return pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=payload,
        change_items=items,
        validate_fn=validate,
        commit_fn=commit,
    )
