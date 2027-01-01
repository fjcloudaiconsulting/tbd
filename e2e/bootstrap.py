"""Create the spec's user. smoke.spec.ts pipes this into the backend container (`python -`).

Not POST /register: it is limited per client address, and behind nginx every caller shares one. The user is what a
finished sign-up leaves behind, an ordinary owner and not a superadmin, past the first-run wizard. Only this
precondition is written behind the API. The spec creates its data over HTTP.
"""

import asyncio
import os

from app._time import utcnow_naive
from app.database import async_session, engine
from app.models.user import Role, User
from app.routers.auth import _create_org_with_defaults
from app.security import hash_password
from app.services import subscription_service


async def main() -> None:
    username = os.environ["E2E_USERNAME"]
    async with async_session() as db:
        org = await _create_org_with_defaults(db, os.environ["E2E_ORG_NAME"], username=username)
        db.add(
            User(
                org_id=org.id,
                username=username,
                email=f"{username}@example.com",
                first_name=os.environ["E2E_FIRST_NAME"],
                password_hash=hash_password(os.environ["E2E_PASSWORD"]),
                role=Role.OWNER,
                email_verified=True,
                onboarded_at=utcnow_naive(),
            )
        )
        await subscription_service.create_trial(db, org.id)
        await db.commit()
    await engine.dispose()


asyncio.run(main())
