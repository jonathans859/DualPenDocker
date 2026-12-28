from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from server.app import modification_service, share_service
from server.app.auth import require_member
from server.app.db import get_db
from server.app.schemas import RecentModificationEntry

# Members only: guests can edit (and so are recorded), but they only have access
# to one document, so an app-wide list is not theirs to see.
router = APIRouter(tags=["modifications"], dependencies=[Depends(require_member)])


@router.get("/recent-modifications", response_model=list[RecentModificationEntry])
async def get_recent_modifications(db: AsyncSession = Depends(get_db)):
    return await modification_service.list_recent(db, share_service.trash_folder_name())
