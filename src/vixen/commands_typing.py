"""Typed alias for `discord.ext.commands.hybrid_command`.

discord.py types the decorator's callback as a Union of two `Concatenate`
callables (with and without a cog `self`). mypy can't solve that union for
a cog method and reports "expected def (Never, Never, ...)" on every
`@commands.hybrid_command` inside a Cog. This module re-exports the very
same decorator at runtime; only the type checker sees the narrower,
cog-method-only signature below.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from discord.ext import commands

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine
    from typing import Any, Concatenate, ParamSpec, TypeVar

    from discord import app_commands

    CogT = TypeVar("CogT", bound=commands.Cog)
    P = ParamSpec("P")
    T = TypeVar("T")

    def hybrid_command(
        name: str | app_commands.locale_str = ...,
        *,
        with_app_command: bool = True,
        **attrs: Any,
    ) -> Callable[
        [Callable[Concatenate[CogT, commands.Context[Any], P], Coroutine[Any, Any, T]]],
        commands.HybridCommand[CogT, P, T],
    ]: ...

else:
    hybrid_command = commands.hybrid_command

__all__ = ["hybrid_command"]
