"""Desktop-owned personal runtime connections, available in both editions."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr, StrictBool, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models.user import User
from app.services import remote_servers as store
from app.services.other_homes import ThereIsNoSuchHomeError
from app.services.remote_models import DesktopModels
from app.services.remote_transport import HostKeyRequiredError, provision, ssh_aliases, tunnels
from app.services.user_interface import Language, language_on_screen, say


def desktop_only() -> None:
    from app.assembly import can_choose_project_folders

    if not can_choose_project_folders() or settings.remote_runtime_token:
        raise HTTPException(403, "Remote connections are managed on your personal desktop.")


router = APIRouter(prefix="/remote-servers", dependencies=[Depends(desktop_only)])
runtime_router = APIRouter()
AVAILABILITY_TIMEOUT_SECONDS = 5.0
_operations: dict[str, dict] = {}
_tasks: set[asyncio.Task] = set()
_changing_connections: set[str] = set()


class ConnectionInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    host: str = Field(min_length=1, max_length=253)
    username: str = Field(default="", max_length=100)
    port: int | None = Field(default=None, ge=1, le=65535)
    auth_method: Literal["config", "key", "password"] = "config"
    identity_file: str = Field(default="", max_length=4096)
    password: SecretStr | None = None
    passphrase: SecretStr | None = None
    fingerprint: str | None = Field(default=None, max_length=200)
    remember_secret: bool = False
    use_saved_secret: bool = False
    server_id: str | None = None

    @field_validator("name", "host", "username", "identity_file")
    @classmethod
    def clean(cls, value: str) -> str:
        value = value.strip()
        if any(ord(char) < 32 for char in value):
            raise ValueError("Control characters are not allowed")
        return value

    @field_validator("host")
    @classmethod
    def valid_host(cls, value: str) -> str:
        if (
            not value
            or any(char.isspace() or char in "/\\@" for char in value)
            or value.startswith("-")
        ):
            raise ValueError("Enter an IP address, hostname or SSH alias")
        return value

    @field_validator("server_id")
    @classmethod
    def valid_server_id(cls, value: str | None) -> str | None:
        if value:
            from uuid import UUID

            if not value.startswith(store.PREFIX):
                raise ValueError("Invalid server connection ID")
            UUID(value.removeprefix(store.PREFIX))
        return value


@runtime_router.get("/remote-runtime")
async def describe_runtime(request: Request, db: AsyncSession = Depends(get_db)) -> dict:
    from app.models.project import OperationMode
    from app.version import installed_version

    return {
        "protocol": store.PROTOCOL,
        "personal": bool(settings.remote_runtime_token),
        "update_idle": await request.state.runtime_updates.idle(db)
        if settings.remote_runtime_token else None,
        "version": installed_version(),
        "operation_modes": [mode.value for mode in OperationMode],
        "capabilities": ["desktop_model_defaults", "desktop_model_catalog", "manual_restart"],
    }


class PrepareUpdate(BaseModel):
    expected_version: str
    confirm_busy: StrictBool = False


@runtime_router.post("/remote-runtime/prepare-update")
async def prepare_update(
    request: Request, data: PrepareUpdate, db: AsyncSession = Depends(get_db)
) -> dict:
    """The installer requests the switch only after the new release is staged."""
    from app.version import installed_version

    if not settings.remote_runtime_token:
        raise HTTPException(403, "Only available on a personal SSH runtime.")
    if not data.expected_version or installed_version() != data.expected_version:
        raise HTTPException(409, "The server version has changed.")
    gate = request.state.runtime_updates
    ready = gate.reserve_restart() if data.confirm_busy else await gate.idle(db, reserve=True)
    if not ready:
        raise HTTPException(423, "The server is busy.")
    return {"ready": True}


@runtime_router.post("/remote-runtime/models")
async def inherit_desktop_models(data: DesktopModels, user: User = Depends(get_current_user),
                                 db: AsyncSession = Depends(get_db)) -> dict:
    from app.assembly import owns_personal_model_settings
    if not settings.remote_runtime_token or not owns_personal_model_settings():
        raise HTTPException(
            403, "Model inheritance is limited to an authenticated personal runtime"
        )
    from app.services.remote_models import apply_desktop_defaults

    return await apply_desktop_defaults(db, user, data)


@router.get("")
async def list_connections() -> dict:
    return {
        "items": [
            {**item, "connected": tunnels.connected(item["id"]),
             **await asyncio.to_thread(store.login_status, item)}
            for item in store.all_servers()
        ]
    }


@router.get("/ssh-options")
async def ssh_options() -> dict:
    def read():
        root = Path.home() / ".ssh"
        keys = sorted(
            str(path)
            for path in root.glob("*")
            if path.is_file()
            and not path.name.endswith(".pub")
            and path.name not in {"config", "known_hosts", "known_hosts.old", "authorized_keys"}
        )
        return {"aliases": ssh_aliases(), "keys": keys}

    return await asyncio.to_thread(read)


@router.post("/connect", status_code=202)
async def connect_server(
    data: ConnectionInput, lang: Language = Depends(language_on_screen)
) -> dict:
    existing = store.get(data.server_id) if data.server_id else None
    if data.server_id and not existing:
        raise HTTPException(404, "Server not found")
    if not existing:
        existing = next(
            (
                item
                for item in store.all_servers()
                if all(item[key] == getattr(data, key) for key in ("host", "username", "port"))
            ),
            None,
        )
        if existing:
            login = await asyncio.to_thread(store.login_status, existing)
            if login.get("remember_secret") or login.get("credential_error"):
                raise HTTPException(409, say({
                    "zh": "该服务器已有连接。请在原连接上补充登录凭据或重新配置。",
                    "en": "This server already exists. Sign in or edit the existing connection.",
                }, lang))
    # Existing connections keep their pinned identity; editing a fingerprint cannot replace it.
    record = {
        **data.model_dump(exclude={
            "password", "passphrase", "remember_secret", "use_saved_secret", "server_id",
        }),
        "id": existing["id"] if existing else store.PREFIX + str(uuid4()),
    }
    if existing:
        if any(record[key] != existing[key] for key in ("host", "username", "port")):
            raise HTTPException(409, "Create a separate connection for a different server.")
        record["fingerprint"] = existing["fingerprint"]
    if data.auth_method != "key":
        record["identity_file"] = ""
    same_login = (
        data.server_id and existing and existing["auth_method"] == data.auth_method
        and (data.auth_method != "key" or existing.get("identity_file") == data.identity_file)
    )
    key = {"password": "password", "key": "passphrase"}.get(data.auth_method)
    credentials = {}
    if key and (value := getattr(data, key)) and value.get_secret_value():
        credentials[key] = value.get_secret_value()
    elif data.use_saved_secret:
        # Never reuse a secret based on an alias match or a changed identity.
        if same_login:
            try:
                credentials = await asyncio.to_thread(store.saved_login, existing)
            except ThereIsNoSuchHomeError as exc:
                raise _connection_error(exc, lang) from exc
        if not credentials:
            raise HTTPException(409, say({
                "zh": "保存的凭据已不可用，请重新输入密码或密钥口令。",
                "en": "Saved credentials are unavailable. Enter the password or passphrase again.",
            }, lang))
    # An omitted preference cannot opt a new password in or delete a saved one.
    remember = (
        None if same_login and "remember_secret" not in data.model_fields_set
        else data.remember_secret
    )
    return _start_install(record, credentials, lang, remember_secret=remember)


def _connection_error(exc: ThereIsNoSuchHomeError, lang: Language) -> HTTPException:
    # A remote login can expire independently. A desktop 401 clears the user's whole session.
    return HTTPException(exc.desktop_status, exc.said_in(lang))


@router.get("/{server_id}/version")
async def runtime_version(server_id: str, lang: Language = Depends(language_on_screen)) -> dict:
    """Selection only reads the remote API. Do not enable a connection or sync models here."""
    from app.version import installed_version

    try:
        record = store.get(server_id)
        if not record:
            raise HTTPException(404, "Server not found")
        async with asyncio.timeout(AVAILABILITY_TIMEOUT_SECONDS):
            info = await store.ask(server_id, "GET", "/api/v1/remote-runtime")
        if info.get("protocol") != store.PROTOCOL or not info.get("personal"):
            raise HTTPException(409, say({
                "zh": "远程后端不兼容。", "en": "Incompatible runtime.",
            }, lang))
        return store.runtime_versions(record, info, await asyncio.to_thread(installed_version))
    except TimeoutError as exc:
        raise HTTPException(504, say({
            "zh": "版本检查超时。", "en": "Version check timed out.",
        }, lang)) from exc
    except ThereIsNoSuchHomeError as exc:
        raise _connection_error(exc, lang) from exc


class RuntimeUpdate(BaseModel):
    remote_version: str
    desktop_version: str
    automatic: bool = False
    confirm_busy: StrictBool = False


@router.post("/{server_id}/update", status_code=202)
async def update_runtime(
    server_id: str, data: RuntimeUpdate, lang: Language = Depends(language_on_screen)
) -> dict:
    # Another desktop may have updated this server since the user saw the prompt.
    versions = await runtime_version(server_id, lang)
    if (
        not versions["update_available"]
        or versions["remote_version"] != data.remote_version
        or versions["desktop_version"] != data.desktop_version
    ):
        raise HTTPException(409, say({
            "zh": "版本已变化，请重新检查。", "en": "Versions have changed. Check again.",
        }, lang))
    record = store.get(server_id)
    if not record or record.get("enabled") is False:
        raise HTTPException(409, say({"zh": "服务器已断开。", "en": "Server disconnected."}, lang))
    # An older runtime cannot close admission at the switch. Its original
    # manual update remains available, but it must never be auto-restarted.
    guard = data.automatic or versions["update_idle"] is not None
    if data.confirm_busy and (data.automatic or versions["update_idle"] is None):
        raise HTTPException(409, say({
            "zh": "请重新检查服务器状态并手动确认更新。",
            "en": "Check the server again and confirm the update manually.",
        }, lang))
    if guard and versions["update_idle"] is not True and not data.confirm_busy:
        raise HTTPException(423 if versions["update_idle"] is False else 409, say({
            "zh": "服务器忙碌或无法确认空闲，请稍后再试。",
            "en": "The server is busy or idle status is unavailable. Try again later.",
        }, lang))
    return _start_install(
        record, store.credentials_for(server_id), lang,
        remember_secret=None, target_version=data.desktop_version,
        expected_version=data.remote_version if guard else None,
        confirm_busy=data.confirm_busy and versions["update_idle"] is False,
    )


def _require_idle(server_id: str, lang: Language) -> None:
    if server_id in _changing_connections:
        raise HTTPException(409, say({
            "zh": "该服务器的连接正在更新，请稍后再试。",
            "en": "This connection is being updated. Try again later.",
        }, lang))


def _start_install(
    record: dict, credentials: dict, lang: Language, *,
    remember_secret: bool | None, target_version: str | None = None,
    expected_version: str | None = None,
    confirm_busy: bool = False,
) -> dict:
    _require_idle(record["id"], lang)
    operation_id = str(uuid4())
    _changing_connections.add(record["id"])
    operation = {"id": operation_id, "phase": "connecting", "done": False}
    # Bound finished-operation history; active installs remain visible.
    for key in list(_operations):
        if len(_operations) < 100:
            break
        if _operations[key]["done"]:
            _operations.pop(key)
    _operations[operation_id] = operation

    def progress(phase: str, upload_percent: int | None) -> None:
        operation.update(phase=phase, upload_percent=upload_percent)

    async def install():
        try:
            installed, secrets = await provision(
                record, credentials, target_version=target_version, on_progress=progress,
                expected_version=expected_version,
                confirm_busy=confirm_busy,
            )
            await tunnels.disconnect(installed["id"])
            operation["phase"] = "checking"
            info = await store.ask_connected(installed, secrets, "GET", "/api/v1/remote-runtime")
            if info.get("protocol") != store.PROTOCOL or not info.get("personal"):
                raise ThereIsNoSuchHomeError(
                    "远程运行时版本不兼容，请更新后重试。",
                    en="The remote runtime is incompatible. Update it and retry.",
                    status=409,
                )
            if target_version:
                if info.get("version") != target_version:
                    raise ThereIsNoSuchHomeError(
                        "更新后检测到的版本与目标版本不一致，请重新检查。",
                        en="The server is not running the requested version. Check again.",
                        status=409,
                    )
                installed["version"] = target_version
            await asyncio.to_thread(store.save, installed, secrets, remember_secret=remember_secret)
            if not target_version:
                from app.services.remote_models import ensure_desktop_defaults

                operation["model_inheritance"] = await ensure_desktop_defaults(
                    installed["id"], force=True
                )
            operation.update(phase="ready", server={
                **installed, "connected": True,
                **await asyncio.to_thread(store.login_status, installed),
            })
        except HostKeyRequiredError as exc:
            operation.update(phase="host_key", fingerprint=exc.fingerprint, error=exc.said_in(lang))
        except ThereIsNoSuchHomeError as exc:
            operation.update(phase="failed", error=exc.said_in(lang))
            if expected_version and exc.status == 423:
                operation["busy"] = True
        except Exception:
            # Do not expose connection-library errors or remote output containing secrets.
            operation.update(
                phase="failed",
                error=(
                    "连接配置失败，请重试。"
                    if lang == "zh"
                    else "Connection setup failed. Please retry."
                ),
            )
        finally:
            operation.pop("upload_percent", None)
            try:
                if operation["phase"] != "ready" and (
                    not target_version or operation["phase"] == "checking"
                ):
                    await tunnels.disconnect(record["id"])
            finally:
                _changing_connections.discard(record["id"])
                operation["done"] = True

    task = asyncio.create_task(install(), name=f"remote-install-{operation_id}")
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"operation_id": operation_id}


@router.get("/operations/{operation_id}")
async def installation_status(operation_id: str) -> dict:
    if operation_id not in _operations:
        raise HTTPException(404, "Installation status unavailable. Check the server and retry.")
    return _operations[operation_id]


class ServerLogin(BaseModel):
    auth_method: Literal["key", "password"]
    secret: SecretStr = Field(min_length=1)
    remember_secret: StrictBool


@router.post("/{server_id}/login")
async def login_server(
    server_id: str, data: ServerLogin, lang: Language = Depends(language_on_screen)
) -> dict:
    """Authenticate only the recorded identity and device. No provisioning or model sync."""
    _require_idle(server_id, lang)
    _changing_connections.add(server_id)
    try:
        record = store.get(server_id)
        if not record or record["id"] != server_id:
            raise HTTPException(404, "Server not found")
        if (not record.get("fingerprint") or record["auth_method"] != data.auth_method
                or (data.auth_method == "key" and not record.get("identity_file"))):
            raise HTTPException(409, say({
                "zh": "请先重新核对服务器身份和认证方式。",
                "en": "Verify the server identity and authentication method first.",
            }, lang))
        token = (await asyncio.to_thread(store.credentials_for, server_id))["api_token"]
        field = "password" if data.auth_method == "password" else "passphrase"
        credentials = {"api_token": token, field: data.secret.get_secret_value()}
        async with tunnels.new_login(record, credentials) as base:
            info = await store.ask_at(base, token, "GET", "/api/v1/remote-runtime")
            if info.get("protocol") != store.PROTOCOL or not info.get("personal"):
                raise HTTPException(409, "Update the remote runtime to connect.")
            await asyncio.to_thread(
                store.save, {**record, "enabled": True}, credentials,
                remember_secret=data.remember_secret,
            )
        return {"connected": True}
    except ThereIsNoSuchHomeError as exc:
        raise _connection_error(exc, lang) from exc
    finally:
        _changing_connections.discard(server_id)


@router.post("/{server_id}/check")
async def check_server(server_id: str, lang: Language = Depends(language_on_screen)) -> dict:
    try:
        _require_idle(server_id, lang)
        store.set_enabled(server_id, True)
        info = await store.ask(server_id, "GET", "/api/v1/remote-runtime")
        if info.get("protocol") != store.PROTOCOL or not info.get("personal"):
            raise HTTPException(409, "Update the remote runtime to connect.")
        from app.services.remote_models import ensure_desktop_defaults

        info["model_inheritance"] = await ensure_desktop_defaults(server_id, force=True)
        return info
    except ThereIsNoSuchHomeError as exc:
        raise _connection_error(exc, lang) from exc


@router.get("/{server_id}/availability")
async def server_availability(
    server_id: str,
    lang: Language = Depends(language_on_screen),
) -> dict:
    """Observe API reachability; never infer or change a research task's lifecycle."""
    record = store.get(server_id)
    if record is None:
        raise HTTPException(404, "Server not found")
    state = "online"
    try:
        if record.get("enabled") is False:
            state = "disconnected"
        else:
            async with asyncio.timeout(AVAILABILITY_TIMEOUT_SECONDS):
                info = await store.ask(server_id, "GET", "/api/v1/remote-runtime")
            if info.get("protocol") != store.PROTOCOL or not info.get("personal"):
                state = "incompatible"
    except TimeoutError:
        state = "unavailable"
    except ThereIsNoSuchHomeError as exc:
        state = {401: "authentication_required", 409: "verification_required"}.get(
            exc.status, "unavailable"
        )
    return {"state": state, "checked_at": datetime.now(UTC).isoformat()}


@router.post("/{server_id}/disconnect", status_code=204)
async def disconnect_server(server_id: str, lang: Language = Depends(language_on_screen)):
    _require_idle(server_id, lang)
    try:
        store.set_enabled(server_id, False)
        await tunnels.disconnect(server_id)
    except ThereIsNoSuchHomeError as exc:
        raise _connection_error(exc, lang) from exc


@router.delete("/{server_id}", status_code=204)
async def remove_server(server_id: str, lang: Language = Depends(language_on_screen)):
    _require_idle(server_id, lang)
    try:
        await store.forget(server_id)
    except ThereIsNoSuchHomeError as exc:
        raise _connection_error(exc, lang) from exc
