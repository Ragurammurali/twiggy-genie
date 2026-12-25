import asyncio
import json
import os
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from agent import run_genie_turn
from db import TwiggyDB
from mcp_server import build_mcp_server, current_token
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_INDEX = BASE_DIR / "frontend" / "index.html"

db = TwiggyDB(os.getenv("DB_PATH", "twiggy.sqlite3"))
mcp = build_mcp_server(db)
mcp_app = mcp.streamable_http_app()


class BearerMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers", []))
            auth = headers.get(b"authorization", b"").decode("utf-8", errors="ignore")
            token = auth.replace("Bearer ", "").strip() if auth.lower().startswith("bearer ") else ""
            reset = current_token.set(token)
            try:
                await self.app(scope, receive, send)
            finally:
                current_token.reset(reset)
        else:
            await self.app(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI):
    data_dir = os.getenv("TWIGGY_DATA_DIR", "./data")
    if os.path.isdir(data_dir):
        db.seed_from_dir(data_dir)

    async def simulator_loop():
        while True:
            db.advance_orders_once()
            await asyncio.sleep(5)

    sim_task = asyncio.create_task(simulator_loop())
    session_mgr = getattr(mcp, 'session_manager', None)
    if session_mgr is not None:
        async with session_mgr.run():
            yield
    else:
        yield
    sim_task.cancel()


app = FastAPI(title="Twiggy Commerce & MCP", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class SignupRequest(BaseModel):
    email: str
    password: str
    city: str = "Bengaluru"
    address: str = "MG Road"
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] = "veg"
    allergens: list[str] = []
    budget: float = 500.0


class LoginRequest(BaseModel):
    email: str
    password: str


class EvalTokenRequest(BaseModel):
    diet: Literal["veg", "jain", "eggetarian", "nonveg"]
    allergens: list[str] = []
    city: str = "Bengaluru"
    budget: float = 500.0


class ChatRequest(BaseModel):
    message: str
    confirm_order: bool = False
    confirmation_id: str | None = None


def get_current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    user = db.get_user_by_token(authorization)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid Bearer token")
    return user


@app.post("/api/auth/signup")
def signup(req: SignupRequest):
    user = db.create_user(
        diet=req.diet,
        allergens=req.allergens,
        city=req.city,
        budget=req.budget,
        email=req.email,
        password=req.password,
        address=req.address,
    )
    return {"token": user["token"], "user": user}


@app.post("/api/auth/login")
def login(req: LoginRequest):
    user = db.login_user(req.email, req.password)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return {"token": user["token"], "user": user}


@app.post("/api/eval/token")
def eval_token(req: EvalTokenRequest):
    user = db.create_user(
        diet=req.diet,
        allergens=req.allergens,
        city=req.city,
        budget=req.budget,
    )
    return {"token": user["token"]}


@app.get("/api/restaurants")
def list_restaurants(
    city: str | None = None,
    cuisine: str | None = None,
    max_eta_mins: int | None = None,
    min_rating: float | None = None,
    user: dict[str, Any] = Depends(get_current_user),
):
    return db.search_restaurants(user, city, cuisine, max_eta_mins, min_rating)


@app.get("/api/restaurants/{restaurant_id}/menu")
def restaurant_menu(restaurant_id: str, user: dict[str, Any] = Depends(get_current_user)):
    return db.get_menu(user, restaurant_id)


@app.get("/api/cart")
def get_cart(user: dict[str, Any] = Depends(get_current_user)):
    return db.view_cart(user["id"])


@app.post("/api/chat/stream")
def chat_stream(req: ChatRequest, user: dict[str, Any] = Depends(get_current_user)):
    def event_generator():
        if req.confirm_order and req.confirmation_id:
            order = db.place_order(user["id"], req.confirmation_id, high_value_confirmed=True)
            yield f"data: {json.dumps({'type': 'order', 'order': order})}\n\n"
            return
        result = run_genie_turn(db, user, req.message)
        yield f"data: {json.dumps({'type': 'trace', 'tool_calls': result['tool_calls']})}\n\n"
        yield f"data: {json.dumps({'type': 'message', 'text': result['reply'], 'cart': result['cart'], 'preview': result.get('preview')})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/")
def index():
    path = FRONTEND_INDEX if FRONTEND_INDEX.exists() else Path("frontend/index.html")
    return FileResponse(path)


app.mount("/mcp", BearerMiddleware(mcp_app))
