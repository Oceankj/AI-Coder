"""Field constraints shared by model output and tool input schemas."""

from typing import Annotated

from pydantic import Field


NonBlankText = Annotated[str, Field(pattern=r"\S")]
