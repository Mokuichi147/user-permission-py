"""Python integration tests for the user-permission Rust extension.

Run with:
    maturin develop   # build & install into the current venv
    pytest tests/python
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import tempfile
from datetime import timedelta

import pytest

import user_permission
from user_permission import Database, Permission


@pytest.fixture
def db_paths():
    with tempfile.TemporaryDirectory() as tmp:
        yield os.path.join(tmp, "app.db"), os.path.join(tmp, "secret.key")


@pytest.mark.asyncio
async def test_version_exposed():
    assert user_permission.__version__ == "0.8.0"


@pytest.mark.asyncio
async def test_first_user_is_admin(db_paths):
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        alice = await db.users.create("alice", "testpass1", "Alice")
        assert alice.username == "alice"
        assert await db.users.is_admin(alice.id) is True

        bob = await db.users.create("bob", "testpass1", "Bob")
        assert await db.users.is_admin(bob.id) is False


@pytest.mark.asyncio
async def test_user_crud_round_trip(db_paths):
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        alice = await db.users.create("alice", "testpass1", "Alice")
        assert (await db.users.get_by_id(alice.id)).username == "alice"
        assert (await db.users.get_by_username("alice")).id == alice.id
        assert len(await db.users.list_all()) == 1

        updated = await db.users.update(alice.id, display_name="Alice Smith")
        assert updated.display_name == "Alice Smith"

        bob = await db.users.create("bob", "testpass1", "Bob")
        assert await db.users.delete(bob.id) is True
        assert await db.users.get_by_id(bob.id) is None


@pytest.mark.asyncio
async def test_last_admin_is_protected(db_paths):
    """有効な管理者がいなくなる操作は拒否され、何も変わらない (v0.6.0)。"""
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        alice = await db.users.create("alice", "testpass1", "Alice")  # 唯一の admin
        for op in (
            lambda: db.users.delete(alice.id),
            lambda: db.users.update(alice.id, is_active=False),
            lambda: db.users.set_admin(alice.id, False),
        ):
            with pytest.raises(ValueError, match="no active administrator"):
                await op()
        assert await db.users.is_admin(alice.id) is True

        # ほかに管理者がいれば降格できる。
        bob = await db.users.create("bob", "testpass1", "Bob")
        await db.users.set_admin(bob.id, True)
        await db.users.set_admin(alice.id, False)
        assert await db.users.is_admin(alice.id) is False


@pytest.mark.asyncio
async def test_login_and_verify(db_paths):
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        alice = await db.users.create("alice", "testpass1", "")
        token = await db.login("alice", "testpass1", expires_delta=timedelta(hours=1))
        assert token is not None
        resolved = await db.verify_token_and_get_user(token)
        assert resolved is not None
        assert resolved.username == "alice"
        assert await db.users.is_admin(alice.id) is True

        assert await db.login("alice", "bad") is None
        assert await db.login("nobody", "testpass1") is None


@pytest.mark.asyncio
async def test_groups_and_membership(db_paths):
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        await db.users.create("alice", "testpass1", "")  # admin
        bob = await db.users.create("bob", "testpass1", "")

        editors = await db.groups.create("editors", "Editors")
        assert editors.is_admin is False

        assert await db.groups.add_user(editors.id, bob.id) is True
        members = await db.groups.get_members(editors.id)
        assert [m.username for m in members] == ["bob"]

        bob_groups = await db.groups.get_user_groups(bob.id)
        assert [g.name for g in bob_groups] == ["editors"]

        assert await db.groups.remove_user(editors.id, bob.id) is True
        assert await db.groups.get_members(editors.id) == []


@pytest.mark.asyncio
async def test_promote_and_demote(db_paths):
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        await db.users.create("alice", "testpass1", "")  # auto-admin
        bob = await db.users.create("bob", "testpass1", "")
        assert await db.users.is_admin(bob.id) is False
        await db.users.set_admin(bob.id, True)
        assert await db.users.is_admin(bob.id) is True
        await db.users.set_admin(bob.id, False)
        assert await db.users.is_admin(bob.id) is False


# --- Regression tests for the "no running event loop" trap. ---
#
# The Rust extension exposes awaitables via pyo3-async-runtimes' `future_into_py`,
# which captures the running asyncio loop *at the moment the Rust method is
# called* — not at await-time. Without the Python wrapper layer, passing an
# extension awaitable straight to `asyncio.run` would raise
# `RuntimeError: no running event loop`. These tests pin down that the
# wrapper layer keeps the natural Python patterns working.


def test_asyncio_run_direct_connect(db_paths):
    """`asyncio.run(db.connect())` must work — db.connect() must build its
    awaitable inside the loop, not at evaluation time."""
    import asyncio

    db_path, secret = db_paths
    db = Database(db_path, secret=secret)
    asyncio.run(db.connect())
    asyncio.run(db.close())


def test_asyncio_run_direct_user_create(db_paths):
    """A single-shot `asyncio.run(...)` with a manager call must also work."""
    import asyncio

    db_path, secret = db_paths
    db = Database(db_path, secret=secret)
    asyncio.run(db.connect())
    user = asyncio.run(db.users.create("alice", "testpass1", "Alice"))
    assert user.username == "alice"
    asyncio.run(db.close())


@pytest.mark.asyncio
async def test_relay_per_call_token(db_paths):
    """Relay backend: per-call ``token=`` 引数が内部保持トークンより優先される。

    1 つの ``Database`` (relay) を共有しながら、リクエストごとに異なる
    ユーザーのトークンを ``token=`` で pass-through する FastAPI 風シナリオ
    の最小再現。
    """
    import asyncio

    db_path, secret = db_paths
    server_db = Database(db_path, secret=secret)
    await server_db.connect()
    # 1 人目は admin、2 人目は一般ユーザー。
    await server_db.users.create("alice", "testpass1", "Alice")
    await server_db.users.create("bob", "testpass1", "Bob")

    # バックグラウンドで bundled axum server を起動。
    server_task = asyncio.create_task(
        user_permission.serve(
            database=db_path,
            secret=secret,
            host="127.0.0.1",
            port=18745,
            webui=False,
        )
    )
    await asyncio.sleep(0.5)
    try:
        # Relay クライアントを 1 つだけ作る (login() は呼ばない)。
        relay = Database("http://127.0.0.1:18745")
        await relay.connect()

        # 各ユーザーのトークンを (admin の) server 経由で発行。
        alice_token = await server_db.login("alice", "testpass1")
        bob_token = await server_db.login("bob", "testpass1")
        assert alice_token and bob_token

        # 共有 relay インスタンスから per-call token で切り替えながら呼ぶ。
        # admin (alice) は全ユーザーを見られるが、一般ユーザー (bob) は
        # 自分自身しか見えない (v0.4.0 の read-access 制限)。
        users_via_alice = await relay.users.list_all(token=alice_token)
        assert {u.username for u in users_via_alice} == {"alice", "bob"}

        users_via_bob = await relay.users.list_all(token=bob_token)
        assert {u.username for u in users_via_bob} == {"bob"}

        # token を渡さなければ内部保持なし → 401 で Relay エラー。
        with pytest.raises(Exception):
            await relay.users.list_all()

        await relay.close()
    finally:
        server_task.cancel()
        try:
            await server_task
        except (asyncio.CancelledError, BaseException):
            pass
        await server_db.close()


@pytest.mark.asyncio
async def test_local_backend_verifies_per_call_token(db_paths):
    """Local backend: ``token=`` を渡すと JWT が検証される (v0.2.2)。"""
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        alice = await db.users.create("alice", "testpass1", "Alice")

        # 有効な JWT を渡せばアクセスできる。
        token = await db.login("alice", "testpass1")
        assert token is not None
        fetched = await db.users.get_by_id(alice.id, token=token)
        assert fetched.id == alice.id

        # 不正な JWT はエラーになる。
        with pytest.raises(Exception):
            await db.users.get_by_id(alice.id, token="not-a-valid-jwt")

        # token=None は従来どおり通る。
        assert (await db.users.get_by_id(alice.id)).id == alice.id


@pytest.mark.asyncio
async def test_local_backend_without_secret_rejects_token(db_paths):
    """secret 未設定の local backend に token を渡すと拒否される (v0.2.2)。"""
    db_path, _secret = db_paths
    async with Database(db_path) as db:
        alice = await db.users.create("alice", "testpass1", "Alice")

        # secret 未設定なので token を渡すとエラー。
        with pytest.raises(Exception):
            await db.users.get_by_id(alice.id, token="anything")

        # None なら従来通り通る。
        assert (await db.users.get_by_id(alice.id)).id == alice.id


@pytest.mark.asyncio
async def test_bootstrap_admin_if_needed(db_paths):
    """local backend: 管理者不在なら作成・昇格し、存在すれば no-op (v0.2.5)。"""
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        # 管理者がいないので作成され、昇格されて返る。
        admin = await db.bootstrap_admin_if_needed("admin", "testpass1", "Admin")
        assert admin is not None
        assert admin.username == "admin"
        assert await db.users.is_admin(admin.id) is True

        # すでに管理者がいるので 2 回目は no-op (None)。
        assert await db.bootstrap_admin_if_needed("admin2", "testpass1") is None
        assert await db.users.get_by_username("admin2") is None


@pytest.mark.asyncio
async def test_verify_token_and_get_user_local(db_paths):
    """local backend: トークンを検証してユーザーを解決する (v0.2.5)。"""
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        alice = await db.users.create("alice", "testpass1", "Alice")
        token = await db.login("alice", "testpass1")
        assert token is not None

        resolved = await db.verify_token_and_get_user(token)
        assert resolved is not None
        assert resolved.id == alice.id

        # 無効なトークンは None。
        assert await db.verify_token_and_get_user("not-a-jwt") is None

        # None を渡しても例外にならず None（login 失敗をそのまま渡せる）。
        assert await db.verify_token_and_get_user(None) is None


@pytest.mark.asyncio
async def test_resolve_principal_user_and_service(db_paths):
    """local backend: resolve_principal がユーザー/サービスを判別する (v0.4.0)。"""
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        alice = await db.users.create("alice", "testpass1", "Alice")  # admin
        user_token = await db.login("alice", "testpass1")
        assert user_token is not None

        principal = await db.resolve_principal(user_token)
        assert principal is not None
        assert principal.kind == "user"
        assert principal.user is not None
        assert principal.user.id == alice.id
        assert principal.client_id is None
        assert principal.scopes is None

        client, plaintext = await db.service_clients.create(
            "reader", [user_permission.SCOPE_USERS_READ]
        )
        service_token = await db.login_service(client.client_id, plaintext)
        assert service_token is not None

        service_principal = await db.resolve_principal(service_token)
        assert service_principal is not None
        assert service_principal.kind == "service"
        assert service_principal.user is None
        assert service_principal.client_id == client.client_id
        assert service_principal.scopes == [user_permission.SCOPE_USERS_READ]

        assert await db.resolve_principal("not-a-jwt") is None
        assert await db.resolve_principal(None) is None


@pytest.mark.asyncio
async def test_revoke_tokens(db_paths):
    """local backend: revoke_tokens で発行済みトークンを失効させる (v0.4.0)。"""
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        alice = await db.users.create("alice", "testpass1", "Alice")
        token = await db.login("alice", "testpass1")
        assert token is not None
        assert (await db.verify_token_and_get_user(token)) is not None

        assert await db.users.revoke_tokens(alice.id) is True

        # 失効前に発行したトークンはもう解決できない。
        assert await db.verify_token_and_get_user(token) is None

        # 失効後に発行した新しいトークンは有効。
        new_token = await db.login("alice", "testpass1")
        assert new_token is not None
        assert (await db.verify_token_and_get_user(new_token)) is not None


@pytest.mark.asyncio
async def test_service_client_lifecycle(db_paths):
    """local backend: サービスクライアントの発行・認証・失効 (v0.2.4)。"""
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        await db.users.create("alice", "testpass1", "Alice")  # admin

        client, plaintext = await db.service_clients.create(
            "reader", [user_permission.SCOPE_USERS_READ]
        )
        assert client.scopes == [user_permission.SCOPE_USERS_READ]
        assert client.is_active is True
        assert plaintext.startswith("ups_")

        # 一覧・client_id 解決。
        assert [c.client_id for c in await db.service_clients.list()] == [
            client.client_id
        ]
        fetched = await db.service_clients.get_by_client_id(client.client_id)
        assert fetched is not None and fetched.id == client.id

        # 正しい secret でスコープ付きサービストークンを取得できる。
        token = await db.login_service(client.client_id, plaintext)
        assert token is not None
        # サービストークンはユーザーに解決できない。
        assert await db.verify_token_and_get_user(token) is None

        # 誤った secret は None。
        assert await db.login_service(client.client_id, "ups_wrong") is None

        # rotate 後は旧 secret が無効、新 secret が有効。
        new_secret = await db.service_clients.rotate_secret(client.id)
        assert new_secret is not None and new_secret != plaintext
        assert await db.login_service(client.client_id, plaintext) is None
        assert await db.login_service(client.client_id, new_secret) is not None

        # 削除後は認証不可。
        assert await db.service_clients.delete(client.id) is True
        assert await db.login_service(client.client_id, new_secret) is None


@pytest.mark.asyncio
async def test_weak_password_rejected(db_paths):
    """短すぎる／よくあるパスワードは create/update で拒否される (v0.4.0)。"""
    db_path, secret = db_paths
    assert user_permission.MIN_PASSWORD_LEN == 8
    async with Database(db_path, secret=secret) as db:
        with pytest.raises(ValueError):
            await db.users.create("alice", "short1", "Alice")

        alice = await db.users.create("alice", "testpass1", "Alice")
        with pytest.raises(ValueError):
            await db.users.update(alice.id, password="password123")


@pytest.mark.asyncio
async def test_unknown_scope_rejected(db_paths):
    """未知スコープは create でも validate_scopes でも拒否される (v0.2.4)。"""
    db_path, secret = db_paths
    user_permission.validate_scopes([user_permission.SCOPE_USERS_READ])
    with pytest.raises(Exception):
        user_permission.validate_scopes(["users:write"])

    async with Database(db_path, secret=secret) as db:
        await db.users.create("alice", "testpass1", "Alice")
        with pytest.raises(Exception):
            await db.service_clients.create("bad", ["users:write"])


@pytest.mark.asyncio
async def test_relay_client_credentials(db_paths):
    """relay backend: client-credentials でログインしスコープ内のみ読める (v0.2.4)。"""
    import asyncio

    db_path, secret = db_paths
    server_db = Database(db_path, secret=secret)
    await server_db.connect()
    await server_db.users.create("alice", "testpass1", "Alice")  # admin
    client, plaintext = await server_db.service_clients.create(
        "reader", [user_permission.SCOPE_USERS_READ]
    )

    server_task = asyncio.create_task(
        user_permission.serve(
            database=db_path,
            secret=secret,
            host="127.0.0.1",
            port=18747,
            webui=False,
        )
    )
    await asyncio.sleep(0.5)
    try:
        relay = Database("http://127.0.0.1:18747")
        await relay.connect()

        # client-credentials でログイン (内部にサービストークンを保持)。
        token = await relay.login_service(client.client_id, plaintext)
        assert token

        # users:read スコープがあるので /users は読める。
        users = await relay.users.list_all()
        assert {u.username for u in users} == {"alice"}

        # groups:read は付与していないので 403 で失敗する。
        with pytest.raises(Exception):
            await relay.groups.list_all()

        await relay.close()
    finally:
        server_task.cancel()
        try:
            await server_task
        except (asyncio.CancelledError, BaseException):
            pass
        await server_db.close()


@pytest.mark.asyncio
async def test_relay_get_by_username(db_paths):
    """Relay backend: ``get_by_username`` が動作する (v0.2.3)。

    v0.2.2 以前は relay backend では未対応でエラーになっていたが、
    v0.2.3 で ``/users?username=`` 経由で解決できるようになった。
    """
    import asyncio

    db_path, secret = db_paths
    server_db = Database(db_path, secret=secret)
    await server_db.connect()
    alice = await server_db.users.create("alice", "testpass1", "Alice")
    await server_db.users.create("bob", "testpass1", "Bob")

    server_task = asyncio.create_task(
        user_permission.serve(
            database=db_path,
            secret=secret,
            host="127.0.0.1",
            port=18746,
            webui=False,
        )
    )
    await asyncio.sleep(0.5)
    try:
        relay = Database("http://127.0.0.1:18746")
        await relay.connect()

        alice_token = await server_db.login("alice", "testpass1")
        assert alice_token

        # 既存ユーザーは relay backend 経由で解決できる。
        found = await relay.users.get_by_username("alice", token=alice_token)
        assert found is not None
        assert found.id == alice.id
        assert found.username == "alice"

        # 存在しないユーザーは None。
        missing = await relay.users.get_by_username("nobody", token=alice_token)
        assert missing is None

        await relay.close()
    finally:
        server_task.cancel()
        try:
            await server_task
        except (asyncio.CancelledError, BaseException):
            pass
        await server_db.close()


# --- 権限モデル (v0.6.0) ---


@contextlib.asynccontextmanager
async def running_server(db_path, secret, port, **options):
    task = asyncio.create_task(
        user_permission.serve(database=db_path, secret=secret, port=port, **options)
    )
    await asyncio.sleep(0.5)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_system_permissions(db_paths):
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        alice = await db.users.create("alice", "testpass1")  # admin
        bob = await db.users.create("bob", "testpass1")
        assert await db.users.permissions(alice.id) == sorted(
            user_permission.SYSTEM_PERMISSIONS
        )
        assert await db.users.permissions(bob.id) == []

        helpdesk = await db.groups.create("helpdesk")
        await db.groups.add_user(helpdesk.id, bob.id)
        await db.groups.grant(helpdesk.id, user_permission.PERM_USERS_WRITE)

        # グループ側は付与そのもの、ユーザー側は含意を展開した結果。
        assert await db.groups.permissions(helpdesk.id) == ["users:write"]
        assert await db.users.permissions(bob.id) == ["users:read", "users:write"]

        with pytest.raises(ValueError):
            await db.groups.grant(helpdesk.id, "users:typo")
        with pytest.raises(RuntimeError):
            await db.groups.grant(9999, user_permission.PERM_USERS_READ)

        assert await db.groups.revoke(helpdesk.id, "users:write") is True
        assert await db.groups.revoke(helpdesk.id, "users:write") is False
        assert await db.users.permissions(bob.id) == []


@pytest.mark.asyncio
async def test_group_roles(db_paths):
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        alice = await db.users.create("alice", "testpass1")
        bob = await db.users.create("bob", "testpass1")
        team = await db.groups.create("team")
        await db.groups.add_user(team.id, alice.id)

        assert await db.groups.role_of(team.id, alice.id) == "member"
        assert await db.groups.role_of(team.id, bob.id) is None
        assert await db.groups.set_role(team.id, alice.id, "manager") is True
        assert await db.groups.set_role(team.id, bob.id, "manager") is False
        with pytest.raises(ValueError):
            await db.groups.set_role(team.id, alice.id, "owner")

        [membership] = await db.groups.list_memberships(team.id)
        assert (membership.user.username, membership.role) == ("alice", "manager")


@pytest.mark.asyncio
async def test_app_permissions(db_paths):
    db_path, secret = db_paths
    view = Permission("wiki/page.view", "閲覧")
    edit = Permission("wiki/page.edit", "編集")
    async with Database(db_path, secret=secret) as db:
        with pytest.raises(RuntimeError):
            await db.apps.set_permissions("wiki", [view])  # 未登録のアプリ

        app = await db.apps.put("wiki", "社内 Wiki")
        assert (app.key, app.description) == ("wiki", "社内 Wiki")
        assert (await db.apps.get("wiki")).key == "wiki"
        assert await db.apps.get("blog") is None
        assert [a.key for a in await db.apps.list_all()] == ["wiki"]

        await db.apps.set_permissions("wiki", [view, edit])
        assert await db.apps.permissions("wiki") == [edit, view]
        assert view in await db.list_permissions()
        with pytest.raises(ValueError):
            await db.apps.set_permissions("wiki", [Permission("blog/x")])

        # 付与中の権限を一覧から外そうとすると失敗する。
        editors = await db.groups.create("editors")
        await db.groups.grant(editors.id, edit.name)
        with pytest.raises(ValueError):
            await db.apps.set_permissions("wiki", [view])

        # サービスクライアントには登録済みのアプリ権限も与えられる。
        client, plaintext = await db.service_clients.create("bot", [edit.name])
        access = await db.resolve_access(
            await db.login_service(client.client_id, plaintext)
        )
        assert access.can(edit.name)
        assert access.user_id is None
        assert access.principal.client_id == client.client_id

        assert await db.apps.delete("wiki") is True
        assert await db.apps.delete("wiki") is False
        assert await db.groups.permissions(editors.id) == []


@pytest.mark.asyncio
async def test_deleted_service_client_token_is_rejected(db_paths):
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as db:
        client, plaintext = await db.service_clients.create(
            "reader", [user_permission.SCOPE_USERS_READ]
        )
        token = await db.login_service(client.client_id, plaintext)
        assert await db.resolve_principal(token) is not None
        await db.service_clients.delete(client.id)
        assert await db.resolve_principal(token) is None


@pytest.mark.asyncio
async def test_permissions_same_on_local_and_relay(db_paths):
    """登録・付与・判定が local / relay で同じ呼び出し・同じ結果になる。"""
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as local:
        await local.users.create("admin", "testpass1")
        bob = await local.users.create("bob", "testpass1")
        async with running_server(db_path, secret, 18748) as url:
            async with Database(url) as relay:
                assert await relay.needs_admin_bootstrap() is False
                admin_token = await relay.login("admin", "testpass1")
                await relay.apps.put("wiki", "社内 Wiki")
                await relay.apps.set_permissions("wiki", [Permission("wiki/page.edit")])
                team = await relay.groups.create("team")
                await relay.groups.add_user(team.id, bob.id)
                await relay.groups.grant(team.id, "wiki/page.edit")
                assert await relay.groups.set_role(team.id, bob.id, "manager") is True

                bob_token = await local.login("bob", "testpass1")
                for db in (local, relay):
                    assert await db.groups.role_of(team.id, bob.id) == "manager"
                    assert await db.groups.permissions(team.id) == ["wiki/page.edit"]
                    access = await db.resolve_access(bob_token)
                    assert access.permissions == ["wiki/page.edit"]
                    assert access.can("wiki/page.edit")
                    assert not access.can("wiki/page.view")
                    assert access.is_admin is False
                    assert access.user_id == bob.id
                    assert (await db.resolve_access(admin_token)).is_admin is True
                    assert await db.resolve_access("not-a-jwt") is None
                    assert await db.resolve_access(None) is None

                # 権限不足は False ではなく例外になる。
                with pytest.raises(RuntimeError, match="403"):
                    await relay.groups.grant(
                        team.id, user_permission.PERM_ADMIN, token=bob_token
                    )


@pytest.mark.asyncio
@pytest.mark.parametrize("allow, port", [(False, 18749), (True, 18750)])
async def test_allow_registration(db_paths, allow, port):
    """認証なしの登録は既定で拒否され、allow_registration で受け付ける。"""
    db_path, secret = db_paths
    async with Database(db_path, secret=secret) as local:
        await local.users.create("admin", "testpass1")
        async with running_server(db_path, secret, port, allow_registration=allow) as url:
            async with Database(url) as relay:
                if allow:
                    created = await relay.users.create("bob", "testpass1")
                    assert created.username == "bob"
                else:
                    with pytest.raises(RuntimeError):
                        await relay.users.create("bob", "testpass1")


def _create_admin(db_path, username, password):
    return subprocess.run(
        [sys.executable, "-m", "user_permission", "create-admin"]
        + ["--database", db_path, "--username", username],
        input=password,
        capture_output=True,
        text=True,
    )


def test_cli_create_admin(db_paths):
    db_path, secret = db_paths

    weak = _create_admin(db_path, "root", "short\n")
    assert weak.returncode == 1
    assert "weak password" in weak.stderr
    assert "Traceback" not in weak.stderr

    assert _create_admin(db_path, "root", "testpass1\n").returncode == 0
    again = _create_admin(db_path, "root2", "testpass1\n")
    assert again.returncode == 1
    assert "already exists" in again.stderr

    async def check():
        async with Database(db_path, secret=secret) as db:
            token = await db.login("root", "testpass1")
            assert (await db.resolve_access(token)).is_admin is True

    asyncio.run(check())
