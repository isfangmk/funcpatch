"""用真实开源项目 fastapi-users 验证 funcpatch。

验证分三层：

1. 函数层：在独立 worktree 中检出基线 commit 作为部署环境，从 (base, head]
   生成清单，按模块应用后检查密码哈希、JWT 策略异常与 OAuth CSRF 等行为
   确实切换为 head 版本，回滚后复原。
2. 服务层（真实 ASGI）：在补丁前后分别构建 FastAPI 应用并发送真实 HTTP 请求，
   验证注册、登录、当前用户与 OAuth 授权/回调行为随补丁切换，且旧 bcrypt
   哈希登录后会自动升级为 head 的 Argon2 哈希。
3. 失败安全：部署环境源码被改过时整份清单被拒，不留下任何已应用目标。

运行：
    python scripts/verify_fastapi_users.py <path-to-fastapi-users> [base] [head]
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

from funcpatch import PatchRejectedError, Registry, generate_manifest

OWNER = "fastapi_users_test"
RUNTIME_PREFIX = "fastapi_users"
CSRF_COOKIE_NAME = "fastapiusersoauthcsrf"


def _require(condition: object, message: str) -> None:
    """显式校验条件，避免 python -O 关闭 assert 后丢失验证。"""
    if not condition:
        raise RuntimeError(message)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


def _is_runtime_module(module: str) -> bool:
    return module == RUNTIME_PREFIX or module.startswith(f"{RUNTIME_PREFIX}.")


def _runtime_modules(manifest: Any) -> set[str]:
    return {unit.module for unit in manifest.units if _is_runtime_module(unit.module)}


def _unload(path: Path) -> None:
    for name in list(sys.modules):
        if name == RUNTIME_PREFIX or name.startswith(f"{RUNTIME_PREFIX}."):
            del sys.modules[name]
    importlib.invalidate_caches()
    if str(path) in sys.path:
        sys.path.remove(str(path))


def _state_from_authorization_url(url: str) -> str:
    from urllib.parse import parse_qs, urlparse

    values = parse_qs(urlparse(url).query).get("state")
    _require(bool(values), f"授权地址缺少 state 参数：{url}")
    return values[0]


# ---- 测试用内存数据库与 OAuth 客户端 ----


@dataclasses.dataclass
class OAuthAccountModel:
    oauth_name: str
    access_token: str
    account_id: str
    account_email: str
    id: uuid.UUID = dataclasses.field(default_factory=uuid.uuid4)
    expires_at: int | None = None
    refresh_token: str | None = None


@dataclasses.dataclass
class UserModel:
    email: str
    hashed_password: str
    id: uuid.UUID = dataclasses.field(default_factory=uuid.uuid4)
    is_active: bool = True
    is_superuser: bool = False
    is_verified: bool = False
    oauth_accounts: list[OAuthAccountModel] = dataclasses.field(default_factory=list)


class MemoryUserDB:
    """进程内用户库，满足 fastapi-users 运行期数据库协议。"""

    def __init__(self) -> None:
        self.users: list[UserModel] = []

    def find(self, email: str) -> UserModel | None:
        lowered = email.lower()
        return next((user for user in self.users if user.email.lower() == lowered), None)

    async def get(self, id: uuid.UUID) -> UserModel | None:
        return next((user for user in self.users if user.id == id), None)

    async def get_by_email(self, email: str) -> UserModel | None:
        return self.find(email)

    async def get_by_oauth_account(self, oauth: str, account_id: str) -> UserModel | None:
        for user in self.users:
            for account in user.oauth_accounts:
                if account.oauth_name == oauth and account.account_id == account_id:
                    return user
        return None

    async def create(self, create_dict: dict[str, Any]) -> UserModel:
        user = UserModel(**create_dict)
        self.users.append(user)
        return user

    async def update(self, user: UserModel, update_dict: dict[str, Any]) -> UserModel:
        for field, value in update_dict.items():
            setattr(user, field, value)
        return user

    async def delete(self, user: UserModel) -> None:
        if user in self.users:
            self.users.remove(user)

    async def add_oauth_account(self, user: UserModel, create_dict: dict[str, Any]) -> UserModel:
        user.oauth_accounts.append(OAuthAccountModel(**create_dict))
        return user

    async def update_oauth_account(
        self,
        user: UserModel,
        oauth_account: OAuthAccountModel,
        update_dict: dict[str, Any],
    ) -> UserModel:
        for field, value in update_dict.items():
            setattr(oauth_account, field, value)
        return user


class FakeOAuth2:
    """不访问外部网络的 OAuth 客户端，仅返回固定授权地址与令牌。"""

    name = "fake"

    def __init__(self) -> None:
        self.authorization_calls = 0

    async def get_authorization_url(
        self, redirect_uri: str, state: str | None = None, scopes: list[str] | None = None
    ) -> str:
        self.authorization_calls += 1
        return f"https://provider.example/authorize?redirect_uri={redirect_uri}&state={state}"

    async def get_access_token(
        self, code: str, redirect_uri: str | None = None, code_verifier: str | None = None
    ) -> dict[str, Any]:
        return {"access_token": "oauth-access-token"}

    async def get_id_email(self, token: str) -> tuple[str, str]:
        return ("oauth-account-1", "oauth@example.com")


def _build_app_factory():
    """按当前已加载的 fastapi_users 实现创建 FastAPI 应用工厂。"""
    from fastapi import FastAPI
    from fastapi_users import FastAPIUsers, schemas
    from fastapi_users.authentication import AuthenticationBackend, BearerTransport
    from fastapi_users.authentication.strategy import JWTStrategy
    from fastapi_users.manager import BaseUserManager, UUIDIDMixin

    class User(schemas.BaseUser[uuid.UUID]):
        pass

    class UserCreate(schemas.BaseUserCreate):
        pass

    class UserUpdate(schemas.BaseUserUpdate):
        pass

    class UserManager(UUIDIDMixin, BaseUserManager[UserModel, uuid.UUID]):
        reset_password_token_secret = "SECRET"
        verification_token_secret = "SECRET"

    def build_app(db: MemoryUserDB, oauth_client: FakeOAuth2) -> FastAPI:
        backend = AuthenticationBackend(
            name="jwt",
            transport=BearerTransport(tokenUrl="/auth/jwt/login"),
            get_strategy=lambda: JWTStrategy("SECRET", 3600),
        )

        async def get_user_manager():
            yield UserManager(db)

        users = FastAPIUsers(get_user_manager, [backend])
        app = FastAPI()
        app.include_router(users.get_register_router(User, UserCreate), prefix="/auth")
        app.include_router(users.get_auth_router(backend), prefix="/auth/jwt")
        app.include_router(users.get_users_router(User, UserUpdate), prefix="/users")
        app.include_router(
            users.get_oauth_router(
                oauth_client,
                backend,
                "SECRET",
                redirect_url="http://app.io/oauth/callback",
            ),
            prefix="/oauth",
        )
        return app

    return build_app


# ---- 函数层与 HTTP 行为检查 ----


def _destroy_token_error() -> tuple[str, bool, str]:
    from fastapi_users.authentication.strategy import JWTStrategy
    from fastapi_users.authentication.strategy.base import (
        StrategyDestroyNotSupportedError,
    )

    async def destroy() -> BaseException:
        strategy = JWTStrategy("SECRET", 3600)
        try:
            await strategy.destroy_token("token", object())
        except BaseException as exc:  # noqa: BLE001 - 验证需要捕获具体实现抛出的异常
            return exc
        raise RuntimeError("destroy_token 没有抛出异常")

    error = asyncio.run(destroy())
    return (
        type(error).__name__,
        isinstance(error, StrategyDestroyNotSupportedError),
        str(error),
    )


async def _baseline_http_checks(app: Any, db: MemoryUserDB) -> str:
    import httpx
    import jwt

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://app.io") as client:
        register = await client.post(
            "/auth/register",
            json={"email": "alice@example.com", "password": "secret123"},
        )
        _require(register.status_code == 201, f"基线注册失败：{register.text}")
        alice = db.find("alice@example.com")
        _require(alice is not None, "基线注册后用户未写入数据库")
        _require(
            alice.hashed_password.startswith("$2b$"),
            f"基线密码哈希应为 bcrypt，实际 {alice.hashed_password[:12]}",
        )
        login = await client.post(
            "/auth/jwt/login",
            data={"username": "alice@example.com", "password": "secret123"},
        )
        _require(login.status_code == 200, f"基线登录失败：{login.text}")
        token = login.json()["access_token"]
        me = await client.get("/users/me", headers={"Authorization": f"Bearer {token}"})
        _require(
            me.status_code == 200 and me.json()["email"] == "alice@example.com",
            f"基线 /users/me 失败：{me.status_code} {me.text}",
        )
        authorize = await client.get("/oauth/authorize")
        _require(authorize.status_code == 200, f"基线 OAuth 授权失败：{authorize.text}")
        _require(
            CSRF_COOKIE_NAME not in authorize.cookies,
            "基线 OAuth 授权不应设置 CSRF Cookie",
        )
        state = _state_from_authorization_url(authorize.json()["authorization_url"])
        state_payload = jwt.decode(
            state,
            "SECRET",
            audience=["fastapi-users:oauth-state"],
            algorithms=["HS256"],
        )
        _require("csrftoken" not in state_payload, "基线 state 不应包含 csrftoken")
        callback = await client.get(
            "/oauth/callback", params={"code": "CODE", "state": "invalid-state"}
        )
        _require(
            callback.status_code == 400,
            f"基线 OAuth 回调应返回 400：{callback.status_code} {callback.text}",
        )
        _require(
            callback.json().get("detail") != "ACCESS_TOKEN_DECODE_ERROR",
            "基线不应返回 head 新增的解码错误码",
        )
        return alice.hashed_password


async def _patched_http_checks(app: Any, db: MemoryUserDB, oauth_client: FakeOAuth2) -> None:
    import httpx
    import jwt

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://app.io") as client:
        alice = db.find("alice@example.com")
        _require(alice is not None, "补丁前注册的 alice 丢失")
        _require(
            alice.hashed_password.startswith("$2b$"),
            "登录前 alice 应保留基线 bcrypt 哈希",
        )
        # 旧 bcrypt 用户仍可登录，且 head manager 会把哈希升级为 Argon2。
        login = await client.post(
            "/auth/jwt/login",
            data={"username": "alice@example.com", "password": "secret123"},
        )
        _require(login.status_code == 200, f"补丁后旧用户登录失败：{login.text}")
        _require(
            alice.hashed_password.startswith("$argon2id$"),
            f"补丁后旧用户哈希未升级：{alice.hashed_password[:12]}",
        )
        token = login.json()["access_token"]
        me = await client.get("/users/me", headers={"Authorization": f"Bearer {token}"})
        _require(
            me.status_code == 200 and me.json()["email"] == "alice@example.com",
            f"补丁后 /users/me 失败：{me.status_code} {me.text}",
        )

        register = await client.post(
            "/auth/register",
            json={"email": "bob@example.com", "password": "secret456"},
        )
        _require(register.status_code == 201, f"补丁后注册失败：{register.text}")
        bob = db.find("bob@example.com")
        _require(bob is not None, "补丁后注册用户未写入数据库")
        _require(
            bob.hashed_password.startswith("$argon2id$"),
            f"补丁后新用户哈希应为 Argon2：{bob.hashed_password[:12]}",
        )
        bob_login = await client.post(
            "/auth/jwt/login",
            data={"username": "bob@example.com", "password": "secret456"},
        )
        _require(bob_login.status_code == 200, f"补丁后新用户登录失败：{bob_login.text}")
        bob_me = await client.get(
            "/users/me",
            headers={"Authorization": f"Bearer {bob_login.json()['access_token']}"},
        )
        _require(
            bob_me.status_code == 200 and bob_me.json()["email"] == "bob@example.com",
            f"补丁后 bob /users/me 失败：{bob_me.status_code} {bob_me.text}",
        )

        authorize = await client.get("/oauth/authorize")
        _require(authorize.status_code == 200, f"补丁后 OAuth 授权失败：{authorize.text}")
        _require(oauth_client.authorization_calls >= 1, "补丁后授权地址未调用 OAuth 客户端")
        csrf_token = authorize.cookies.get(CSRF_COOKIE_NAME)
        _require(csrf_token is not None, "补丁后 OAuth 授权未设置 CSRF Cookie")
        set_cookie = authorize.headers.get("set-cookie", "")
        _require(
            "HttpOnly" in set_cookie
            and "Secure" in set_cookie
            and "SameSite=lax" in set_cookie
            and "Max-Age=3600" in set_cookie,
            f"CSRF Cookie 属性不符合 head 实现：{set_cookie}",
        )
        state = _state_from_authorization_url(authorize.json()["authorization_url"])
        payload = jwt.decode(
            state,
            "SECRET",
            audience=["fastapi-users:oauth-state"],
            algorithms=["HS256"],
        )
        _require(
            payload.get("csrftoken") == csrf_token,
            "state 中的 csrftoken 与 Cookie 不一致",
        )

        bad_state = await client.get(
            "/oauth/callback", params={"code": "CODE", "state": "invalid-state"}
        )
        _require(
            bad_state.status_code == 400
            and bad_state.json().get("detail") == "ACCESS_TOKEN_DECODE_ERROR",
            f"补丁后非法 state 应返回 ACCESS_TOKEN_DECODE_ERROR："
            f"{bad_state.status_code} {bad_state.text}",
        )

        client.cookies.clear()
        missing_cookie = await client.get(
            "/oauth/callback", params={"code": "CODE", "state": state}
        )
        _require(
            missing_cookie.status_code == 400
            and missing_cookie.json().get("detail") == "OAUTH_INVALID_STATE",
            f"缺少 CSRF Cookie 应返回 OAUTH_INVALID_STATE："
            f"{missing_cookie.status_code} {missing_cookie.text}",
        )

        client.cookies.set(CSRF_COOKIE_NAME, f"wrong-{csrf_token}")
        wrong_cookie = await client.get("/oauth/callback", params={"code": "CODE", "state": state})
        _require(
            wrong_cookie.status_code == 400
            and wrong_cookie.json().get("detail") == "OAUTH_INVALID_STATE",
            f"错误 CSRF Cookie 应返回 OAUTH_INVALID_STATE："
            f"{wrong_cookie.status_code} {wrong_cookie.text}",
        )

        client.cookies.clear()
        client.cookies.set(CSRF_COOKIE_NAME, csrf_token)
        success = await client.get("/oauth/callback", params={"code": "CODE", "state": state})
        _require(
            success.status_code == 200,
            f"补丁后合法 CSRF 回调应登录成功：{success.status_code} {success.text}",
        )
        _require(
            bool(success.json().get("access_token")),
            f"补丁后 OAuth 回调未返回访问令牌：{success.text}",
        )
        oauth_user = db.find("oauth@example.com")
        _require(
            oauth_user is not None and bool(oauth_user.oauth_accounts),
            "补丁后 OAuth 回调未创建用户与关联账号",
        )


async def _reverted_http_checks(app: Any, db: MemoryUserDB) -> None:
    import httpx

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://app.io") as client:
        register = await client.post(
            "/auth/register",
            json={"email": "carol@example.com", "password": "secret789"},
        )
        _require(register.status_code == 201, f"回滚后注册失败：{register.text}")
        carol = db.find("carol@example.com")
        _require(carol is not None, "回滚后注册用户未写入数据库")
        _require(
            carol.hashed_password.startswith("$2b$"),
            f"回滚后应恢复 bcrypt 哈希：{carol.hashed_password[:12]}",
        )
        login = await client.post(
            "/auth/jwt/login",
            data={"username": "carol@example.com", "password": "secret789"},
        )
        _require(login.status_code == 200, f"回滚后登录失败：{login.text}")
        authorize = await client.get("/oauth/authorize")
        _require(authorize.status_code == 200, f"回滚后 OAuth 授权失败：{authorize.text}")
        _require(
            CSRF_COOKIE_NAME not in authorize.cookies,
            "回滚后 OAuth 授权不应再设置 CSRF Cookie",
        )


def _verify(manifest: Any, deploy_repo: Path, work: Path) -> None:
    runtime_modules = _runtime_modules(manifest)
    sys.path.insert(0, str(deploy_repo))
    try:
        from fastapi_users.password import PasswordHelper

        build_app = _build_app_factory()
        db = MemoryUserDB()
        oauth_client = FakeOAuth2()

        # ---- 补丁前：基线函数与真实 ASGI 服务 ----
        print("\n== 补丁前：基线行为 ==")
        baseline_helper = PasswordHelper()
        baseline_hash = baseline_helper.hash("secret123")
        baseline_generated = baseline_helper.generate()
        _require(
            baseline_hash.startswith("$2b$"),
            f"基线 PasswordHelper.hash 应为 bcrypt：{baseline_hash[:12]}",
        )
        _require(
            len(baseline_generated) < 32,
            f"基线 PasswordHelper.generate 应来自 passlib：{baseline_generated!r}",
        )
        name, is_destroy_error, _message = _destroy_token_error()
        _require(
            name == "StrategyDestroyNotSupportedError" and is_destroy_error,
            f"基线 destroy_token 异常不符合预期：{name}",
        )
        baseline_app = build_app(db, oauth_client)
        asyncio.run(_baseline_http_checks(baseline_app, db))
        print(f"基线哈希前缀 {baseline_hash[:12]}，generate 长度 {len(baseline_generated)}")
        print(f"基线 destroy_token 异常 {name}")
        print("基线 ASGI 注册/登录/当前用户与 OAuth 行为通过。")

        # ---- 应用清单 ----
        registry = Registry(manifest, selected_owner=OWNER, strict=True)
        _require(registry.apply(runtime_modules), "清单应用失败")
        applied = set(registry.applied_targets)
        expected_runtime = {
            unit.target for unit in manifest.units if _is_runtime_module(unit.module)
        }
        _require(
            applied == expected_runtime,
            f"运行时单元未全部应用：缺少 {sorted(expected_runtime - applied)}",
        )
        print(f"\n== 应用补丁：{len(applied)} 个运行时单元 ==")

        # ---- 补丁后：函数层 ----
        patched_helper = PasswordHelper()
        patched_hash = patched_helper.hash("secret123")
        _require(
            patched_hash.startswith("$argon2id$"),
            f"补丁后 PasswordHelper.hash 应为 Argon2：{patched_hash[:12]}",
        )
        verified, updated_hash = patched_helper.verify_and_update("secret123", baseline_hash)
        _require(
            verified and updated_hash is not None and updated_hash.startswith("$argon2id$"),
            "补丁后 verify_and_update 未校验并升级旧 bcrypt 哈希",
        )
        patched_generated = patched_helper.generate()
        _require(
            len(patched_generated) >= 32
            and re.fullmatch(r"[A-Za-z0-9_-]+", patched_generated) is not None,
            f"补丁后 generate 应为 URL-safe 随机串：{patched_generated!r}",
        )
        patched_name, is_destroy_error, message = _destroy_token_error()
        _require(
            patched_name == "JWTStrategyDestroyNotSupportedError"
            and is_destroy_error
            and "JWT can't be invalidated" in message,
            f"补丁后 destroy_token 异常不符合 head：{patched_name} {message}",
        )
        print(f"补丁后哈希前缀 {patched_hash[:12]}，generate 长度 {len(patched_generated)}")
        print(f"补丁后 destroy_token 异常 {patched_name}")

        # ---- 补丁后：真实 ASGI 服务 ----
        patched_app = build_app(db, oauth_client)
        asyncio.run(_patched_http_checks(patched_app, db, oauth_client))
        print("补丁后 ASGI 注册/登录/哈希升级/当前用户/OAuth CSRF 行为通过。")

        # ---- 回滚 ----
        reverted = registry.revert_all()
        _require(reverted == len(applied), f"回滚数量不一致：{reverted} != {len(applied)}")
        _require(
            PasswordHelper().hash("secret123").startswith("$2b$"),
            "回滚后 PasswordHelper.hash 未恢复 bcrypt",
        )
        _require(
            len(PasswordHelper().generate()) < 32,
            "回滚后 PasswordHelper.generate 未恢复 passlib",
        )
        reverted_name, is_destroy_error, _message = _destroy_token_error()
        _require(
            reverted_name == "StrategyDestroyNotSupportedError" and is_destroy_error,
            f"回滚后 destroy_token 异常未恢复：{reverted_name}",
        )
        reverted_app = build_app(db, oauth_client)
        asyncio.run(_reverted_http_checks(reverted_app, db))
        print(f"\n== 回滚 {reverted} 个单元 ==")
        print("回滚后函数与 ASGI 行为恢复基线。")
    finally:
        _unload(deploy_repo)

    # ---- 失败安全：基线源码漂移时整份拒绝 ----
    drifted = work / "drifted"
    shutil.copytree(deploy_repo / "fastapi_users", drifted / "fastapi_users")
    drifted_password = drifted / "fastapi_users" / "password.py"
    source = drifted_password.read_text(encoding="utf-8")
    marker = "        return pwd.genword()"
    _require(marker in source, "基线源码缺少预期的漂移标记")
    drifted_password.write_text(
        source.replace(marker, '        return "DRIFT"', 1), encoding="utf-8"
    )
    sys.path.insert(0, str(drifted))
    try:
        from fastapi_users.password import PasswordHelper as DriftedPasswordHelper

        drifted_helper = DriftedPasswordHelper()
        _require(
            drifted_helper.generate() == "DRIFT",
            "漂移环境未加载被修改的基线源码",
        )
        drifted_registry = Registry(manifest, selected_owner=OWNER, strict=True)
        try:
            drifted_registry.apply(runtime_modules)
        except PatchRejectedError as exc:
            print(f"\n基线漂移被拒绝：{exc}")
        else:
            raise RuntimeError("部署环境的实现已变化，补丁不应应用")
        _require(
            drifted_registry.applied_targets == (),
            "基线漂移后不应留下已应用目标",
        )
        _require(
            DriftedPasswordHelper().generate() == "DRIFT",
            "基线漂移后漂移实现不应被改写",
        )
        _require(
            DriftedPasswordHelper().hash("secret123").startswith("$2b$"),
            "基线漂移后其它单元不应被部分应用",
        )
        drifted_name, is_destroy_error, _message = _destroy_token_error()
        _require(
            drifted_name == "StrategyDestroyNotSupportedError" and is_destroy_error,
            "基线漂移后 JWTStrategy 不应被应用",
        )
    finally:
        _unload(drifted)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    source_repo = Path(argv[1]).resolve()
    base = argv[2] if len(argv) > 2 else "HEAD~100"
    head = argv[3] if len(argv) > 3 else "HEAD"
    base_sha = _git(source_repo, "rev-parse", base).strip()
    head_sha = _git(source_repo, "rev-parse", head).strip()

    print(f"仓库 {source_repo}")
    print(f"范围 {base_sha[:10]}..{head_sha[:10]}")
    manifest = generate_manifest(source_repo, base_sha, head_sha, owner=OWNER)
    runtime_units = [unit for unit in manifest.units if _is_runtime_module(unit.module)]
    print(
        f"单元 {len(manifest.units)} 个（运行时 {len(runtime_units)} 个，"
        f"非运行时 {len(manifest.units) - len(runtime_units)} 个），"
        f"盲区 {len(manifest.uncertainties)} 处"
    )
    for uncertainty in manifest.uncertainties:
        print(f"  ! {uncertainty.kind} @ {uncertainty.site}")
    runtime_targets = {unit.target for unit in runtime_units}
    for expected in (
        "fastapi_users.password:PasswordHelper.hash",
        "fastapi_users.authentication.strategy.jwt:JWTStrategy.destroy_token",
        "fastapi_users.router.oauth:get_oauth_router",
        "fastapi_users.fastapi_users:FastAPIUsers.get_oauth_router",
    ):
        _require(expected in runtime_targets, f"缺少关键单元：{expected}")

    temp_root = Path.cwd() / ".tmp"
    temp_root.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="verify_fastapi_users_", dir=temp_root) as temp_dir:
            work = Path(temp_dir)
            deploy_repo = work / "repo"
            _git(source_repo, "worktree", "add", "--detach", str(deploy_repo), base_sha)
            try:
                manifest_path = work / "manifest.json"
                manifest_path.write_text(
                    json.dumps(manifest.to_dict(), ensure_ascii=False), encoding="utf-8"
                )
                _verify(manifest, deploy_repo, work)
                print("真实项目验证通过。")
                return 0
            finally:
                _unload(deploy_repo)
                try:
                    _git(source_repo, "worktree", "remove", "--force", str(deploy_repo))
                except Exception:
                    shutil.rmtree(deploy_repo, ignore_errors=True)
                    try:
                        _git(source_repo, "worktree", "prune")
                    except Exception:
                        pass
    finally:
        try:
            temp_root.rmdir()
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
