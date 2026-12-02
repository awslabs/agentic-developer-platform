"""Hold cited Product claims until their source authority has been rechecked."""

import json
from contextlib import aclosing, asynccontextmanager

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from pydantic import ValidationError

from src.agentauth.chat_answer_evidence import ProductAnswerEvidence
from src.agentauth.chat_capability import ChatAuthorizationRefusedError, ChatAuthorizationUnavailableError
from src.agentauth.chat_platform_tools import bound_product, owner_tools
from src.orchestration.chat_data_migration import _owns_context_row
from src.shared.database_agent_context import get_agent_context_db
from src.shared.identity.product_authority import stored_product_actor


def _provenance_header(authority, launch):
    try:
        header = authority.context_table.get_item(
            Key={"PK": f"session#{launch.session_id}", "SK": "header"},
            ConsistentRead=True,
        ).get("Item")
    except (BotoCoreError, ClientError) as error:
        raise ChatAuthorizationUnavailableError("Product provenance unavailable") from error
    if not header or not _owns_context_row(header, (launch.tenant_id, launch.team_id, launch.user_id)):
        raise ChatAuthorizationRefusedError("Product provenance scope changed")
    return header


def _retained_answer(header):
    if "productAnswerProvenance" not in header:
        return None
    try:
        return ProductAnswerEvidence.model_validate_json(header["productAnswerProvenance"])
    except (ValidationError, TypeError) as error:
        raise ChatAuthorizationUnavailableError("Product provenance invalid") from error


def _combine_answers(retained, answer):
    if retained is None:
        return answer
    view = answer.architecture_view or retained.architecture_view
    if answer.architecture_view and retained.architecture_view and answer.architecture_view.product_id != retained.architecture_view.product_id:
        raise ChatAuthorizationRefusedError("Product architecture scope changed")
    claims = {}
    for cited in (retained, answer):
        for claim in cited.sections[0].claims:
            document = claim.model_dump(exclude_unset=True)
            claims[json.dumps(document, sort_keys=True)] = document
    try:
        return ProductAnswerEvidence.model_validate(
            {
                **({"architecture_view": view.model_dump()} if view else {}),
                "sections": [{"claims": list(claims.values())}],
                "coverage": {"status": "complete"},
                "truncation": {"truncated": False},
            }
        )
    except ValidationError as error:
        raise HTTPException(409, detail={"error": "product_context_limit", "message": "Start a new chat to consult more Product evidence"}) from error


def retained_product_answer(authority, launch):
    """Keep every source that can survive in history, summaries or the persistent loop fenced."""
    return _retained_answer(_provenance_header(authority, launch))


def retain_product_answer(authority, launch, result):
    """Retain bounded provenance for scoped model input and tool results before release."""
    try:
        answer = ProductAnswerEvidence.model_validate(result)
    except ValidationError as error:
        raise ChatAuthorizationUnavailableError("Product evidence invalid") from error
    for _attempt in range(3):
        header = _provenance_header(authority, launch)
        combined = _combine_answers(_retained_answer(header), answer)
        encoded = combined.model_dump_json(exclude_unset=True)
        values = {":answer": encoded, ":tenant": launch.tenant_id, ":team": launch.team_id, ":user": launch.user_id}
        unchanged = "attribute_not_exists(productAnswerProvenance)"
        if "productAnswerProvenance" in header:
            unchanged = "productAnswerProvenance = :previous"
            values[":previous"] = header["productAnswerProvenance"]
        try:
            authority.context_table.update_item(
                Key={"PK": header["PK"], "SK": "header"},
                UpdateExpression="SET productAnswerProvenance = :answer",
                ConditionExpression=f"orgId = :tenant AND tenantId = :tenant AND teamId = :team AND ownerUserId = :user AND {unchanged}",
                ExpressionAttributeValues=values,
            )
            return
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                continue
            raise ChatAuthorizationUnavailableError("Product provenance unavailable") from error
        except BotoCoreError as error:
            raise ChatAuthorizationUnavailableError("Product provenance unavailable") from error
    raise ChatAuthorizationUnavailableError("Product provenance changed concurrently")


@asynccontextmanager
async def product_answer_release(authority, launch, db, answer):
    from src.knowledge.product_explain import verify_answer_current

    try:
        tools = await owner_tools(db, authority.store, launch)
        if "knowledge___explain" not in tools.offered:
            raise ChatAuthorizationRefusedError("Product explain permission changed")
        product_id = await bound_product(db, launch, tools.owner_id)
        if product_id is None:
            raise ChatAuthorizationRefusedError("Product chat scope changed")
        actor = await stored_product_actor(db, user_id=tools.owner_id, tenant_id=launch.tenant_id)
        async with aclosing(get_agent_context_db()) as sessions:
            context_db = await anext(sessions)
            await verify_answer_current(answer, context_db, db, actor, product_id)
            yield
    except HTTPException as error:
        if error.status_code in (403, 404):
            raise ChatAuthorizationRefusedError("Product evidence is no longer available") from None
        raise ChatAuthorizationUnavailableError("Product evidence check unavailable") from None
