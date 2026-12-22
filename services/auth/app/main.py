from common import instrument
import logging
from fastapi import FastAPI
from app.routes import router

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s"
)
logger = logging.getLogger(__name__)

app = FastAPI(title="Auth Service")
app.include_router(router)


@app.get("/api/auth/health")
@app.get("/health")
async def health():
    return {"service": "auth", "status": "ok"}


instrument(app)
