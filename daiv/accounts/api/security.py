from ninja.security import HttpBearer

from accounts.models import APIKey, User


class AuthBearer(HttpBearer):
    """
    Authentication class for the API using API keys.
    """

    async def authenticate(self, request, token: str | None) -> User | None:
        if token is None:
            return None

        api_key = await APIKey.objects.get_active_key(token)
        return api_key.user if api_key else None
