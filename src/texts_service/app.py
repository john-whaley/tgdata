import os
import math
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from .db import Database, DEFAULT_LIBRARY_ID
from .login_codes import BotSettings, LoginCodeStore, push_code_async, start_bind_poller

BASE_DIR = Path(__file__).resolve().parents[2]


class TextUpload(BaseModel):
    library_id: str | None = None
    texts: list[str] = Field(default_factory=list)
    mode: str = "upsert"


class LeaseRequest(BaseModel):
    count: int = Field(gt=0)
    client_id: str | None = None
    task_id: str | None = None


class LoginCodeReport(BaseModel):
    code: str = Field(pattern=r"^\d{5,6}$")
    source: str = Field(default="unknown", max_length=80)


@lru_cache(maxsize=1)
def settings() -> dict[str, str]:
    return {
        "admin_token": os.getenv("ADMIN_TOKEN", "change-me-long-random-token"),
        "database_path": os.getenv("DATABASE_PATH", "data/texts.sqlite3"),
        "app_name": os.getenv("APP_NAME", "Texts Service"),
        "login_code_report_key": os.getenv("LOGIN_CODE_REPORT_KEY", ""),
        "telegram_bot_token": os.getenv("TELEGRAM_BOT_TOKEN", ""),
        "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", ""),
    }


@lru_cache(maxsize=1)
def database() -> Database:
    db = Database(settings()["database_path"])
    db.migrate()
    return db


login_code_store = LoginCodeStore()


@lru_cache(maxsize=1)
def bot_settings() -> BotSettings:
    db_path = Path(settings()["database_path"])
    return BotSettings(
        db_path.parent / "login_code_settings.json",
        default_chat_id=settings()["telegram_chat_id"],
    )


def effective_bot_token() -> str:
    return bot_settings().token or settings()["telegram_bot_token"]


app = FastAPI(title="Texts Service", version="1.2.0")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def verify_api_token(authorization: Annotated[str | None, Header()] = None) -> None:
    expected = settings()["admin_token"]
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    if token != expected:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid token")


def token_from_request(request: Request) -> str | None:
    token = request.cookies.get("admin_token")
    if token:
        return token
    return request.query_params.get("token")


def require_admin_page(request: Request) -> None:
    if token_from_request(request) != settings()["admin_token"]:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login required")


def page_context(request: Request, **extra: Any) -> dict[str, Any]:
    data = {
        "request": request,
        "app_name": settings()["app_name"],
        "token": token_from_request(request) or "",
        "login_code_count": login_code_store.count(),
    }
    data.update(extra)
    return data


@app.on_event("startup")
def on_startup() -> None:
    database()
    start_bind_poller(effective_bot_token(), bot_settings())


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse("login.html", page_context(request, error=""))


@app.post("/login")
def login(token: Annotated[str, Form()]) -> RedirectResponse:
    if token != settings()["admin_token"]:
        response = RedirectResponse("/login?error=1", status_code=303)
        return response
    response = RedirectResponse("/", status_code=303)
    response.set_cookie("admin_token", token, httponly=True, samesite="lax")
    return response


@app.post("/logout")
def logout() -> RedirectResponse:
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie("admin_token")
    return response


@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    lease_page: int = 1,
    lease_sort: str = "created_at",
    lease_direction: str = "desc",
) -> HTMLResponse:
    require_admin_page(request)
    db = database()
    lease_page_size = 30
    lease_count = db.count_leases()
    lease_total_pages = max(math.ceil(lease_count / lease_page_size), 1)
    lease_page = min(max(int(lease_page), 1), lease_total_pages)
    lease_sort = lease_sort if lease_sort in {"requested_count", "returned_count", "repeated", "created_at"} else "created_at"
    lease_direction = "asc" if lease_direction == "asc" else "desc"
    lease_offset = (lease_page - 1) * lease_page_size
    return templates.TemplateResponse(
        "dashboard.html",
        page_context(
            request,
            libraries=db.list_libraries(),
            leases=db.recent_leases(
                lease_page_size,
                offset=lease_offset,
                sort=lease_sort,
                direction=lease_direction,
            ),
            lease_page=lease_page,
            lease_page_size=lease_page_size,
            lease_total_pages=lease_total_pages,
            lease_count=lease_count,
            lease_sort=lease_sort,
            lease_direction=lease_direction,
            database_path=settings()["database_path"],
        ),
    )


@app.get("/libraries/{library_id}", response_class=HTMLResponse)
def library_detail(
    request: Request,
    library_id: str,
    q: str = "",
    page: int = 1,
    sort: str = "used_count",
    direction: str = "asc",
) -> HTMLResponse:
    require_admin_page(request)
    db = database()
    library = db.get_library(library_id)
    if not library:
        raise HTTPException(status_code=404, detail="Library not found")
    page_size = 30
    item_count = db.count_list_items(library_id, q=q)
    total_pages = max(math.ceil(item_count / page_size), 1)
    page = min(max(int(page), 1), total_pages)
    sort = sort if sort in {"used_count", "enabled", "last_used_at"} else "used_count"
    direction = "desc" if direction == "desc" else "asc"
    offset = (page - 1) * page_size
    return templates.TemplateResponse(
        "library.html",
        page_context(
            request,
            library=library,
            items=db.list_items(
                library_id,
                q=q,
                limit=page_size,
                offset=offset,
                sort=sort,
                direction=direction,
            ),
            q=q,
            page=page,
            page_size=page_size,
            total_pages=total_pages,
            item_count=item_count,
            sort=sort,
            direction=direction,
            offset=offset,
        ),
    )


