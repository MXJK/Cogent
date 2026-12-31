"""Trajectory eval endpoints.

Runs are started by a person and execute in the background, because a run
against a real provider spends money and takes minutes. The page polls the run
detail while it is in progress.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from ai_agent_platform.core import Settings, require_local_capability
from ai_agent_platform.evaluation.pricing import load_price_table
from ai_agent_platform.evaluation.service import (
    EvalRunInProgressError,
    EvalRunNotFoundError,
    EvalService,
)
from ai_agent_platform.schemas.evals import (
    EvalBaselineResponse,
    EvalCatalogueResponse,
    EvalCompareRequest,
    EvalProviderResponse,
    EvalRunDetailResponse,
    EvalRunListResponse,
    EvalRunStartRequest,
    EvalRunSummaryResponse,
)


SUPPORTED_PROVIDERS = frozenset(
    {
        "anthropic",
        "deepseek",
        "doubao",
        "fake",
        "glm",
        "google",
        "minimax",
        "openai",
    }
)


def create_evals_router(
    eval_service: EvalService | None,
    model_registry: object | None = None,
    *,
    settings: Settings | None = None,
) -> APIRouter:
    def _eval_guard(request: Request) -> None:
        if settings is not None and settings.auth_mode == "tenant_token":
            require_local_capability(
                request,
                settings,
                detail="evaluation runs require platform administrator privileges",
            )

    router = APIRouter(dependencies=[Depends(_eval_guard)])

    def _service() -> EvalService:
        if eval_service is None:
            raise HTTPException(
                status_code=503,
                detail="evaluation is not available in this runtime",
            )
        return eval_service

    @router.get("/evals/catalogue", response_model=EvalCatalogueResponse)
    def catalogue(suite_id: str = "") -> EvalCatalogueResponse:
        service = _service()
        try:
            payload = service.catalogue(suite_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        providers = service.available_providers()
        baselines = [
            EvalBaselineResponse.from_domain(baseline)
            for item in providers
            if (
                baseline := service.get_baseline(
                    item["provider"],
                    item["model"],
                    payload["suite_id"],
                    payload["evaluator_version"],
                    payload["schema_version"],
                )
            )
            is not None
        ]
        return EvalCatalogueResponse(
            **payload,
            metric_directions=_metric_directions(),
            active_run_id=service.active_run_id,
            baselines=baselines,
            providers=[
                EvalProviderResponse(**item)
                for item in providers
            ],
        )

    @router.post(
        "/evals/runs",
        response_model=EvalRunSummaryResponse,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def start_run(request: EvalRunStartRequest) -> EvalRunSummaryResponse:
        service = _service()
        provider = request.provider.strip().lower()
        if provider not in SUPPORTED_PROVIDERS:
            raise HTTPException(
                status_code=400,
                detail=f"unsupported provider: {request.provider}",
            )
        try:
            record = service.start_run(
                provider=provider,
                **request.model_dump(exclude={"provider", "model"}),
                model=request.model.strip(),
            )
        except EvalRunInProgressError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return EvalRunSummaryResponse.from_domain(record)

    @router.get("/evals/runs", response_model=EvalRunListResponse)
    def list_runs(
        provider: str | None = None,
        limit: int = Query(default=20, ge=1, le=100),
    ) -> EvalRunListResponse:
        service = _service()
        records = service.list_runs(provider=provider, limit=limit)
        return EvalRunListResponse(
            runs=[EvalRunSummaryResponse.from_domain(item) for item in records],
            active_run_id=service.active_run_id,
        )

    @router.get("/evals/runs/{run_id}", response_model=EvalRunDetailResponse)
    def get_run(run_id: str) -> EvalRunDetailResponse:
        service = _service()
        try:
            record = service.get_run(run_id)
        except EvalRunNotFoundError as exc:
            raise HTTPException(status_code=404, detail="eval run not found") from exc
        return EvalRunDetailResponse.from_domain(record)

    @router.post("/evals/runs/{run_id}/cancel", status_code=202, response_model=EvalRunSummaryResponse)
    def cancel_run(run_id: str):
        try:
            return EvalRunSummaryResponse.from_domain(_service().cancel(run_id))
        except EvalRunNotFoundError as exc:
            raise HTTPException(status_code=404, detail="eval run not found") from exc

    @router.post("/evals/runs/{run_id}/compare")
    def compare_run(run_id: str, request: EvalCompareRequest):
        try:
            return _service().compare(run_id, request.reference_run_id, variable=request.variable)
        except EvalRunNotFoundError as exc:
            raise HTTPException(status_code=404, detail="eval run not found") from exc

    @router.get("/evals/pricing")
    def pricing():
        return load_price_table().as_dict()

    @router.get("/evals/runs/{run_id}/report")
    def experiment_report(
        run_id: str,
        k: int = Query(default=3, ge=1, le=10),
        use_price_table: bool = Query(default=False),
    ):
        try:
            return _service().report(run_id, k=k, use_price_table=use_price_table)
        except EvalRunNotFoundError as exc:
            raise HTTPException(status_code=404, detail="eval run not found") from exc

    @router.get("/evals/runs/{run_id}/trials/{trial_id}/artifact")
    def get_artifact(run_id: str, trial_id: str):
        try:
            return _service().get_artifact(run_id, trial_id)
        except EvalRunNotFoundError as exc:
            raise HTTPException(status_code=404, detail="eval run not found") from exc

    @router.get("/evals/runs/{run_id}/trials/{trial_id}/grades")
    def list_grades(run_id: str, trial_id: str):
        try:
            return _service().list_grades(run_id, trial_id)
        except EvalRunNotFoundError as exc:
            raise HTTPException(status_code=404, detail="eval run not found") from exc

    @router.post("/evals/runs/{run_id}/trials/{trial_id}/grades")
    def regrade(run_id: str, trial_id: str):
        try:
            return _service().regrade(run_id, trial_id)
        except EvalRunNotFoundError as exc:
            raise HTTPException(status_code=404, detail="eval run not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/evals/cleanup")
    def retry_cleanup():
        return {"cleanup_complete": _service().recover()}

    @router.post(
        "/evals/runs/{run_id}/baseline",
        response_model=EvalBaselineResponse,
    )
    def pin_baseline(
        run_id: str,
        force: bool = Query(default=False),
    ) -> EvalBaselineResponse:
        service = _service()
        try:
            baseline = service.pin_baseline(run_id, force=force)
        except EvalRunNotFoundError as exc:
            raise HTTPException(status_code=404, detail="eval run not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return EvalBaselineResponse.from_domain(baseline)

    return router


def _metric_directions() -> dict[str, str]:
    from ai_agent_platform.evaluation.models import METRIC_DIRECTIONS

    return dict(METRIC_DIRECTIONS)
