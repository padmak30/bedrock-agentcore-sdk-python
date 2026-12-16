"""Tool name selection for ``include`` / ``exclude``."""

from typing import Iterable, Optional


def select_names(all_names: list[str], include: Optional[Iterable[str]], exclude: Optional[Iterable[str]]) -> list[str]:
    """Return the tool names to expose, in ``all_names`` order.

    Raises:
        ValueError: If both ``include`` and ``exclude`` are given, or either names an unknown tool.
    """
    if include is not None and exclude is not None:
        raise ValueError("Pass either include or exclude, not both")
    chosen = set(include if include is not None else exclude or ())
    unknown = sorted(chosen - set(all_names))
    if unknown:
        raise ValueError(f"Unknown tool names: {', '.join(unknown)}. Available: {', '.join(all_names)}")
    if include is not None:
        return [name for name in all_names if name in chosen]
    return [name for name in all_names if name not in chosen]
