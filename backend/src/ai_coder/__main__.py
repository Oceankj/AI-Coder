"""Run the playlist generation workflow from the command line."""

import argparse
import asyncio

from ai_coder.llm.errors import LLMError
from ai_coder.orchestration import run


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate a playlist implementation and check it against the locked tests.")
    parser.add_argument("prompt", help="The original user request.")
    args = parser.parse_args()
    try:
        result = asyncio.run(run(args.prompt))
    except LLMError as error:
        parser.exit(1, f"{error.code}: {error}\n")
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    print(result.model_dump_json(by_alias=True, indent=2))
    if result.status != "completed":
        parser.exit(1)


if __name__ == "__main__":
    main()
