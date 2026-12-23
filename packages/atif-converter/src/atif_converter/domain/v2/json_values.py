# SPDX-License-Identifier: Apache-2.0

"""A parsed JSON value read as one of JSON's two containers.

A transcript record is whatever its line parsed to, so the emitters hold it
as ``Any`` and ask what it is before they read it. These two functions are
that question with a typed answer: the value itself when it is the container
asked for, else ``None``. The members stay ``Any``; only the container's kind
is known, which is all a caller needs to index or iterate it.
"""

from __future__ import annotations

from typing import Any


def json_object(value: object) -> dict[str, Any] | None:
    """``value`` when it is a JSON object."""
    return value if isinstance(value, dict) else None


def json_array(value: object) -> list[Any] | None:
    """``value`` when it is a JSON array."""
    return value if isinstance(value, list) else None


__all__ = ["json_array", "json_object"]
