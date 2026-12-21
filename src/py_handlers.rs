//! Python wrapper types for Rust handlers and formatters

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;
use serde_json::Value;
use std::collections::HashMap;
use std::sync::Arc;

use crate::core::LogRecord;
use crate::formatter::{ColorFormatter, Formatter, NoOpFormatter, PythonFormatter};
use crate::globals::check_caller_info_needed;
use crate::handler::{
    DispatchMode, FileHandler, HTTPHandler, HTTPHandlerConfig, Handler, MemoryHandler, OTLPHandler,
    OTLPHandlerConfig, OverflowStrategy, RotatingFileHandler, StreamHandler,
};
use crate::py_logger::check_level;

// ============================================================================
// Formatter Bindings
// ============================================================================

/// Python binding for PythonFormatter.
/// Standard Python logging-compatible formatter.
#[pyclass(name = "Formatter")]
pub struct PyFormatter {
    pub(crate) inner: Arc<PythonFormatter>,
}

#[pymethods]
impl PyFormatter {
    /// Create a new Formatter with the specified format string.
    ///
    /// Args:
    ///     fmt: Python-style format string with %(field)s placeholders
    ///     datefmt: Optional strftime format for %(asctime)s
    #[new]
    #[pyo3(signature = (fmt="%(message)s".to_string(), datefmt=None))]
    pub fn new(fmt: String, datefmt: Option<String>) -> Self {
        check_caller_info_needed(&fmt);
        let formatter = if let Some(df) = datefmt {
            PythonFormatter::with_date_format(fmt, df)
        } else {
            PythonFormatter::new(fmt)
        };
        Self {
            inner: Arc::new(formatter),
        }
    }

    /// Format a log record.
    pub fn format(&self, record: &LogRecord) -> PyResult<String> {
        self.inner.format(record)
    }
}

/// Python binding for ColorFormatter.
/// Supports ANSI color codes for terminal output.
///
/// Additional format placeholders:
/// - %(ansi_level_color)s: ANSI color code for the log level
/// - %(ansi_reset_color)s: ANSI reset code
///
/// Example:
///     formatter = ColorFormatter(
///         "%(ansi_level_color)s%(levelname)s%(ansi_reset_color)s - %(message)s"
///     )
#[pyclass(name = "ColorFormatter")]
pub struct PyColorFormatter {
    pub(crate) inner: Arc<ColorFormatter>,
}

#[pymethods]
impl PyColorFormatter {
    /// Create a new ColorFormatter with ANSI color support.
    ///
    /// Args:
    ///     fmt: Format string with %(field)s placeholders.
    ///          Use %(ansi_level_color)s and %(ansi_reset_color)s for colors.
    ///     datefmt: Optional strftime format for %(asctime)s
    #[new]
    #[pyo3(signature = (fmt="%(ansi_level_color)s%(levelname)s%(ansi_reset_color)s - %(message)s".to_string(), datefmt=None))]
    pub fn new(fmt: String, datefmt: Option<String>) -> Self {
        check_caller_info_needed(&fmt);
        let formatter = if let Some(df) = datefmt {
            ColorFormatter::with_date_format(fmt, df)
        } else {
            ColorFormatter::new(fmt)
        };
        Self {
            inner: Arc::new(formatter),
        }
    }

    /// Format a log record with ANSI colors.
    pub fn format(&self, record: &LogRecord) -> PyResult<String> {
        self.inner.format(record)
    }
}

// ============================================================================
// Handler Bindings
// ============================================================================
#[pyclass(name = "FileHandler", subclass)]
pub struct PyFileHandler {
    pub(crate) inner: Arc<FileHandler>,
}

#[pymethods]
impl PyFileHandler {
    #[new]
    fn new(filename: String) -> PyResult<Self> {
        let h = FileHandler::new(filename).map_err(|e| PyValueError::new_err(e.to_string()))?;
        Ok(Self { inner: Arc::new(h) })
    }

