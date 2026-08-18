from __future__ import annotations

from typing import Any
import hmac

try:
    from fastapi import FastAPI, HTTPException, Request
except ImportError as exc:  # pragma: no cover - exercised only without dependencies installed.
    raise RuntimeError("FastAPI is required to run the HTTP API. Install project dependencies first.") from exc

from agent_dev_platform.config import load_settings
from agent_dev_platform.control_service import ControlService
from agent_dev_platform.interfaces.daemon import read_secure_token


def create_app() -> FastAPI:
    settings = load_settings()
    service = ControlService.sqlite(settings.db_path, settings.scripts_dir)
    app = FastAPI(title="Agent Dev Platform", version="0.1.0")

    def require_loopback(request: Request) -> None:
        client_host = request.client.host if request.client is not None else ""
        if client_host not in {"127.0.0.1", "::1", "localhost"}:
            raise HTTPException(status_code=403, detail="local API access required")

    def require_auth(request: Request) -> None:
        require_loopback(request)
        try:
            token = read_secure_token(settings.token_path, allowed_dir=settings.data_dir)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail="authenticated daemon endpoint is required") from exc
        supplied = request.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied, f"Bearer {token}"):
            raise HTTPException(status_code=401, detail="valid local bearer token is required")

    @app.get("/health")
    def health(request: Request) -> dict[str, Any]:
        require_auth(request)
        return service.health()

    @app.post("/projects")
    def create_project(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        require_auth(request)
        try:
            return service.create_project(payload)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/tasks")
    def create_task(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        require_auth(request)
        try:
            return service.create_task(payload)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/tasks/{task_id}")
    def get_task(request: Request, task_id: str) -> dict[str, Any]:
        require_auth(request)
        try:
            return service.get_task(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/test-jobs")
    def create_test_job(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        require_auth(request)
        try:
            return service.create_test_job(payload)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/test-jobs/{job_id}/callback")
    def test_job_callback(request: Request, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        require_auth(request)
        try:
            return service.receive_test_callback(job_id, payload)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app


app = create_app()
