"""Lazy compatibility access to the CLI module for extracted components."""

from typing import TYPE_CHECKING, Any


class _CliProxy:
    def __getattr__(self, name: str) -> Any:
        from core import cli

        return getattr(cli, name)

    def __setattr__(self, name: str, value: Any) -> None:
        from core import cli

        setattr(cli, name, value)


if TYPE_CHECKING:
    from core import cli
else:
    cli = _CliProxy()

__all__ = ["cli"]
