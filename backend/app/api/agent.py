"""Owner-only review operations, not part of the agent's tool inventory."""
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from ..agent import workflows
from ..agent.policy import Blocked
from .access import agent_token

router = APIRouter(prefix="/api/agent/workflows")


class Approval(BaseModel):
    model_config = {"extra": "forbid"}
    expected_updated_at: str


def _owner_request(fn, *args) -> dict:
    if not agent_token():
        raise HTTPException(404, "MCP disabled.")
    try:
        return fn(*args)
    except Blocked as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("")
def list_workflows(status: str = "", limit: int = Query(default=30, ge=1, le=100)):
    return _owner_request(workflows.list_workflows, status, limit)


@router.get("/{workflow_id}")
def review_workflow(workflow_id: str):
    return _owner_request(workflows.owner_review, workflow_id)


@router.post("/{workflow_id}/approve", status_code=202)
def approve_workflow(workflow_id: str, body: Approval, request: Request):
    return _owner_request(workflows.approve, request.app.state, workflow_id, body.expected_updated_at)


@router.post("/{workflow_id}/cancel")
def cancel_workflow(workflow_id: str, request: Request):
    return _owner_request(workflows.cancel, request.app.state, workflow_id)
