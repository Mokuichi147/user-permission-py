use std::sync::{Arc, Mutex};

use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use user_permission_core::{Access, Database, Principal, PERM_ADMIN};

use std::time::Duration;

use crate::app::{PyAppManager, PyPermission};
use crate::error::map_core_err;
use crate::group::PyGroupManager;
use crate::service_client::PyServiceClientManager;
use crate::user::{PyUser, PyUserManager};

pub(crate) type SharedDb = Arc<Mutex<Option<Database>>>;

/// The authenticated caller behind a token: either a human user
/// (`kind == "user"`, `user` populated) or a scoped service client
/// (`kind == "service"`, `client_id`/`scopes` populated).
#[pyclass(module = "user_permission", name = "Principal", get_all)]
#[derive(Clone)]
pub struct PyPrincipal {
    pub kind: String,
    pub user: Option<PyUser>,
    pub client_id: Option<String>,
    pub scopes: Option<Vec<String>>,
}

impl From<Principal> for PyPrincipal {
    fn from(p: Principal) -> Self {
        match p {
            Principal::User(user) => Self {
                kind: "user".to_string(),
                user: Some(PyUser::from(user)),
                client_id: None,
                scopes: None,
            },
            Principal::Service { client_id, scopes } => Self {
                kind: "service".to_string(),
                user: None,
                client_id: Some(client_id),
                scopes: Some(scopes),
            },
        }
    }
}

#[pymethods]
impl PyPrincipal {
    fn __repr__(&self) -> String {
        format!(
            "Principal(kind={:?}, user={:?}, client_id={:?}, scopes={:?})",
            self.kind,
            self.user.as_ref().map(|u| &u.id),
            self.client_id,
            self.scopes
        )
    }
}

/// トークンの持ち主と、解決した時点で持っている権限 (含意を展開済み)。
#[pyclass(module = "user_permission", name = "Access", get_all)]
#[derive(Clone)]
pub struct PyAccess {
    pub principal: PyPrincipal,
    pub permissions: Vec<String>,
}

impl From<Access> for PyAccess {
    fn from(a: Access) -> Self {
        Self {
            principal: PyPrincipal::from(a.principal),
            permissions: a.permissions.iter().map(str::to_string).collect(),
        }
    }
}

#[pymethods]
impl PyAccess {
    /// `permission` を持っているか。
    fn can(&self, permission: &str) -> bool {
        self.permissions.iter().any(|p| p == permission)
    }

    #[getter]
    fn is_admin(&self) -> bool {
        self.can(PERM_ADMIN)
    }

    /// 人間のユーザーならその ID。サービスクライアントなら `None`。
    #[getter]
    fn user_id(&self) -> Option<String> {
        self.principal.user.as_ref().map(|u| u.id.clone())
    }

    fn __repr__(&self) -> String {
        format!(
            "Access(principal={}, permissions={:?})",
            self.principal.__repr__(),
            self.permissions
        )
    }
}

#[pyclass(module = "user_permission", name = "Database", unsendable)]
pub struct PyDatabase {
    target: String,
    secret: Option<String>,
    pub(crate) inner: SharedDb,
}

fn lock_db(inner: &SharedDb) -> PyResult<Database> {
    inner
        .lock()
        .map_err(|_| PyRuntimeError::new_err("internal lock poisoned"))?
        .as_ref()
        .cloned()
        .ok_or_else(|| {
            PyRuntimeError::new_err("Database is not connected. Call connect() first.")
        })
}

fn pydelta_to_duration(delta: Option<&Bound<'_, PyAny>>) -> PyResult<Duration> {
    match delta {
        Some(d) => {
            let total_seconds: f64 = d.call_method0("total_seconds")?.extract()?;
            if total_seconds <= 0.0 {
                Ok(Duration::from_secs(0))
            } else {
                Ok(Duration::from_secs_f64(total_seconds))
            }
        }
        None => Ok(Duration::from_secs(3600)),
    }
}

fn extract_str(value: &Bound<'_, PyAny>) -> PyResult<String> {
    if let Ok(s) = value.extract::<String>() {
        return Ok(s);
    }
    // pathlib.Path or os.PathLike
    value.call_method0("__fspath__")?.extract()
}

#[pymethods]
impl PyDatabase {
    #[new]
    #[pyo3(signature = (backend, *, secret=None))]
    fn new(backend: &Bound<'_, PyAny>, secret: Option<&Bound<'_, PyAny>>) -> PyResult<Self> {
        let target = extract_str(backend)?;
        let secret = match secret {
            Some(s) => Some(extract_str(s)?),
            None => None,
        };
        Ok(Self {
            target,
            secret,
            inner: Arc::new(Mutex::new(None)),
        })
    }

