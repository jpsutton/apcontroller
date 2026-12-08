"""REST endpoints for radio management (/api/v1/rf/*); see rf_service."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from apctl.rf_service import RfManager

router = APIRouter(prefix="/rf", tags=["rf"])


def _rf(request: Request) -> RfManager:
    return request.app.state.rf


def _cfg(request: Request):
    return request.app.state.store.load()


@router.get("")
async def api_rf(request: Request) -> dict:
    """Radios, who hears whom, foreign networks and the last plan."""
    return _rf(request).overview(_cfg(request))


@router.post("/scan")
async def api_rf_scan(
    request: Request,
    trigger: bool = Query(True, description="Scan now (briefly takes each radio off its channel); false reads cached results"),
    host: list[str] | None = Query(None),
) -> dict:
    mgr = _rf(request)
    if mgr.lock.locked():
        raise HTTPException(409, "A scan or channel change is already running")
    async with mgr.lock:
        results = await mgr.scan(_cfg(request), trigger=trigger, hosts=host)
    return {"results": results}


@router.post("/plan")
async def api_rf_plan(request: Request) -> dict:
    """Compute a channel plan from the last scans (changes nothing on the APs)."""
    mgr = _rf(request)
    if mgr.lock.locked():
        raise HTTPException(409, "A scan or channel change is already running")
    return mgr.make_plan(_cfg(request))


@router.post("/apply")
async def api_rf_apply(request: Request, force: bool = Query(False)) -> dict:
    """Apply the last plan. ``force`` also applies a plan held by hysteresis."""
    mgr = _rf(request)
    cfg = _cfg(request)
    plan = mgr.state().get("plan")
    if not plan:
        raise HTTPException(400, "No plan yet: scan and plan first")
    if force:
        plan = {**plan, "changes": plan.get("proposed", [])}
    if not plan.get("changes") and not plan.get("power"):
        return {"results": []}
    if mgr.lock.locked():
        raise HTTPException(409, "A scan or channel change is already running")
    async with mgr.lock:
        results = await mgr.apply(cfg, plan)
    return {"results": results}
