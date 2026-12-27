# user-permission-py

![PyPI - License](https://img.shields.io/pypi/l/user-permission?cacheSeconds=0)
![PyPI - Version](https://img.shields.io/pypi/v/user-permission?cacheSeconds=0)
![Pepy Total Downloads](https://img.shields.io/pepy/dt/user-permission?cacheSeconds=0)

ユーザーとグループを管理するための非同期ライブラリ `user-permission` の **Python バインディング** です。

Rust 実装本体は別リポジトリに分離されました: **[mokuichi147/user-permission](https://github.com/mokuichi147/user-permission)**

このリポジトリは PyO3 + maturin による薄いラッパーのみを含み、PyPI パッケージ `user-permission` をビルド・公開します。

## クイックスタート (サーバーを試す)

インストール不要で、`uvx` から直接サーバーを起動できます。

```bash
uvx user-permission create-admin --username admin   # 最初の管理者を作成（パスワードは対話入力）
uvx user-permission serve --webui
```

ブラウザで <http://127.0.0.1:8000/ui> を開くと Web 管理画面が利用できます。
オプション一覧は [サーバー起動](#サーバー起動) を参照してください。

## インストール

```bash
pip install user-permission
```

依存パッケージはありません (Rust 拡張に同梱)。Python 3.9 以降の abi3 wheel を公開しています。

ソースからビルドする場合:

```bash
uv run maturin develop          # 開発用に現在の venv に組み込む
uv run maturin build --release  # リリース wheel をビルド
```

## 使い方

### 初期化

```python
import asyncio
from user_permission import Database

async def main():
    # 初回実行時にシークレットキーを自動生成（以降はファイルから読み込み）
    async with Database("app.db", secret="secret.key") as db:
        user = await db.users.create("alice", "s3cret-pass")
        group = await db.groups.create("admins")

asyncio.run(main())
```

### ユーザー管理

```python
user = await db.users.create("alice", "s3cret-pass", display_name="Alice")
user = await db.users.get_by_id(user.id)
user = await db.users.get_by_username("alice")
users = await db.users.list_all()

await db.users.update(user.id, password="new_password")
await db.users.update(user.id, display_name="Alice Smith")
await db.users.update(user.id, is_active=False)
await db.users.delete(user.id)
```

### 認証・トークン

```python
from datetime import timedelta

token = await db.login("alice", "s3cret-pass")
token = await db.login(
    "alice", "s3cret-pass", expires_delta=timedelta(hours=24)
)

# トークンを検証してユーザーを解決（無効・期限切れは None）
user = await db.verify_token_and_get_user(token)
print(user.id)          # ユーザーID
print(user.username)    # ユーザー名
print(await db.users.is_admin(user.id))  # bool
```

### グループ管理

```python
group = await db.groups.create("admins", description="Administrator group")
group = await db.groups.get_by_id(1)
group = await db.groups.get_by_name("admins")
groups = await db.groups.list_all()

await db.groups.update(group.id, description="Updated description")
await db.groups.delete(group.id)
```

### グループメンバー管理

```python
await db.groups.add_user(group.id, user.id)
await db.groups.remove_user(group.id, user.id)
members = await db.groups.get_members(group.id)
groups = await db.groups.get_user_groups(user.id)
```

メンバーには `member` / `manager` の役割があります。`manager` はサーバー経由の操作で、
自分のグループのメンバーを追加・削除できます。

```python
await db.groups.set_role(group.id, user.id, "manager")
role = await db.groups.role_of(group.id, user.id)      # メンバーでなければ None
for m in await db.groups.list_memberships(group.id):
    print(m.user.username, m.role)
```

### 権限

権限はグループに付与し、ユーザーは所属グループの権限をすべて合わせて持ちます。
UserPermission 自身を管理する**システム権限**（`PERM_ADMIN` / `PERM_USERS_READ` / `PERM_USERS_WRITE` /
`PERM_GROUPS_READ` / `PERM_GROUPS_WRITE`）と、アプリが自由に定義する**アプリ権限**（`<アプリ>/<名前>`）があります。

```python
from user_permission import PERM_USERS_READ, Permission

# アプリと権限を登録（何度呼んでも同じ結果になるので、起動時に毎回呼べる）
await db.apps.put("wiki", "社内 Wiki")
await db.apps.set_permissions("wiki", [
    Permission("wiki/page.view", "閲覧"),
    Permission("wiki/page.edit", "編集"),
])

# グループに付与 / 剥奪
await db.groups.grant(group.id, "wiki/page.edit")
await db.groups.grant(group.id, PERM_USERS_READ)
await db.groups.revoke(group.id, PERM_USERS_READ)

# トークンの持ち主が権限を持つか判定
access = await db.resolve_access(token)
if access is None:
    ...  # 401: トークンが無効
elif access.can("wiki/page.edit"):
    ...  # 許可
else:
    ...  # 403: 権限がない

await db.users.permissions(user.id)   # ユーザーの有効な権限名
await db.list_permissions()           # 付与できるすべての権限
```

`admin` はすべてのシステム権限を含みますが、アプリ権限は含みません。
有効な管理者が 1 人もいなくなる操作（最後の管理者の削除・無効化・降格など）は `ValueError`（リレーでは `RuntimeError`）になります。

> ローカル backend の各メソッドは、呼び出し元の権限を確認しません（組み込む側を信頼する設計です）。

### サーバー起動

```python
import asyncio
from user_permission import serve

asyncio.run(serve(host="0.0.0.0", port=8001, prefix="/api", webui=True))
```

CLI からも起動できます。

```bash
user-permission serve --host 0.0.0.0 --port 8001 --prefix /api --webui
```

`serve` のオプション:

| オプション | デフォルト | 説明 |
|---|---|---|
| `--host` | `127.0.0.1` | バインドアドレス |
| `--port` | `8000` | バインドポート |
| `--database` | `user_permission.db` | SQLiteデータベースのパス |
| `--secret` | `secret.key` | シークレットキーファイルのパス |
| `--prefix` | (なし) | APIルートプレフィックス（例: `/api`） |
| `--webui` | 無効 | Web管理画面を有効化 |
| `--webui-prefix` | `/ui` | 管理画面のURLプレフィックス |
| `--allow-registration` | 無効 | 認証なしのユーザー登録を受け付ける（管理者がいない間は有効にしても拒否） |

最初の管理者は `create-admin` で作成します。

```bash
user-permission create-admin --username admin --database user_permission.db
```

有効な管理者がまだいないときだけ成功します。標準入力が端末でない場合は 1 行をパスワードとして読みます。
指定したユーザーが既に存在する場合は、パスワードを変えずに管理者へ昇格します。
`--database` は `serve` と同じ値を指定してください。

### リレー（中継）

`Database` に URL を渡すと、ローカル SQLite と中央サーバーを同じインターフェースで切り替えられます。

```python
from user_permission import Database

# ファイルパス → ローカル SQLite
db = Database("app.db", secret="secret.key")

# URL → リモートサーバーへ HTTP 中継
async with Database("http://localhost:8001") as db:
    token = await db.login("alice", "s3cret-pass")
    users = await db.users.list_all()
```

`db.login(...)` で取得したトークンは Database が内部に保持し、以降のリクエストの `Authorization: Bearer` に自動付与されます。

**推奨: backend を意識しない実装。** 認証（`db.login` / `db.login_service`）、トークン検証（`db.verify_token_and_get_user`）、ユーザー・グループ操作はすべてローカル / リレーで同一の呼び出しで動作します。接続先 URL（またはファイルパス）を切り替えるだけで、アプリ側のコードを変えずにローカル運用と中央サーバー運用を行き来できます。

```python
# どちらの backend でも同じコードが動く
async def authenticate(db: Database, username: str, password: str):
    # login 失敗時は None、verify_token_and_get_user は None を渡すと None を返す
    token = await db.login(username, password)
    return await db.verify_token_and_get_user(token)
```

> サービスクライアントの**管理操作**だけは例外でローカル専用です（後述）。

### サービスクライアント認証（client-credentials）

サービス間連携向けに、平文パスワードを持たずに**読み取り専用**のスコープ付きトークンを発行できます。
クライアントには `users:read` / `groups:read` と登録済みのアプリ権限のみ付与でき、書き込みや管理操作はできません。
クライアントを削除すると、発行済みのトークンも直ちに無効になります。

```python
from user_permission import Database, SCOPE_USERS_READ

# 管理側（ローカル）でサービスクライアントを発行。secret は発行時のみ取得可能。
async with Database("app.db", secret="secret.key") as db:
    client, secret = await db.service_clients.create("reader", [SCOPE_USERS_READ])

# リレー側はサービストークンでログインし、スコープ内のみ読み取れる。
async with Database("http://localhost:8001") as relay:
    await relay.login_service(client.client_id, secret)
    users = await relay.users.list_all()  # users:read があるので OK
```

> **注意: 管理操作はローカル backend 専用です。** `service_clients.create` / `list` / `get_by_client_id` / `delete` / `rotate_secret` はリレー（URL）backend で呼ぶとエラーになります（サービスクライアントの発行・管理は中央サーバー側で行う設計のため）。一方、サービス認証（`db.login_service(...)`）はローカル / リレーのどちらでも動作します。

### バックエンド非依存のユーティリティ

ローカル / リレーのどちらでも同じ呼び出しで動作します。

```python
# トークンを検証してユーザーを解決（無効・期限切れ・サービストークンは None）
user = await db.verify_token_and_get_user(token)

# 管理者が不在なら作成して昇格（リレーでは no-op）
await db.bootstrap_admin_if_needed("admin", "s3cret-pass")
```

## 以前のバージョンからの移行（Rust コア 0.6）

- 既存の DB は起動時に自動で移行され、実行前に `<db>.pre-permissions.bak` へバックアップされます。
  以前のバージョンに戻す場合は、必ずこのバックアップを使ってください
- サーバーへの認証なしのユーザー登録は、既定で無効になりました（`allow_registration=True` / `--allow-registration` で有効化）
- JWT の `is_admin` クレームは廃止されました。`db.resolve_access(token)` を使ってください
- リレー経由の削除などが権限不足で失敗した場合、`False` ではなく例外になります
- リレー先への HTTPS 接続には TLS 1.3 が必要です
- リレー先が以前のバージョンの場合、`resolve_access` は例外になります。サーバーを先に更新してください

## REST API・権限モデル・スキーマ

REST エンドポイント仕様、各操作に必要な権限、データベーススキーマは
[Rust リポジトリの README](https://github.com/mokuichi147/user-permission#readme) を参照してください。

## 開発

```bash
# Python wheel をビルドして現在の venv に組み込む
uv run maturin develop

# Python 統合テスト
uv run --with pytest --with pytest-asyncio pytest tests/python

# リリース wheel をビルド
uv run maturin build --release
```

## リリース

`pyproject.toml` のバージョンを更新し、`v` で始まる Git タグを push すると GitHub Actions が
全プラットフォームの wheel をビルドして PyPI に公開します (詳細は `.github/workflows/release.yml`)。

## ライセンス

MIT OR Apache-2.0