    #[pyo3(name = "setLevel")]
    fn setLevel(&self, py: Python, level: &Bound<PyAny>) -> PyResult<()> {
        let level_int = check_level(py, level)?;
        self.inner.set_level(level_int);
        Ok(())
    }

    /// Set the flush level. Records at or above this level trigger immediate flush.
    /// Default is ERROR (40).
    #[pyo3(name = "setFlushLevel")]
    fn set_flush_level(&self, py: Python, level: &Bound<PyAny>) -> PyResult<()> {
        let level_int = check_level(py, level)?;
        self.inner.set_flush_level(level_int);
        Ok(())
    }

    /// Get the current flush level.
    #[pyo3(name = "getFlushLevel")]
    fn get_flush_level(&self) -> PyResult<i64> {
        Ok(self.inner.get_flush_level())
    }

    /// Set an error callback function.
    #[pyo3(name = "setErrorCallback")]
    fn set_error_callback(&self, py: Python, callback: Option<Py<PyAny>>) -> PyResult<()> {
        match callback {
            Some(cb) => {
                let cb = cb.clone_ref(py);
                self.inner
                    .set_error_callback(Some(Arc::new(move |msg: String| {
                        Python::attach(|py| {
                            if let Err(error) = cb.call1(py, (msg,)) {
                                error.write_unraisable(py, Some(cb.bind(py)));
                            }
                        });
                    })));
            }
            None => {
                self.inner.set_error_callback(None);
            }
        }
        Ok(())
    }

    fn flush(&self, py: Python) -> PyResult<()> {
        py.detach(|| self.inner.flush());
        Ok(())
    }

    fn emit(&self, _py: Python, record: &Bound<PyAny>) -> PyResult<()> {
        let rust_record = record.extract::<LogRecord>()?;
        self.inner.emit(&rust_record);
        Ok(())
    }

    #[pyo3(name = "setFormatterSpec", signature = (fmt=None, datefmt=None))]
    fn set_formatter_spec(&self, fmt: Option<String>, datefmt: Option<String>) -> PyResult<()> {
        match fmt {
            Some(f) => {
                check_caller_info_needed(&f);
                let formatter: Arc<dyn Formatter + Send + Sync> = match datefmt {
                    Some(df) => Arc::new(PythonFormatter::with_date_format(f, df)),
                    None => Arc::new(PythonFormatter::new(f)),
                };
                self.inner.set_formatter_instance(formatter);
            }
            None => self.inner.set_formatter_instance(Arc::new(NoOpFormatter)),
        }
        self.inner.set_dispatch_mode(DispatchMode::Native);
        Ok(())
    }

    #[pyo3(name = "setPythonDispatch")]
    fn set_python_dispatch(&self) -> PyResult<()> {
        self.inner.set_formatter_instance(Arc::new(NoOpFormatter));
        self.inner.set_dispatch_mode(DispatchMode::Python);
        Ok(())
    }

    #[pyo3(name = "isNative")]
    fn is_native(&self) -> PyResult<bool> {
        Ok(self.inner.dispatch_mode() == DispatchMode::Native)
    }
}

#[pyclass(name = "StreamHandler", subclass)]
pub struct PyStreamHandler {
    pub(crate) inner: Arc<StreamHandler>,
}

#[pymethods]
impl PyStreamHandler {
    #[new]
    #[pyo3(signature = (stream=None))]
    fn new(stream: Option<&str>) -> PyResult<Self> {
        let h = match stream {
            Some("stdout") => StreamHandler::stdout(),
            _ => StreamHandler::stderr(),
        };
        Ok(Self { inner: Arc::new(h) })
    }

    #[pyo3(name = "setLevel")]
    fn setLevel(&self, py: Python, level: &Bound<PyAny>) -> PyResult<()> {
        let level_int = check_level(py, level)?;
        self.inner.set_level(level_int);
        Ok(())
    }

