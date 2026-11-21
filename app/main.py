"""Model-serving API.

The container refuses to report ready unless the model artifact's sha256
matches its metadata, so a corrupt or tampered artifact can never pass the
pipeline's smoke tests and reach traffic.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

import joblib
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("model-service")


class ModelBundle:
    def __init__(self, model, metadata: dict):
        self.model = model
        self.metadata = metadata

    @classmethod
    def load(cls, model_dir: Path) -> ModelBundle:
        metadata = json.loads((model_dir / "metadata.json").read_text())
        model_bytes = (model_dir / "model.joblib").read_bytes()
        actual = hashlib.sha256(model_bytes).hexdigest()
        if actual != metadata["sha256"]:
            raise RuntimeError(f"model integrity check failed: {actual} != {metadata['sha256']}")
        return cls(joblib.load(model_dir / "model.joblib"), metadata)


class PredictRequest(BaseModel):
    features: List[float] = Field(..., min_length=4, max_length=4, examples=[[5.1, 3.5, 1.4, 0.2]])


class PredictResponse(BaseModel):
    prediction: str
    probabilities: dict
    model_version: str


def create_app(model_dir: Optional[str] = None) -> FastAPI:
    directory = Path(model_dir or os.environ.get("MODEL_DIR", "artifacts"))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.bundle = None
        app.state.load_error = None
        try:
            app.state.bundle = ModelBundle.load(directory)
            log.info(json.dumps({"event": "model_loaded", "version": app.state.bundle.metadata["version"]}))
        except Exception as exc:  # stay up so probes can report *why* we're not ready
            app.state.load_error = str(exc)
            log.error(json.dumps({"event": "model_load_failed", "error": str(exc)}))
        yield

    app = FastAPI(title="iris-classifier", lifespan=lifespan)

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        start = time.perf_counter()
        response = await call_next(request)
        log.info(json.dumps({
            "event": "request",
            "method": request.method,
            "path": request.url.path,
            "status": response.status_code,
            "ms": round((time.perf_counter() - start) * 1000, 2),
        }))
        return response

    def bundle_or_503() -> ModelBundle:
        if app.state.bundle is None:
            raise HTTPException(status_code=503, detail=f"model not loaded: {app.state.load_error}")
        return app.state.bundle

    @app.get("/health/live")
    def live():
        return {"status": "alive"}

    @app.get("/health/ready")
    def ready():
        if app.state.bundle is None:
            return JSONResponse(status_code=503, content={"status": "not_ready", "error": app.state.load_error})
        return {"status": "ready"}

    @app.get("/version")
    def version():
        meta = bundle_or_503().metadata
        return {
            "model_name": meta["model_name"],
            "model_version": meta["version"],
            "sha256": meta["sha256"],
            "metrics": meta["metrics"],
            "environment": os.environ.get("DEPLOY_ENV", "local"),
            "app_version": os.environ.get("APP_VERSION", "dev"),
        }

    @app.post("/predict", response_model=PredictResponse)
    def predict(body: PredictRequest):
        bundle = bundle_or_503()
        probs = bundle.model.predict_proba([body.features])[0]
        classes = bundle.metadata["classes"]
        best = int(probs.argmax())
        return PredictResponse(
            prediction=classes[best],
            probabilities={c: round(float(p), 4) for c, p in zip(classes, probs, strict=False)},
            model_version=bundle.metadata["version"],
        )

    return app


app = create_app()
