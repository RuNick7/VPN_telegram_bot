"""Router aggregation for all bot handlers."""

from aiogram import Router

from app.config.settings import settings
from app.handlers import admin, common, support_assist


def get_all_routers() -> list[Router]:
    """Collect and return all application routers."""
    routers = [
        common.router,
        admin.router,
    ]
    # The support account's chats arrive as Business updates from customers,
    # so this router stays outside the admin router and its access check.
    # Registering it is also what adds the Business update types to polling.
    if settings.support_assist_enabled:
        routers.append(support_assist.business_router)
    return routers