    fn flush(&self, py: Python) -> PyResult<()> {
        py.detach(|| self.inner.flush());
        Ok(())
    }

    fn shutdown(&self, py: Python) -> PyResult<()> {
        py.detach(|| self.inner.shutdown());
        Ok(())
    }

    #[pyo3(name = "get_metrics")]
    fn get_metrics<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let (emitted, queue_dropped) = self.inner.metrics_snapshot();
        let dict = PyDict::new(py);
        dict.set_item("emitted", emitted)?;
        dict.set_item("queue_dropped", queue_dropped)?;
        Ok(dict)
    }

    /// Set an error callback function.
    #[pyo3(name = "setErrorCallback")]
    fn set_error_callback(&self, py: Python, callback: Option<Py<PyAny>>) -> PyResult<()> {
        match callback {
            Some(cb) => {
                let cb = cb.clone_ref(py);
                self.inner
                    .set_error_callback(Some(Arc::new(move |msg: String| {
                        Python::attach(|py| {
                            if let Err(error) = cb.call1(py, (msg,)) {
                                error.write_unraisable(py, Some(cb.bind(py)));
                            }
                        });
                    })));
            }
            None => {
                self.inner.set_error_callback(None);
            }
        }
        Ok(())
    }

    fn emit(&self, _py: Python, record: &Bound<PyAny>) -> PyResult<()> {
        let rust_record = record.extract::<LogRecord>()?;
        self.inner.emit(&rust_record);
        Ok(())
    }

    #[pyo3(name = "setFormatterSpec", signature = (fmt=None, datefmt=None))]
    fn set_formatter_spec(&self, fmt: Option<String>, datefmt: Option<String>) -> PyResult<()> {
        match fmt {
            Some(f) => {
                check_caller_info_needed(&f);
                let formatter: Arc<dyn Formatter + Send + Sync> = match datefmt {
                    Some(df) => Arc::new(PythonFormatter::with_date_format(f, df)),
                    None => Arc::new(PythonFormatter::new(f)),
                };
                self.inner.set_formatter_instance(formatter);
            }
            None => self.inner.set_formatter_instance(Arc::new(NoOpFormatter)),
        }
        self.inner.set_dispatch_mode(DispatchMode::Native);
        Ok(())
    }

    #[pyo3(name = "setPythonDispatch")]
    fn set_python_dispatch(&self) -> PyResult<()> {
        self.inner.set_formatter_instance(Arc::new(NoOpFormatter));
        self.inner.set_dispatch_mode(DispatchMode::Python);
        Ok(())
    }

    #[pyo3(name = "isNative")]
    fn is_native(&self) -> PyResult<bool> {
        Ok(self.inner.dispatch_mode() == DispatchMode::Native)
    }
}

#[pyclass(name = "RotatingFileHandler", subclass)]
pub struct PyRotatingFileHandler {
    pub(crate) inner: Arc<RotatingFileHandler>,
}

#[pymethods]
impl PyRotatingFileHandler {
    #[new]
    #[pyo3(signature = (filename, max_bytes=10485760, backup_count=5))]
    fn new(filename: String, max_bytes: u64, backup_count: u32) -> PyResult<Self> {
        let h = RotatingFileHandler::new(filename, max_bytes, backup_count)
            .map_err(|e| PyValueError::new_err(e.to_string()))?;
        Ok(Self { inner: Arc::new(h) })
    }

    #[pyo3(name = "setLevel")]
    fn setLevel(&self, py: Python, level: &Bound<PyAny>) -> PyResult<()> {
        let level_int = check_level(py, level)?;
        self.inner.set_level(level_int);
        Ok(())
    }

    /// Set the flush level. Records at or above this level trigger immediate flush.
    #[pyo3(name = "setFlushLevel")]
    fn set_flush_level(&self, py: Python, level: &Bound<PyAny>) -> PyResult<()> {
        let level_int = check_level(py, level)?;
        self.inner.set_flush_level(level_int);
        Ok(())
    }

