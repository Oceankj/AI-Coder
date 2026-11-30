"""Field constraints shared by model output and tool input schemas."""

from typing import Annotated

from pydantic import Field


NonBlankText = Annotated[str, Field(pattern=r"\S")]


def require_one_field(schema, _model, **choices):
    """Express alternatives as complete, closed objects for provider strict mode."""
    properties = schema.pop("properties")
    required = schema.pop("required", [])
    object_type = schema.pop("type")
    additional = schema.pop("additionalProperties")
    schema["anyOf"] = [
        {
            "type": object_type,
            "properties": {**properties, field: constraint(properties[field])},
            "required": required if field in required else [*required, field],
            "additionalProperties": additional,
        }
        for field, constraint in choices.items()
    ]


def nonempty_array(schema):
    return {**schema, "minItems": 1}


def nonnullable(schema):
    return next(option for option in schema["anyOf"] if option.get("type") != "null")
