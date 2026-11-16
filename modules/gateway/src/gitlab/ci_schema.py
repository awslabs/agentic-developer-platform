"""The small public Product CI configuration contract."""

from pydantic import BaseModel, ConfigDict, Field, field_validator


class CiSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    environments: list[str] = Field(default_factory=list, max_length=200)

    @field_validator("environments")
    @classmethod
    def distinct(cls, value):
        if len(set(value)) != len(value) or any(not item or len(item) > 80 for item in value):
            raise ValueError("Select distinct Product environments")
        return value
