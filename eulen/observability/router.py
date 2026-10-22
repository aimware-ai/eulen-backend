"""The `/health` and `/health/ready` routes (§25.5).

Deliberately outside `/v1`. §26.1's versioned surface is the product API that clients
consume and that native clients will consume unchanged; these two are platform probes
that a load balancer and a deployment platform call, and versioning them would imply a
compatibility promise to a consumer that does not read OpenAPI. §5.3 already treats
`/health` as one of the two routes exempt from the deny-by-default authorization
dependency, which is the same boundary read from the other side.

Response codes carry the answer, because a platform health check reads the status code
and not the body:

- `/health` is `200` whenever the process can serve a request at all.
- `/health/ready` is `200` when ready and `503` when degraded, so a degraded instance is
  taken out of rotation without anything having to parse JSON. Only a **required**
  dependency failing produces `503`: an advisory one (the inference provider) is reported
  `failing` in the body and does not take a healthy instance out of rotation.
"""

from __future__ import annotations

from fastapi import APIRouter, Response, status
from pydantic import BaseModel, ConfigDict

from eulen.observability.health import (
    DependencyState,
    ReadinessStatus,
    registry,
)

router = APIRouter(tags=["health"])


class LivenessResponse(BaseModel):
    """The `/health` body."""

    model_config = ConfigDict(frozen=True)

    status: str


class ReadinessResponse(BaseModel):
    """The `/health/ready` body.

    `dependencies` maps each registered dependency to one of §25.5's four states. It is
    empty while no phase has registered one, which is the honest report for a service
    that has no dependencies rather than a stand-in for one.
    """

    model_config = ConfigDict(frozen=True)

    status: ReadinessStatus
    dependencies: dict[str, DependencyState]


@router.get("/health", summary="Liveness")
async def liveness() -> LivenessResponse:
    """Report that the process is running.

    Checks nothing. A liveness probe that consulted a dependency would restart a healthy
    process because something downstream was slow, which is the opposite of what it is
    for.
    """
    return LivenessResponse(status="alive")


@router.get(
    "/health/ready",
    summary="Dependency readiness",
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse}},
)
async def readiness(response: Response) -> ReadinessResponse:
    """Report one state per registered dependency, and the aggregate."""
    states = await registry.evaluate()
    readiness_status = registry.aggregate(states)
    if readiness_status is ReadinessStatus.DEGRADED:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(status=readiness_status, dependencies=states)
