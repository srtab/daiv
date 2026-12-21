from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, ClassVar

from codebase.base import Scope

if TYPE_CHECKING:
    from django.utils.functional import Promise


class SlashCommand(ABC):
    """
    Base class for slash commands.
    """

    command: str
    scopes: list[Scope]
    description: str | Promise

    resets_thread: ClassVar[bool] = False
    """When ``True``, the middleware will drop the conversation history from agent state on
    return — required because deleting the Redis checkpoint alone is undone when the same
    turn writes its final checkpoint back under the same ``thread_id``."""

    reads_repository: ClassVar[bool] = False
    """When ``True``, a sandbox run starts its sandbox for the command as for any turn, so what building the agent
    reads from the repository (its subagents) is there. Otherwise the command runs without one."""

    def __init__(self, *, scope: Scope, repo_id: str, bot_username: str | None = None):
        self.scope = scope
        self.repo_id = repo_id
        self.bot_username = bot_username

    @property
    def command_to_invoke(self) -> str:
        """
        Get the command to activate the action.
        """
        return f"/{self.command}"

    @property
    def need_mention(self) -> bool:
        """
        Check if the command needs to be mentioned.
        """
        return bool(self.scope != Scope.GLOBAL and self.bot_username)

    def help(self) -> str:
        """
        Get the help message for the command.
        """
        return f"| `{self.command_to_invoke}` | {self.description} |"

    @abstractmethod
    async def execute_for_agent(self, *, args: str, **kwargs) -> str:
        """
        Execute the slash command for agent middleware, writing its reply in the active language.

        This method should be implemented by subclasses to return a result content
        instead of side-effecting via client calls.

        Args:
            args: Additional parameters from the command.
            **kwargs: Additional keyword arguments.

        Returns:
            The result content.
        """
        raise NotImplementedError("execute_for_agent is not implemented")
