"""Connection checks for configured Cloudbeds properties."""
from fastapi import APIRouter, Depends, HTTPException

from api_dependencies import require_user
from pms_cache import cache
from pms_config import authorized_property, properties

router = APIRouter()


@router.get("/integrations/cloudbeds/connection")
def cloudbeds_connection(property_id: str | None = None, user=Depends(require_user)):
    if property_id is None:
        allowed = [p.id for p in properties().values() if p.provider == "cloudbeds"
                   and user["email"].lower() in p.emails]
        if len(allowed) != 1:
            raise HTTPException(404, "Select an accessible Cloudbeds property.")
        property_id = allowed[0]
    prop = authorized_property(property_id, user)
    if prop.provider != "cloudbeds":
        raise HTTPException(404, "Cloudbeds property not found.")
    cache().adapter(prop).validate_connection()
    return {"status": "connected", "provider": "Cloudbeds", "property_id": prop.id, "property_name": prop.name}