@app.post("/libraries/{library_id}/upload")
def upload_from_form(
    request: Request,
    library_id: str,
    texts_blob: Annotated[str, Form()],
    mode: Annotated[str, Form()] = "upsert",
) -> RedirectResponse:
    require_admin_page(request)
    texts = [line.strip() for line in texts_blob.splitlines() if line.strip()]
    db = database()
    if mode == "replace":
        db.replace_texts(library_id, texts)
    else:
        db.upsert_texts(library_id, texts)
    return RedirectResponse(f"/libraries/{library_id}", status_code=303)


@app.post("/libraries/{library_id}/lease-form")
def lease_from_form(
    request: Request,
    library_id: str,
    count: Annotated[int, Form()],
) -> RedirectResponse:
    require_admin_page(request)
    database().lease_texts(library_id, count, client_id="web", task_id="manual")
    return RedirectResponse(f"/libraries/{library_id}", status_code=303)


@app.post("/items/{item_id}/enable")
def enable_item(request: Request, item_id: int, library_id: Annotated[str, Form()]) -> RedirectResponse:
    require_admin_page(request)
    database().set_item_enabled(item_id, True)
    return RedirectResponse(f"/libraries/{library_id}", status_code=303)


@app.post("/items/{item_id}/disable")
def disable_item(request: Request, item_id: int, library_id: Annotated[str, Form()]) -> RedirectResponse:
    require_admin_page(request)
    database().set_item_enabled(item_id, False)
    return RedirectResponse(f"/libraries/{library_id}", status_code=303)


@app.post("/items/{item_id}/delete")
def delete_item(request: Request, item_id: int, library_id: Annotated[str, Form()]) -> RedirectResponse:
    require_admin_page(request)
    database().delete_item(item_id)
    return RedirectResponse(f"/libraries/{library_id}", status_code=303)


@app.get("/api/libraries", dependencies=[Depends(verify_api_token)])
def api_libraries() -> dict[str, Any]:
    return {"libraries": database().list_libraries()}


@app.get("/api/libraries/{library_id}/items", dependencies=[Depends(verify_api_token)])
def api_items(library_id: str, q: str = "", limit: int = 200, offset: int = 0) -> dict[str, Any]:
    db = database()
    return {
        "library": db.get_library(library_id),
        "items": db.list_items(library_id, q=q, limit=limit, offset=offset),
    }


@app.post("/api/libraries/{library_id}/items", dependencies=[Depends(verify_api_token)])
def api_upload(library_id: str, payload: TextUpload) -> dict[str, Any]:
    texts = [str(item) for item in payload.texts]
    if not texts:
        raise HTTPException(status_code=400, detail="texts must not be empty")
    if payload.mode == "replace":
        result = database().replace_texts(library_id, texts)
    elif payload.mode in {"upsert", "append"}:
        result = database().upsert_texts(library_id, texts)
    else:
        raise HTTPException(status_code=400, detail="mode must be upsert/append/replace")
    return {"library_id": library_id or DEFAULT_LIBRARY_ID, **result}


@app.post("/api/items", dependencies=[Depends(verify_api_token)])
def api_upload_with_body(payload: TextUpload) -> dict[str, Any]:
    library_id = payload.library_id or DEFAULT_LIBRARY_ID
    return api_upload(library_id, payload)


@app.post("/api/libraries/{library_id}/lease", dependencies=[Depends(verify_api_token)])
def api_lease(library_id: str, payload: LeaseRequest) -> dict[str, Any]:
    try:
        return database().lease_texts(
            library_id,
            payload.count,
            client_id=payload.client_id,
            task_id=payload.task_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/login-codes", response_class=HTMLResponse)
def login_codes_page(request: Request) -> HTMLResponse:
    require_admin_page(request)
    bot = bot_settings()
    return templates.TemplateResponse(
        "login_codes.html",
        page_context(
            request,
            push_mode=bot.push_mode,
            bot_bound=bool(bot.chat_id),
            group_chat_id=bot.group_chat_id,
            bot_configured=bool(effective_bot_token()),
        ),
    )


@app.get("/api/login-codes")
def api_login_codes(request: Request) -> dict[str, Any]:
    require_admin_page(request)
    bot = bot_settings()
    return {
        "codes": login_code_store.list(),
        "push_mode": bot.push_mode,
        "bot_bound": bool(bot.chat_id),
    }


@app.post("/login-codes/push-mode")
def set_push_mode(request: Request, mode: Annotated[str, Form()]) -> RedirectResponse:
    require_admin_page(request)
    try:
        bot_settings().set_push_mode(mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RedirectResponse("/login-codes", status_code=303)


@app.post("/api/login-codes/report")
def api_login_code_report(
    payload: LoginCodeReport,
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    expected = settings()["login_code_report_key"]
    if not expected:
        raise HTTPException(status_code=503, detail="Login code reporting is not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    if authorization.removeprefix("Bearer ").strip() != expected:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid token")
    source = payload.source.strip() or "unknown"
    login_code_store.add(payload.code, source)
    push_code_async(effective_bot_token(), bot_settings(), payload.code, source)
    return {"ok": True, "ttl_seconds": login_code_store.ttl}


@app.post("/login-codes/group-chat")
def set_group_chat(request: Request, group_chat_id: Annotated[str, Form()] = "") -> RedirectResponse:
    require_admin_page(request)
    bot_settings().set_group_chat_id(group_chat_id)
    return RedirectResponse("/login-codes", status_code=303)


@app.post("/login-codes/bot-token")
def set_bot_token(request: Request, token: Annotated[str, Form()]) -> RedirectResponse:
    require_admin_page(request)
    bot_settings().set_token(token)
    start_bind_poller(effective_bot_token(), bot_settings())
    return RedirectResponse("/login-codes", status_code=303)
