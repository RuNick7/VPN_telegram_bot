"""Router aggregation for all bot handlers."""

from aiogram import Router

from app.config.settings import settings
from app.handlers import admin, common, support_assist


def get_all_routers() -> list[Router]:
    """Collect and return all application routers."""
    routers = [common.router]
    if settings.support_assist_enabled:
        # The support account forwards its customers' messages and presses the
        # buttons on its own cards without being an admin: before the admin
        # router, whose access check would refuse it.
        routers.append(support_assist.support_account_router)
    routers.append(admin.router)
    # The support account's chats arrive as Business updates from customers,
    # so this router stays outside the admin router and its access check.
    # Registering it is also what adds the Business update types to polling.
    if settings.support_assist_enabled:
        routers.append(support_assist.business_router)
    return routers