    /// Get the current flush level.
    #[pyo3(name = "getFlushLevel")]
    fn get_flush_level(&self) -> PyResult<i64> {
        Ok(self.inner.get_flush_level())
    }

    /// Set an error callback function.
    #[pyo3(name = "setErrorCallback")]
    fn set_error_callback(&self, py: Python, callback: Option<Py<PyAny>>) -> PyResult<()> {
        match callback {
            Some(cb) => {
                let cb = cb.clone_ref(py);
                self.inner
                    .set_error_callback(Some(Arc::new(move |msg: String| {
                        Python::attach(|py| {
                            if let Err(error) = cb.call1(py, (msg,)) {
                                error.write_unraisable(py, Some(cb.bind(py)));
                            }
                        });
                    })));
            }
            None => {
                self.inner.set_error_callback(None);
            }
        }
        Ok(())
    }

    fn flush(&self, py: Python) -> PyResult<()> {
        py.detach(|| self.inner.flush());
        Ok(())
    }

    fn emit(&self, _py: Python, record: &Bound<PyAny>) -> PyResult<()> {
        let rust_record = record.extract::<LogRecord>()?;
        self.inner.emit(&rust_record);
        Ok(())
    }

    #[pyo3(name = "setFormatterSpec", signature = (fmt=None, datefmt=None))]
    fn set_formatter_spec(&self, fmt: Option<String>, datefmt: Option<String>) -> PyResult<()> {
        match fmt {
            Some(f) => {
                check_caller_info_needed(&f);
                let formatter: Arc<dyn Formatter + Send + Sync> = match datefmt {
                    Some(df) => Arc::new(PythonFormatter::with_date_format(f, df)),
                    None => Arc::new(PythonFormatter::new(f)),
                };
                self.inner.set_formatter_instance(formatter);
            }
            None => self.inner.set_formatter_instance(Arc::new(NoOpFormatter)),
        }
        self.inner.set_dispatch_mode(DispatchMode::Native);
        Ok(())
    }

    #[pyo3(name = "setPythonDispatch")]
    fn set_python_dispatch(&self) -> PyResult<()> {
        self.inner.set_formatter_instance(Arc::new(NoOpFormatter));
        self.inner.set_dispatch_mode(DispatchMode::Python);
        Ok(())
    }

    #[pyo3(name = "isNative")]
    fn is_native(&self) -> PyResult<bool> {
        Ok(self.inner.dispatch_mode() == DispatchMode::Native)
    }
}

#[pyclass(name = "HTTPHandler", subclass)]
pub struct PyHTTPHandler {
    pub(crate) inner: Arc<HTTPHandler>,
}

impl Drop for PyHTTPHandler {
    fn drop(&mut self) {}
}

