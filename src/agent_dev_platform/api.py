from __future__ import annotations

from typing import Any

try:
    from fastapi import FastAPI, HTTPException
except ImportError as exc:  # pragma: no cover - exercised only without dependencies installed.
    raise RuntimeError("FastAPI is required to run the HTTP API. Install project dependencies first.") from exc

from agent_dev_platform.config import load_settings
from agent_dev_platform.control_service import ControlService


def create_app() -> FastAPI:
    settings = load_settings()
    service = ControlService.sqlite(settings.db_path, settings.scripts_dir)
    app = FastAPI(title="Agent Dev Platform", version="0.1.0")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return service.health()

    @app.post("/projects")
    def create_project(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return service.create_project(payload)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/tasks")
    def create_task(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return service.create_task(payload)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/tasks/{task_id}")
    def get_task(task_id: str) -> dict[str, Any]:
        try:
            return service.get_task(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/test-jobs")
    def create_test_job(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return service.create_test_job(payload)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/test-jobs/{job_id}/callback")
    def test_job_callback(job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return service.receive_test_callback(job_id, payload)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app


app = create_app()
