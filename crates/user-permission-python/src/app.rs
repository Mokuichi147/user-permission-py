use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use user_permission_core::{App, Permission};

use crate::database::SharedDb;
use crate::error::map_core_err;

#[pyclass(module = "user_permission", name = "App", get_all)]
#[derive(Clone)]
pub struct PyApp {
    pub key: String,
    pub description: String,
    pub created_at: String,
    pub updated_at: String,
}

impl From<App> for PyApp {
    fn from(a: App) -> Self {
        Self {
            key: a.key,
            description: a.description,
            created_at: a.created_at,
            updated_at: a.updated_at,
        }
    }
}

#[pymethods]
impl PyApp {
    fn __repr__(&self) -> String {
        format!(
            "App(key={:?}, description={:?})",
            self.key, self.description
        )
    }
}

/// グループに付与できる権限。`AppManager.set_permissions` の入力にも使う。
#[pyclass(module = "user_permission", name = "Permission", get_all, frozen, eq, hash)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub struct PyPermission {
    pub name: String,
    pub description: String,
}

impl From<Permission> for PyPermission {
    fn from(p: Permission) -> Self {
        Self {
            name: p.name,
            description: p.description,
        }
    }
}

#[pymethods]
impl PyPermission {
    #[new]
    #[pyo3(signature = (name, description=String::new()))]
    fn new(name: String, description: String) -> Self {
        Self { name, description }
    }

    fn __repr__(&self) -> String {
        format!(
            "Permission(name={:?}, description={:?})",
            self.name, self.description
        )
    }
}

#[pyclass(module = "user_permission", name = "AppManager", unsendable)]
pub struct PyAppManager {
    db: SharedDb,
}

impl PyAppManager {
    pub(crate) fn new(db: SharedDb) -> Self {
        Self { db }
    }
}

fn get_db(db: &SharedDb) -> PyResult<user_permission_core::Database> {
    db.lock()
        .expect("db lock poisoned")
        .as_ref()
        .cloned()
        .ok_or_else(|| {
            PyRuntimeError::new_err("Database is not connected. Call connect() first.")
        })
}

#[pymethods]
impl PyAppManager {
    /// アプリを登録する。登録済みなら説明を更新する。
    #[pyo3(signature = (key, description, *, token=None))]
    fn put<'py>(
        &self,
        py: Python<'py>,
        key: String,
        description: String,
        token: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let db = get_db(&self.db)?;
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let app = db
                .apps()
                .put(&key, &description, token.as_deref())
                .await
                .map_err(map_core_err)?;
            Python::with_gil(|py| Ok(PyApp::from(app).into_py(py)))
        })
    }

    /// アプリを取得する。未登録なら `None`。
    #[pyo3(signature = (key, *, token=None))]
    fn get<'py>(
        &self,
        py: Python<'py>,
        key: String,
        token: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let db = get_db(&self.db)?;
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let app = db
                .apps()
                .get(&key, token.as_deref())
                .await
                .map_err(map_core_err)?;
            Python::with_gil(|py| {
                Ok(match app {
                    Some(a) => PyApp::from(a).into_py(py),
                    None => py.None(),
                })
            })
        })
    }

    /// 登録済みのアプリをすべて返す。
    #[pyo3(signature = (*, token=None))]
    fn list_all<'py>(
        &self,
        py: Python<'py>,
        token: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let db = get_db(&self.db)?;
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let items = db
                .apps()
                .list_all(token.as_deref())
                .await
                .map_err(map_core_err)?;
            Python::with_gil(|py| {
                Ok(items
                    .into_iter()
                    .map(PyApp::from)
                    .collect::<Vec<_>>()
                    .into_py(py))
            })
        })
    }

    /// アプリを、その権限とすべての付与ごと削除する。
    #[pyo3(signature = (key, *, token=None))]
    fn delete<'py>(
        &self,
        py: Python<'py>,
        key: String,
        token: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let db = get_db(&self.db)?;
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            db.apps()
                .delete(&key, token.as_deref())
                .await
                .map_err(map_core_err)
        })
    }

    /// アプリが定義している権限を返す。
    #[pyo3(signature = (key, *, token=None))]
    fn permissions<'py>(
        &self,
        py: Python<'py>,
        key: String,
        token: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let db = get_db(&self.db)?;
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let items = db
                .apps()
                .permissions(&key, token.as_deref())
                .await
                .map_err(map_core_err)?;
            Python::with_gil(|py| {
                Ok(items
                    .into_iter()
                    .map(PyPermission::from)
                    .collect::<Vec<_>>()
                    .into_py(py))
            })
        })
    }

    /// アプリの権限一覧を `permissions` で置き換える。
    #[pyo3(signature = (key, permissions, *, token=None))]
    fn set_permissions<'py>(
        &self,
        py: Python<'py>,
        key: String,
        permissions: Vec<PyPermission>,
        token: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let permissions: Vec<Permission> = permissions
            .into_iter()
            .map(|p| Permission::new(p.name, p.description))
            .collect();
        let db = get_db(&self.db)?;
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            db.apps()
                .set_permissions(&key, &permissions, token.as_deref())
                .await
                .map_err(map_core_err)
        })
    }
}