#[pymethods]
impl PyHTTPHandler {
    #[new]
    #[pyo3(signature = (
        url,
        headers=None,
        capacity=10000,
        batch_size=1000,
        flush_interval=30,
        global_context=None,
        transform_callback=None,
        context_provider=None,
        error_callback=None,
        overflow="block"
    ))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python,
        url: String,
        headers: Option<HashMap<String, String>>,
        capacity: usize,
        batch_size: usize,
        flush_interval: u64,
        global_context: Option<&Bound<PyAny>>,
        transform_callback: Option<Py<PyAny>>,
        context_provider: Option<Py<PyAny>>,
        error_callback: Option<Py<PyAny>>,
        overflow: &str,
    ) -> PyResult<Self> {
        let h_map = headers.unwrap_or_default();

        let global_ctx: HashMap<String, Value> = match global_context {
            None => HashMap::new(),
            Some(ctx) if ctx.is_none() => HashMap::new(),
            Some(ctx) => crate::py_logger::extract_str_keyed_json_map(ctx).ok_or_else(|| {
                pyo3::exceptions::PyTypeError::new_err(
                    "global_context must be a dict or frozendict",
                )
            })?,
        };

        let config = HTTPHandlerConfig {
            url,
            headers: h_map,
            global_context: global_ctx,
            transform_callback: transform_callback.map(|cb| cb.clone_ref(py)),
            context_provider: context_provider.map(|cb| cb.clone_ref(py)),
            error_callback: error_callback.map(|cb| cb.clone_ref(py)),
            overflow: OverflowStrategy::from_overflow_str(overflow),
        };

        let h = HTTPHandler::with_config(config, capacity, batch_size, flush_interval);
        Ok(Self { inner: Arc::new(h) })
    }

    #[pyo3(name = "setLevel")]
    fn setLevel(&self, py: Python, level: &Bound<PyAny>) -> PyResult<()> {
        let level_int = check_level(py, level)?;
        self.inner.set_level(level_int);
        Ok(())
    }

    fn flush(&self, py: Python) -> PyResult<()> {
        py.detach(|| self.inner.flush());
        Ok(())
    }

    fn shutdown(&self, py: Python) -> PyResult<()> {
        py.detach(|| self.inner.shutdown());
        Ok(())
    }

    #[pyo3(name = "get_metrics")]
    fn get_metrics<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let (emitted, sink_acknowledged, queue_dropped, delivery_failed) =
            self.inner.metrics_snapshot();
        let in_flight = emitted
            .saturating_sub(sink_acknowledged)
            .saturating_sub(queue_dropped)
            .saturating_sub(delivery_failed);
        let dict = PyDict::new(py);
        dict.set_item("emitted", emitted)?;
        dict.set_item("sink_acknowledged", sink_acknowledged)?;
        dict.set_item("queue_dropped", queue_dropped)?;
        dict.set_item("delivery_failed", delivery_failed)?;
        dict.set_item("in_flight", in_flight)?;
        Ok(dict)
    }

    /// Set the flush level. Records at or above this level trigger immediate flush.
    /// Default is ERROR (40). Use logging.CRITICAL (50) to flush only on critical.
    /// Use logging.DEBUG (10) to flush on every record.
    #[pyo3(name = "setFlushLevel")]
    fn set_flush_level(&self, py: Python, level: &Bound<PyAny>) -> PyResult<()> {
        let level_int = check_level(py, level)?;
        self.inner.set_flush_level(level_int);
        Ok(())
    }

    /// Get the current flush level.
    #[pyo3(name = "getFlushLevel")]
    fn get_flush_level(&self) -> PyResult<i64> {
        Ok(self.inner.get_flush_level())
    }

    fn emit(&self, _py: Python, record: &Bound<PyAny>) -> PyResult<()> {
        let rust_record = record.extract::<LogRecord>()?;
        self.inner.emit(&rust_record);
        Ok(())
    }
}

#[pyclass(name = "OTLPHandler", subclass)]
pub struct PyOTLPHandler {
    pub(crate) inner: Arc<OTLPHandler>,
}

impl Drop for PyOTLPHandler {
    fn drop(&mut self) {}
}