    fn connect<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let target = self.target.clone();
        let secret = self.secret.clone();
        let inner = self.inner.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let db = Database::open(&target, secret.as_deref())
                .await
                .map_err(map_core_err)?;
            *inner.lock().expect("db lock poisoned") = Some(db);
            Ok(())
        })
    }

    fn close<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let inner = self.inner.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let db = inner.lock().expect("db lock poisoned").take();
            if let Some(db) = db {
                db.close().await.map_err(map_core_err)?;
            }
            Ok(())
        })
    }

    fn __aenter__<'py>(slf: PyRef<'py, Self>, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let target = slf.target.clone();
        let secret = slf.secret.clone();
        let inner = slf.inner.clone();
        let slf_obj: PyObject = slf.into_py(py);
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let db = Database::open(&target, secret.as_deref())
                .await
                .map_err(map_core_err)?;
            *inner.lock().expect("db lock poisoned") = Some(db);
            Ok(slf_obj)
        })
    }

    #[pyo3(signature = (*_args))]
    fn __aexit__<'py>(
        &self,
        py: Python<'py>,
        _args: &Bound<'py, pyo3::types::PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let inner = self.inner.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let db = inner.lock().expect("db lock poisoned").take();
            if let Some(db) = db {
                db.close().await.map_err(map_core_err)?;
            }
            Ok(())
        })
    }

    #[getter]
    fn users(&self) -> PyUserManager {
        PyUserManager::new(self.inner.clone())
    }

    #[getter]
    fn groups(&self) -> PyGroupManager {
        PyGroupManager::new(self.inner.clone())
    }

    #[getter]
    fn apps(&self) -> PyAppManager {
        PyAppManager::new(self.inner.clone())
    }

    #[getter]
    fn service_clients(&self) -> PyServiceClientManager {
        PyServiceClientManager::new(self.inner.clone())
    }

    #[pyo3(signature = (username, password, expires_delta=None))]
    fn login<'py>(
        &self,
        py: Python<'py>,
        username: String,
        password: String,
        expires_delta: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let inner = self.inner.clone();
        let duration = pydelta_to_duration(expires_delta)?;
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let db = lock_db(&inner)?;
            let token = db
                .login(&username, &password, duration)
                .await
                .map_err(map_core_err)?;
            Python::with_gil(|py| {
                Ok(match token {
                    Some(t) => t.into_py(py),
                    None => py.None(),
                })
            })
        })
    }

    #[pyo3(signature = (client_id, client_secret, expires_delta=None))]
    fn login_service<'py>(
        &self,
        py: Python<'py>,
        client_id: String,
        client_secret: String,
        expires_delta: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let inner = self.inner.clone();
        let duration = pydelta_to_duration(expires_delta)?;
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let db = lock_db(&inner)?;
            let token = db
                .login_service(&client_id, &client_secret, duration)
                .await
                .map_err(map_core_err)?;
            Python::with_gil(|py| {
                Ok(match token {
                    Some(t) => t.into_py(py),
                    None => py.None(),
                })
            })
        })
    }

    #[pyo3(signature = (token))]
    fn verify_token_and_get_user<'py>(
        &self,
        py: Python<'py>,
        token: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let inner = self.inner.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let Some(token) = token else {
                return Python::with_gil(|py| Ok(py.None()));
            };
            let db = lock_db(&inner)?;
            let user = db
                .verify_token_and_get_user(&token)
                .await
                .map_err(map_core_err)?;
            Python::with_gil(|py| {
                Ok(match user {
                    Some(u) => PyUser::from(u).into_py(py),
                    None => py.None(),
                })
            })
        })
    }

    #[pyo3(signature = (token))]
    fn resolve_principal<'py>(
        &self,
        py: Python<'py>,
        token: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let inner = self.inner.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let Some(token) = token else {
                return Python::with_gil(|py| Ok(py.None()));
            };
            let db = lock_db(&inner)?;
            let principal = db
                .resolve_principal(&token)
                .await
                .map_err(map_core_err)?;
            Python::with_gil(|py| {
                Ok(match principal {
                    Some(p) => PyPrincipal::from(p).into_py(py),
                    None => py.None(),
                })
            })
        })
    }

    #[pyo3(signature = (token))]
    fn resolve_access<'py>(
        &self,
        py: Python<'py>,
        token: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let inner = self.inner.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let Some(token) = token else {
                return Python::with_gil(|py| Ok(py.None()));
            };
            let db = lock_db(&inner)?;
            let access = db.resolve_access(&token).await.map_err(map_core_err)?;
            Python::with_gil(|py| {
                Ok(match access {
                    Some(a) => PyAccess::from(a).into_py(py),
                    None => py.None(),
                })
            })
        })
    }

    /// 付与できるすべての権限 (システム権限と、登録済みアプリの権限)。
    #[pyo3(signature = (*, token=None))]
    fn list_permissions<'py>(
        &self,
        py: Python<'py>,
        token: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let inner = self.inner.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let db = lock_db(&inner)?;
            let permissions = db
                .list_permissions(token.as_deref())
                .await
                .map_err(map_core_err)?;
            Python::with_gil(|py| {
                Ok(permissions
                    .into_iter()
                    .map(PyPermission::from)
                    .collect::<Vec<_>>()
                    .into_py(py))
            })
        })
    }

    /// 有効な管理者がまだ 1 人もいないか (リレーでは常に `False`)。
    fn needs_admin_bootstrap<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let inner = self.inner.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let db = lock_db(&inner)?;
            db.needs_admin_bootstrap().await.map_err(map_core_err)
        })
    }

    #[pyo3(signature = (username, password, display_name=""))]
    fn bootstrap_admin_if_needed<'py>(
        &self,
        py: Python<'py>,
        username: String,
        password: String,
        display_name: &str,
    ) -> PyResult<Bound<'py, PyAny>> {
        let inner = self.inner.clone();
        let display_name = display_name.to_string();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let db = lock_db(&inner)?;
            let user = db
                .bootstrap_admin_if_needed(&username, &password, &display_name)
                .await
                .map_err(map_core_err)?;
            Python::with_gil(|py| {
                Ok(match user {
                    Some(u) => PyUser::from(u).into_py(py),
                    None => py.None(),
                })
            })
        })
    }
}
