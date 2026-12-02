"""Public Web Answer input, matching the managed connector's v1.1 contract."""

import re
from datetime import datetime, time, timezone

from pydantic import BaseModel, ConfigDict, Field, model_validator

from adp_tools.search_input import DOMAIN


class AnswerDomainFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include: list[str] | None = Field(default=None, min_length=1, max_length=50)
    exclude: list[str] | None = Field(default=None, min_length=1, max_length=50)

    @model_validator(mode="after")
    def validate_domains(self):
        if any(len(domain) > 253 or not re.fullmatch(DOMAIN, domain)
               for domain in (self.include or []) + (self.exclude or [])):
            raise ValueError("Invalid domain")
        return self


class AnswerPublishedDateFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None

    @model_validator(mode="after")
    def validate_dates(self):
        bounds = []
        for value, end in ((self.from_, False), (self.to, True)):
            if value is None:
                bounds.append(None)
                continue
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})?)?", value):
                raise ValueError("Date must be ISO-8601")
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if len(value) == 10 and end:
                parsed = datetime.combine(parsed.date(), time.max)
            bounds.append(parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed)
        if all(bound is not None for bound in bounds) and bounds[0] > bounds[1]:
            raise ValueError("Inverted date range")
        return self


class AnswerFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domainFilter: AnswerDomainFilter | None = None
    publishedDateFilter: AnswerPublishedDateFilter | None = None


class AnswerLocation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    country: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")


class AnswerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=30000)
    filters: AnswerFilters | None = None
    userLocation: AnswerLocation | None = None

    @model_validator(mode="after")
    def validate_query(self):
        if not self.query.strip():
            raise ValueError("Empty answer query")
        return self


def gateway_answer_arguments(arguments):
    """Omit nullable public options from the Gateway's object-only wire schema.

    Keep original request arguments for admission and recovery; this projection
    applies only to the signed provider payload and its native binding check.
    """
    identity = {key: arguments[key] for key in ("execution_id", "request_id") if key in arguments}
    question = AnswerInput.model_validate({key: value for key, value in arguments.items() if key not in identity})
    return {**question.model_dump(exclude_none=True, exclude_defaults=True, by_alias=True), **identity}