#[pymethods]
impl PyOTLPHandler {
    #[new]
    #[pyo3(signature = (
        url,
        headers=None,
        service_name="unknown_service".to_string(),
        capacity=10000,
        batch_size=1000,
        flush_interval=30,
        error_callback=None,
        overflow="block"
    ))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python,
        url: String,
        headers: Option<HashMap<String, String>>,
        service_name: String,
        capacity: usize,
        batch_size: usize,
        flush_interval: u64,
        error_callback: Option<Py<PyAny>>,
        overflow: &str,
    ) -> PyResult<Self> {
        let h_map = headers.unwrap_or_default();

        let config = OTLPHandlerConfig {
            url,
            headers: h_map,
            service_name,
            error_callback: error_callback.map(|cb| cb.clone_ref(py)),
            overflow: OverflowStrategy::from_overflow_str(overflow),
        };

        let h = OTLPHandler::with_config(config, capacity, batch_size, flush_interval);
        Ok(Self { inner: Arc::new(h) })
    }

    #[pyo3(name = "setLevel")]
    fn setLevel(&self, py: Python, level: &Bound<PyAny>) -> PyResult<()> {
        let level_int = check_level(py, level)?;
        self.inner.set_level(level_int);
        Ok(())
    }

    fn flush(&self, py: Python) -> PyResult<()> {
        py.detach(|| self.inner.flush());
        Ok(())
    }

    fn shutdown(&self, py: Python) -> PyResult<()> {
        py.detach(|| self.inner.shutdown());
        Ok(())
    }

    #[pyo3(name = "get_metrics")]
    fn get_metrics<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let (emitted, sink_acknowledged, queue_dropped, delivery_failed) =
            self.inner.metrics_snapshot();
        let in_flight = emitted
            .saturating_sub(sink_acknowledged)
            .saturating_sub(queue_dropped)
            .saturating_sub(delivery_failed);
        let dict = PyDict::new(py);
        dict.set_item("emitted", emitted)?;
        dict.set_item("sink_acknowledged", sink_acknowledged)?;
        dict.set_item("queue_dropped", queue_dropped)?;
        dict.set_item("delivery_failed", delivery_failed)?;
        dict.set_item("in_flight", in_flight)?;
        Ok(dict)
    }

    fn emit(&self, _py: Python, record: &Bound<PyAny>) -> PyResult<()> {
        let rust_record = record.extract::<LogRecord>()?;
        self.inner.emit(&rust_record);
        Ok(())
    }
}

#[pyclass(name = "MemoryHandler", subclass)]
pub struct PyMemoryHandler {
    pub(crate) inner: Arc<MemoryHandler>,
}

impl Default for PyMemoryHandler {
    fn default() -> Self {
        Self::new()
    }
}

impl Drop for PyMemoryHandler {
    fn drop(&mut self) {}
}

#[pymethods]
impl PyMemoryHandler {
    #[new]
    pub fn new() -> Self {
        Self {
            inner: Arc::new(MemoryHandler::new()),
        }
    }

    /// Returns all captured log records.
    #[pyo3(name = "getRecords")]
    pub fn get_records(&self) -> Vec<LogRecord> {
        self.inner.get_records()
    }

    /// Alias for getRecords() - Python naming convention.
    #[getter]
    pub fn records(&self) -> Vec<LogRecord> {
        self.inner.get_records()
    }

    /// Returns all captured messages as a single newline-separated string.
    /// Compatible with pytest caplog.text
    #[getter]
    pub fn text(&self) -> PyResult<String> {
        self.inner.get_text()
    }

    /// Returns record tuples in pytest caplog format: (logger_name, level_num, message).
    /// Compatible with pytest caplog.record_tuples
    #[getter]
    pub fn record_tuples(&self) -> PyResult<Vec<(String, i64, String)>> {
        self.inner.get_record_tuples()
    }

    /// Clear all captured records.
    pub fn clear(&self) {
        self.inner.clear();
    }

    #[pyo3(name = "setLevel")]
    pub fn set_level(&self, py: Python, level: &Bound<PyAny>) -> PyResult<()> {
        let level_int = check_level(py, level)?;
        self.inner.set_level(level_int);
        Ok(())
    }

    pub fn flush(&self) -> PyResult<()> {
        Ok(())
    }

    pub fn shutdown(&self) -> PyResult<()> {
        Ok(())
    }

    pub fn emit(&self, _py: Python, record: &Bound<PyAny>) -> PyResult<()> {
        let rust_record = record.extract::<LogRecord>()?;
        self.inner.emit(&rust_record);
        Ok(())
    }
}
