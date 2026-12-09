"""Admin router aggregation."""

from aiogram import Router

from app.handlers import support_assist
from app.handlers.admin import broadcast, gifts, hosts_quick, menu, payments, promo, support, users
from app.middlewares import AdminAccessMiddleware

router = Router(name="admin")

# Authorization for every admin handler lives here, not in the handlers. Both
# observers are needed: aiogram dispatches Messages and CallbackQueries through
# separate chains, so registering one leaves the other unguarded.
router.message.middleware(AdminAccessMiddleware())
router.callback_query.middleware(AdminAccessMiddleware())

# First, so a reply to a support ticket is taken as an answer even while
# another admin form is half filled in -- see handlers/admin/support.py.
router.include_router(support.router)
# Second for the same reason: a reply to a reply-draft card is an answer to a
# customer of the support account. Its Business half is not here -- see
# app/bot/routers.py.
router.include_router(support_assist.router)
router.include_router(menu.router)
router.include_router(users.router)
router.include_router(promo.router)
router.include_router(broadcast.router)
router.include_router(hosts_quick.router)
router.include_router(gifts.router)
router.include_router(payments.router)
