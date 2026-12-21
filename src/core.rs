//! # Core Logging Components
//!
//! This module contains the fundamental data structures and logic for the LogXide logging system.
//! It provides Rust implementations of Python logging concepts including loggers, log records,
//! and a hierarchical logger management system.

#![allow(dead_code)]

use std::collections::HashMap;
use std::sync::{Arc, OnceLock};
use std::thread;

use once_cell::sync::Lazy;
use parking_lot::{Mutex, RwLock};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};
use pyo3::IntoPyObjectExt;
use serde::{Deserialize, Serialize};
use serde_json::Value;

pub static LEVEL_NAMES: Lazy<RwLock<HashMap<i64, String>>> = Lazy::new(|| {
    let mut m = HashMap::new();
    m.insert(0, "NOTSET".to_string());
    m.insert(10, "DEBUG".to_string());
    m.insert(20, "INFO".to_string());
    m.insert(30, "WARNING".to_string());
    m.insert(40, "ERROR".to_string());
    m.insert(50, "CRITICAL".to_string());
    RwLock::new(m)
});

pub fn get_level_name(level: i64) -> String {
    if let Some(name) = LEVEL_NAMES.read().get(&level) {
        return name.clone();
    }
    format!("Level {level}")
}

pub fn register_level_name(level: i64, name: &str) {
    LEVEL_NAMES.write().insert(level, name.to_string());
}

/// Log levels, matching Python's logging levels.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub enum LogLevel {
    NotSet = 0,
    Debug = 10,
    Info = 20,
    Warning = 30,
    Error = 40,
    Critical = 50,
}

impl LogLevel {
    pub fn from_i64(level: i64) -> LogLevel {
        match level {
            10 => LogLevel::Debug,
            20 => LogLevel::Info,
            30 => LogLevel::Warning,
            40 => LogLevel::Error,
            50 => LogLevel::Critical,
            _ => LogLevel::NotSet,
        }
    }

    pub fn from_usize(level: usize) -> LogLevel {
        Self::from_i64(level as i64)
    }

    pub const fn as_str(self) -> &'static str {
        match self {
            LogLevel::NotSet => "NOTSET",
            LogLevel::Debug => "DEBUG",
            LogLevel::Info => "INFO",
            LogLevel::Warning => "WARNING",
            LogLevel::Error => "ERROR",
            LogLevel::Critical => "CRITICAL",
        }
    }
}

/// Convert a serde_json::Value to a Python object.
/// When `as_tuple` is true, top-level arrays become PyTuple (for `msg % args` formatting).
/// When `as_tuple` is false, arrays become PyList (for nested data like extra fields).
fn json_value_to_py_inner(py: Python, value: &Value, as_tuple: bool) -> PyResult<Py<PyAny>> {
    match value {
        Value::Null => Ok(py.None()),
        Value::Bool(b) => b.into_py_any(py),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i.into_py_any(py)
            } else if let Some(f) = n.as_f64() {
                f.into_py_any(py)
            } else {
                Ok(py.None())
            }
        }
        Value::String(s) => s.clone().into_py_any(py),
        Value::Array(arr) => {
            let items: Vec<Py<PyAny>> = arr
                .iter()
                .map(|v| json_value_to_py_inner(py, v, false)) // nested arrays always PyList
                .collect::<PyResult<Vec<_>>>()?;
            if as_tuple {
                Ok(PyTuple::new(py, &items)?.into_any().unbind())
            } else {
                Ok(pyo3::types::PyList::new(py, &items)?.into_any().unbind())
            }
        }
        Value::Object(map) => {
            let dict = PyDict::new(py);
            for (k, v) in map {
                let py_val = json_value_to_py_inner(py, v, false)?;
                dict.set_item(k, py_val)?;
            }
            Ok(dict.into_any().unbind())
        }
    }
}

/// Convert a serde_json::Value to a Python object.
/// Top-level arrays become PyTuple (needed for `msg % args` formatting).
/// Nested arrays become PyList. Objects become PyDict.
pub fn json_value_to_py(py: Python, value: &Value) -> PyResult<Py<PyAny>> {
    json_value_to_py_inner(py, value, true)
}

/// Convert a serde_json::Value to a Python object.
/// ALL arrays become PyList (for extra fields, __dict__, etc.).
pub fn json_value_to_py_as_list(py: Python, value: &Value) -> PyResult<Py<PyAny>> {
    json_value_to_py_inner(py, value, false)
}

/// Complete log record structure for compatibility with Python logging.
#[pyclass(from_py_object)]
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LogRecord {
    #[pyo3(get, set)]
    pub name: String,
    #[pyo3(get, set)]
    pub levelno: i64,
    #[pyo3(get, set)]
    pub levelname: String,
    #[pyo3(get, set)]
    pub pathname: String,
    #[pyo3(get, set)]
    pub filename: String,
    #[pyo3(get, set)]
    pub module: String,
    #[pyo3(get, set)]
    pub lineno: u32,
    #[pyo3(get, set)]
    pub func_name: String,
    #[pyo3(get, set)]
    pub created: f64,
    #[pyo3(get, set)]
    pub msecs: f64,
    #[pyo3(get, set)]
    pub relative_created: f64,
    #[pyo3(get, set)]
    pub thread: u64,
    #[pyo3(get, set)]
    pub thread_name: String,
    #[pyo3(get, set)]
    pub process_name: String,
    #[pyo3(get, set)]
    pub process: u32,
    #[pyo3(get, set)]
    pub msg: String,
    pub args: Option<Arc<Value>>,
    #[pyo3(get, set)]
    pub exc_info: Option<String>,
    #[pyo3(get, set)]
    pub exc_text: Option<String>,
    #[pyo3(get, set)]
    pub stack_info: Option<String>,
    #[pyo3(get, set)]
    pub task_name: Option<String>,
    #[serde(default)]
    pub extra: Option<HashMap<String, Value>>,
}

#[pymethods]
impl LogRecord {
    #[new]
    #[pyo3(signature = (name, levelno, pathname, lineno, msg, args=None, exc_info=None, func_name=String::new(), stack_info=None))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        name: String,
        levelno: i64,
        pathname: String,
        lineno: u32,
        msg: String,
        args: Option<Py<PyAny>>,
        exc_info: Option<String>,
        func_name: String,
        stack_info: Option<String>,
    ) -> Self {
        let args_value = args.and_then(|py_args| {
            Python::attach(|py| {
                let bound = py_args.bind(py);
                if bound.is_none() {
                    None
                } else {
                    Some(Arc::new(crate::py_logger::py_to_json_value(bound)))
                }
            })
        });

        LogRecord {
            name,
            levelno,
            levelname: "".into(),
            pathname,
            filename: "".into(),
            module: "".into(),
            lineno,
            func_name,
            created: 0.0,
            msecs: 0.0,
            relative_created: 0.0,
            thread: 0,
            thread_name: "".into(),
            process_name: "".into(),
            process: 0,
            msg,
            args: args_value,
            exc_info,
            exc_text: None,
            stack_info,
            task_name: None,
            extra: None,
        }
    }

    #[getter]
    fn args(&self, py: Python) -> PyResult<Py<PyAny>> {
        match &self.args {
            None => Ok(py.None()),
            Some(value) => json_value_to_py(py, value.as_ref()),
        }
    }

    #[setter]
    fn set_args(&mut self, py: Python, value: Py<PyAny>) -> PyResult<()> {
        let bound = value.bind(py);
        if bound.is_none() {
            self.args = None;
        } else {
            let json_val = crate::py_logger::py_to_json_value(bound);
            self.args = Some(Arc::new(json_val));
        }
        Ok(())
    }

    fn getMessage(&self, py: Python) -> PyResult<String> {
        match &self.args {
            None => Ok(self.msg.clone()),
            Some(value) => {
                let mut out = String::with_capacity(self.msg.len() + 32);
                if try_write_percent_args_rust(&self.msg, value.as_ref(), &mut out) {
                    return Ok(out);
                }
                self.format_message_via_python(py, value.as_ref())
            }
        }
    }

    #[getter]
    fn message(&self, py: Python) -> PyResult<String> {
        self.getMessage(py)
    }

    fn __getattr__(&self, py: Python, name: &str) -> PyResult<Py<PyAny>> {
        if let Some(ref extra) = self.extra {
            if let Some(value) = extra.get(name) {
                return json_value_to_py_as_list(py, value);
            }
        }
        Err(pyo3::exceptions::PyAttributeError::new_err(format!(
            "'LogRecord' object has no attribute '{name}'"
        )))
    }

    #[getter(funcName)]
    fn func_name_alias(&self) -> String {
        self.func_name.clone()
    }

    #[getter(relativeCreated)]
    fn relative_created_alias(&self) -> f64 {
        self.relative_created
    }

    #[getter(threadName)]
    fn thread_name_alias(&self) -> String {
        self.thread_name.clone()
    }

    #[getter(processName)]
    fn process_name_alias(&self) -> String {
        self.process_name.clone()
    }

    fn __setattr__(&mut self, py: Python, name: &str, value: Py<PyAny>) -> PyResult<()> {
        let bound = value.bind(py);
        match name {
            "name" => self.name = bound.extract()?,
            "levelno" => self.levelno = bound.extract()?,
            "levelname" => self.levelname = bound.extract()?,
            "pathname" => self.pathname = bound.extract()?,
            "filename" => self.filename = bound.extract()?,
            "module" => self.module = bound.extract()?,
            "lineno" => self.lineno = bound.extract()?,
            "func_name" | "funcName" => self.func_name = bound.extract()?,
            "created" => self.created = bound.extract()?,
            "msecs" => self.msecs = bound.extract()?,
            "relative_created" | "relativeCreated" => self.relative_created = bound.extract()?,
            "thread" => self.thread = bound.extract()?,
            "thread_name" | "threadName" => self.thread_name = bound.extract()?,
            "process_name" | "processName" => self.process_name = bound.extract()?,
            "process" => self.process = bound.extract()?,
            "msg" => self.msg = bound.extract()?,
            "args" => {
                if bound.is_none() {
                    self.args = None;
                } else {
                    let json_val = crate::py_logger::py_to_json_value(bound);
                    self.args = Some(Arc::new(json_val));
                }
            }
            "exc_info" => self.exc_info = bound.extract()?,
            "exc_text" => self.exc_text = bound.extract()?,
            "stack_info" => self.stack_info = bound.extract()?,
            "task_name" => self.task_name = bound.extract()?,
            _ => {
                let json_val = crate::py_logger::py_to_json_value(bound);
                let extra = self.extra.get_or_insert_with(HashMap::new);
                extra.insert(name.to_string(), json_val);
            }
        }
        Ok(())
    }

    #[getter(__dict__)]
    fn get_dict(&self, py: Python) -> PyResult<Py<PyAny>> {
        let dict = PyDict::new(py);
        dict.set_item("name", &self.name)?;
        dict.set_item("levelno", self.levelno)?;
        dict.set_item("levelname", &self.levelname)?;
        dict.set_item("pathname", &self.pathname)?;
        dict.set_item("filename", &self.filename)?;
        dict.set_item("module", &self.module)?;
        dict.set_item("lineno", self.lineno)?;
        dict.set_item("func_name", &self.func_name)?;
        dict.set_item("funcName", &self.func_name)?;
        dict.set_item("created", self.created)?;
        dict.set_item("msecs", self.msecs)?;
        dict.set_item("relative_created", self.relative_created)?;
        dict.set_item("relativeCreated", self.relative_created)?;
        dict.set_item("thread", self.thread)?;
        dict.set_item("thread_name", &self.thread_name)?;
        dict.set_item("threadName", &self.thread_name)?;
        dict.set_item("process_name", &self.process_name)?;
        dict.set_item("processName", &self.process_name)?;
        dict.set_item("process", self.process)?;
        dict.set_item("msg", &self.msg)?;
        dict.set_item("message", &self.msg)?;
        match &self.args {
            None => dict.set_item("args", py.None())?,
            Some(value) => {
                dict.set_item("args", json_value_to_py(py, value.as_ref())?)?;
            }
        }
        dict.set_item("exc_info", &self.exc_info)?;
        dict.set_item("exc_text", &self.exc_text)?;
        dict.set_item("stack_info", &self.stack_info)?;
        dict.set_item("task_name", &self.task_name)?;
        if let Some(ref extra) = self.extra {
            for (key, value) in extra {
                dict.set_item(key, json_value_to_py_as_list(py, value)?)?;
            }
        }
        Ok(dict.into_any().unbind())
    }

    fn __getitem__(&self, py: Python, name: &str) -> PyResult<Py<PyAny>> {
        match name {
            "name" => self.name.clone().into_py_any(py),
            "levelno" => self.levelno.into_py_any(py),
            "levelname" => self.levelname.clone().into_py_any(py),
            "pathname" => self.pathname.clone().into_py_any(py),
            "filename" => self.filename.clone().into_py_any(py),
            "module" => self.module.clone().into_py_any(py),
            "lineno" => self.lineno.into_py_any(py),
            "func_name" | "funcName" => self.func_name.clone().into_py_any(py),
            "created" => self.created.into_py_any(py),
            "msecs" => self.msecs.into_py_any(py),
            "relative_created" | "relativeCreated" => self.relative_created.into_py_any(py),
            "thread" => self.thread.into_py_any(py),
            "thread_name" | "threadName" => self.thread_name.clone().into_py_any(py),
            "process_name" | "processName" => self.process_name.clone().into_py_any(py),
            "process" => self.process.into_py_any(py),
            "msg" => self.msg.clone().into_py_any(py),
            "message" => self.getMessage(py)?.into_py_any(py),
            "args" => self.args(py),
            "exc_info" => self.exc_info.clone().into_py_any(py),
            "exc_text" => self.exc_text.clone().into_py_any(py),
            "stack_info" => self.stack_info.clone().into_py_any(py),
            "task_name" => self.task_name.clone().into_py_any(py),
            _ => {
                if let Some(ref extra) = self.extra {
                    if let Some(value) = extra.get(name) {
                        return json_value_to_py_as_list(py, value);
                    }
                }
                Err(pyo3::exceptions::PyKeyError::new_err(name.to_string()))
            }
        }
    }

    fn __setitem__(&mut self, py: Python, name: &str, value: Py<PyAny>) -> PyResult<()> {
        self.__setattr__(py, name, value)
    }

    fn __contains__(&self, name: &str) -> bool {
        matches!(
            name,
            "name"
                | "levelno"
                | "levelname"
                | "pathname"
                | "filename"
                | "module"
                | "lineno"
                | "func_name"
                | "funcName"
                | "created"
                | "msecs"
                | "relative_created"
                | "relativeCreated"
                | "thread"
                | "thread_name"
                | "threadName"
                | "process_name"
                | "processName"
                | "process"
                | "msg"
                | "message"
                | "args"
                | "exc_info"
                | "exc_text"
                | "stack_info"
                | "task_name"
        ) || self
            .extra
            .as_ref()
            .is_some_and(|extra| extra.contains_key(name))
    }

    #[pyo3(signature = (name, default=None))]
    fn get(&self, py: Python, name: &str, default: Option<Py<PyAny>>) -> PyResult<Py<PyAny>> {
        match self.__getitem__(py, name) {
            Ok(v) => Ok(v),
            Err(e) if e.is_instance_of::<pyo3::exceptions::PyKeyError>(py) => {
                Ok(default.unwrap_or_else(|| py.None()))
            }
            Err(e) => Err(e),
        }
    }
}

#[inline]
fn write_padded_str(s: &str, left_align: bool, width: usize, out: &mut String) {
    if width == 0 {
        out.push_str(s);
        return;
    }
    let char_len = if s.is_ascii() {
        s.len()
    } else {
        s.chars().count()
    };
    if char_len >= width {
        out.push_str(s);
        return;
    }
    let pad = width - char_len;
    if left_align {
        out.push_str(s);
        out.extend(std::iter::repeat_n(' ', pad));
    } else {
        out.extend(std::iter::repeat_n(' ', pad));
        out.push_str(s);
    }
}

#[inline]
fn write_padded_int(
    digits_with_sign: &str,
    is_negative: bool,
    left_align: bool,
    zero_pad: bool,
    width: usize,
    out: &mut String,
) {
    if width == 0 || digits_with_sign.len() >= width {
        out.push_str(digits_with_sign);
        return;
    }
    let pad = width - digits_with_sign.len();
    if left_align {
        out.push_str(digits_with_sign);
        out.extend(std::iter::repeat_n(' ', pad));
    } else if zero_pad {
        if is_negative {
            out.push('-');
            out.extend(std::iter::repeat_n('0', pad));
            out.push_str(&digits_with_sign[1..]);
        } else {
            out.extend(std::iter::repeat_n('0', pad));
            out.push_str(digits_with_sign);
        }
    } else {
        out.extend(std::iter::repeat_n(' ', pad));
        out.push_str(digits_with_sign);
    }
}

#[inline]
fn write_scalar_percent_value(
    val: &Value,
    conv: char,
    left_align: bool,
    zero_pad: bool,
    width: usize,
    out: &mut String,
) -> bool {
    use std::fmt::Write;
    if width > 4096 {
        return false;
    }
    match conv {
        's' => match val {
            Value::String(s) => {
                write_padded_str(s, left_align, width, out);
                true
            }
            Value::Number(n) => {
                let mut buf = itoa::Buffer::new();
                if let Some(i) = n.as_i64() {
                    write_padded_str(buf.format(i), left_align, width, out);
                    true
                } else if let Some(u) = n.as_u64() {
                    write_padded_str(buf.format(u), left_align, width, out);
                    true
                } else {
                    false
                }
            }
            Value::Bool(b) => {
                write_padded_str(if *b { "True" } else { "False" }, left_align, width, out);
                true
            }
            Value::Null => {
                write_padded_str("None", left_align, width, out);
                true
            }
            Value::Array(_) | Value::Object(_) => false,
        },
        'd' | 'i' | 'u' => match val {
            Value::Number(n) => {
                let mut buf = itoa::Buffer::new();
                if let Some(i) = n.as_i64() {
                    write_padded_int(buf.format(i), i < 0, left_align, zero_pad, width, out);
                    true
                } else if let Some(u) = n.as_u64() {
                    write_padded_int(buf.format(u), false, left_align, zero_pad, width, out);
                    true
                } else {
                    false
                }
            }
            Value::Bool(b) => {
                write_padded_int(
                    if *b { "1" } else { "0" },
                    false,
                    left_align,
                    zero_pad,
                    width,
                    out,
                );
                true
            }
            _ => false,
        },
        'x' if width == 0 => match val {
            Value::Number(n) => {
                if let Some(i) = n.as_i64().filter(|&v| v >= 0) {
                    let _ = write!(out, "{i:x}");
                    true
                } else if let Some(u) = n.as_u64() {
                    let _ = write!(out, "{u:x}");
                    true
                } else {
                    false
                }
            }
            Value::Bool(b) => {
                out.push(if *b { '1' } else { '0' });
                true
            }
            _ => false,
        },
        'X' if width == 0 => match val {
            Value::Number(n) => {
                if let Some(i) = n.as_i64().filter(|&v| v >= 0) {
                    let _ = write!(out, "{i:X}");
                    true
                } else if let Some(u) = n.as_u64() {
                    let _ = write!(out, "{u:X}");
                    true
                } else {
                    false
                }
            }
            Value::Bool(b) => {
                out.push(if *b { '1' } else { '0' });
                true
            }
            _ => false,
        },
        _ => false,
    }
}

/// Pure-Rust fast path for Python `%`-style message formatting (P1-3).
/// Handles positional (`%s`, `%d`, `%i`, `%u`, `%x`, `%X`, `%%`, `-`/`0` flags, width)
/// and mapping (`%(key)s`, `%(key)d`, ...) formatting without acquiring the Python GIL.
/// Returns `false` (rolling `out` back to its initial length) on any unsupported specifier,
/// float/container formatting, or arity/key/type mismatch so Python `str.__mod__` handles
/// edge cases and raises exact Python exceptions.
pub fn try_write_percent_args_rust(msg: &str, args: &Value, out: &mut String) -> bool {
    let start_len = out.len();
    let ok = match args {
        Value::Object(map) => try_write_percent_mapping(msg, map, out),
        Value::Array(items) => try_write_percent_positional(msg, items.as_slice(), out),
        scalar => try_write_percent_positional(msg, std::slice::from_ref(scalar), out),
    };
    if !ok {
        out.truncate(start_len);
    }
    ok
}

fn parse_flags_and_width(
    chars: &mut std::iter::Peekable<std::str::CharIndices<'_>>,
) -> Option<(bool, bool, usize, char)> {
    let mut left_align = false;
    let mut zero_pad = false;
    while let Some(&(_, ch)) = chars.peek() {
        if ch == '-' {
            left_align = true;
            chars.next();
        } else if ch == '0' {
            zero_pad = true;
            chars.next();
        } else {
            break;
        }
    }
    let mut width: usize = 0;
    while let Some(&(_, ch)) = chars.peek() {
        if ch.is_ascii_digit() {
            width = width
                .checked_mul(10)?
                .checked_add((ch as u8 - b'0') as usize)?;
            chars.next();
        } else {
            break;
        }
    }
    let (_, conv) = chars.next()?;
    Some((left_align, zero_pad, width, conv))
}

fn try_write_percent_positional(msg: &str, items: &[Value], out: &mut String) -> bool {
    let mut arg_idx = 0usize;
    let mut chars = msg.char_indices().peekable();
    let mut lit_start = 0usize;

    while let Some((idx, ch)) = chars.next() {
        if ch != '%' {
            continue;
        }
        if idx > lit_start {
            out.push_str(&msg[lit_start..idx]);
        }
        match chars.peek().copied() {
            Some((_, '%')) => {
                chars.next();
                out.push('%');
            }
            Some((_, '(')) | None => return false,
            Some(_) => {
                let Some((left_align, zero_pad, width, conv)) = parse_flags_and_width(&mut chars)
                else {
                    return false;
                };
                let Some(val) = items.get(arg_idx) else {
                    return false;
                };
                arg_idx += 1;
                if !write_scalar_percent_value(val, conv, left_align, zero_pad, width, out) {
                    return false;
                }
            }
        }
        lit_start = chars.peek().map_or(msg.len(), |&(next_idx, _)| next_idx);
    }

    if arg_idx != items.len() {
        return false;
    }
    if lit_start < msg.len() {
        out.push_str(&msg[lit_start..]);
    }
    true
}

fn try_write_percent_mapping(
    msg: &str,
    map: &serde_json::Map<String, Value>,
    out: &mut String,
) -> bool {
    let mut chars = msg.char_indices().peekable();
    let mut lit_start = 0usize;

    while let Some((idx, ch)) = chars.next() {
        if ch != '%' {
            continue;
        }
        if idx > lit_start {
            out.push_str(&msg[lit_start..idx]);
        }
        match chars.peek().copied() {
            Some((_, '%')) => {
                chars.next();
                out.push('%');
            }
            Some((open_idx, '(')) => {
                chars.next();
                let key_start = open_idx + 1;
                let mut key_end = None;
                for (c_idx, c_ch) in chars.by_ref() {
                    if c_ch == ')' {
                        key_end = Some(c_idx);
                        break;
                    }
                }
                let Some(end_idx) = key_end else {
                    return false;
                };
                let key = &msg[key_start..end_idx];
                let Some((left_align, zero_pad, width, conv)) = parse_flags_and_width(&mut chars)
                else {
                    return false;
                };
                let Some(val) = map.get(key) else {
                    return false;
                };
                if !write_scalar_percent_value(val, conv, left_align, zero_pad, width, out) {
                    return false;
                }
            }
            _ => return false,
        }
        lit_start = chars.peek().map_or(msg.len(), |&(next_idx, _)| next_idx);
    }

    if lit_start < msg.len() {
        out.push_str(&msg[lit_start..]);
    }
    true
}

impl LogRecord {
    fn format_message_via_python(&self, py: Python, value: &Value) -> PyResult<String> {
        let py_args = json_value_to_py(py, value)?;
        let py_msg = self.msg.as_str().into_pyobject(py)?;
        let formatted = py_msg.call_method1("__mod__", (py_args,))?;
        Ok(formatted.str()?.to_string())
    }

    /// Format `self.msg` (with optional `%`-args) directly into `out` without an intermediate
    /// `String` allocation on the native fast path, and without acquiring the GIL when
    /// `try_write_percent_args_rust` handles the pattern.
    #[inline]
    pub fn write_message_into(&self, out: &mut String) -> PyResult<()> {
        match &self.args {
            None => {
                out.push_str(&self.msg);
                Ok(())
            }
            Some(value) => {
                if try_write_percent_args_rust(&self.msg, value.as_ref(), out) {
                    return Ok(());
                }
                let formatted = Python::attach(|py| self.format_message_via_python(py, value))?;
                out.push_str(&formatted);
                Ok(())
            }
        }
    }

    pub fn get_message(&self) -> PyResult<String> {
        match &self.args {
            // Preserve the GIL-free path for literal/preformatted messages and common %-args.
            None => Ok(self.msg.clone()),
            Some(value) => {
                let mut out = String::with_capacity(self.msg.len() + 32);
                if try_write_percent_args_rust(&self.msg, value.as_ref(), &mut out) {
                    return Ok(out);
                }
                Python::attach(|py| self.format_message_via_python(py, value))
            }
        }
    }
}

pub struct Logger {
    pub name: String,
    pub level: i64,
    pub handlers: Vec<Arc<dyn crate::handler::Handler + Send + Sync>>,
    pub filters: Vec<Arc<dyn crate::filter::Filter + Send + Sync>>,
    pub parent: Option<Arc<Mutex<Logger>>>,
    pub propagate: bool,
}

pub fn create_log_record(name: String, levelno: i64, msg: String) -> LogRecord {
    create_log_record_with_extra(name, levelno, msg, None)
}

pub fn create_log_record_with_extra(
    name: String,
    levelno: i64,
    msg: String,
    extra: Option<HashMap<String, Value>>,
) -> LogRecord {
    let now = chrono::Utc::now();
    let created = now.timestamp() as f64 + now.timestamp_subsec_nanos() as f64 / 1_000_000_000.0;
    let msecs = now.timestamp_subsec_millis() as f64;

    let thread_name = crate::THREAD_NAME
        .with(|custom_name| custom_name.borrow().clone())
        .unwrap_or_else(|| {
            thread::current()
                .name()
                .map(|s| s.to_string())
                .unwrap_or_else(|| "unnamed".to_string())
        });

    LogRecord {
        name,
        levelno,
        levelname: get_level_name(levelno),
        pathname: String::new(),
        filename: String::new(),
        module: String::new(),
        lineno: 0,
        func_name: String::new(),
        created,
        msecs,
        relative_created: 0.0,
        thread: cached_thread_id(),
        thread_name,
        process_name: String::new(),
        process: cached_process_id(),
        msg,
        args: None,
        exc_info: None,
        exc_text: None,
        stack_info: None,
        task_name: None,
        extra,
    }
}

thread_local! {
    static THREAD_ID_CACHE: u64 = {
        let dbg = format!("{:?}", thread::current().id());
        dbg.trim_start_matches("ThreadId(")
            .trim_end_matches(')')
            .parse::<u64>()
            .unwrap_or(0)
    };
}

#[inline]
fn cached_thread_id() -> u64 {
    THREAD_ID_CACHE.with(|id| *id)
}

static PROCESS_ID: OnceLock<u32> = OnceLock::new();

#[inline]
fn cached_process_id() -> u32 {
    *PROCESS_ID.get_or_init(std::process::id)
}

impl Logger {
    pub fn new(name: &str) -> Self {
        Logger {
            name: name.to_string(),
            level: 0,
            handlers: Vec::new(),
            filters: Vec::new(),
            parent: None,
            propagate: true,
        }
    }

    pub fn set_level(&mut self, level: i64) {
        self.level = level;
    }

    pub fn get_effective_level(&self) -> i64 {
        if self.level != 0 {
            return self.level;
        }
        if let Some(ref parent) = self.parent {
            return parent.lock().get_effective_level();
        }
        30
    }

    pub fn add_handler(&mut self, handler: Arc<dyn crate::handler::Handler + Send + Sync>) {
        self.handlers.push(handler);
    }

    pub fn is_enabled_for(&self, level: i64) -> bool {
        level >= self.get_effective_level()
    }

    pub fn log(&self, level: i64, msg: &str) {
        if self.is_enabled_for(level) {
            let record = create_log_record(self.name.clone(), level, msg.to_string());
            self.handle(record);
        }
    }

    pub fn debug(&self, msg: &str) {
        self.log(10, msg);
    }
    pub fn info(&self, msg: &str) {
        self.log(20, msg);
    }
    pub fn warning(&self, msg: &str) {
        self.log(30, msg);
    }
    pub fn error(&self, msg: &str) {
        self.log(40, msg);
    }
    pub fn critical(&self, msg: &str) {
        self.log(50, msg);
    }

    pub fn handle(&self, record: LogRecord) {
        for filter in &self.filters {
            if !filter.filter(&record) {
                return;
            }
        }
        for handler in &self.handlers {
            let handler = handler.clone();
            let record = record.clone();
            handler.emit(&record);
        }
        if self.propagate {
            if let Some(ref parent) = self.parent {
                parent.lock().handle(record);
            }
        }
    }
}

pub struct LoggerManager {
    pub loggers: Mutex<HashMap<String, Arc<Mutex<Logger>>>>,
    pub root: Arc<Mutex<Logger>>,
}

impl Default for LoggerManager {
    fn default() -> Self {
        Self::new()
    }
}

impl LoggerManager {
    pub fn new() -> Self {
        let root_logger = Arc::new(Mutex::new(Logger::new("root")));
        LoggerManager {
            loggers: Mutex::new(HashMap::new()),
            root: root_logger.clone(),
        }
    }

    pub fn get_logger(&self, name: &str) -> Arc<Mutex<Logger>> {
        {
            let loggers = self.loggers.lock();
            if let Some(logger) = loggers.get(name) {
                return logger.clone();
            }
        }
        let parent_logger = if name != "root" {
            let parent_name = name.rsplit_once('.').map(|x| x.0).unwrap_or("root");
            Some(self.get_logger(parent_name))
        } else {
            None
        };
        let logger = Arc::new(Mutex::new(Logger::new(name)));
        if let Some(parent) = parent_logger {
            logger.lock().parent = Some(parent);
        }
        let mut loggers = self.loggers.lock();
        loggers
            .entry(name.to_string())
            .or_insert_with(|| logger)
            .clone()
    }

    pub fn get_root_logger(&self) -> Arc<Mutex<Logger>> {
        self.root.clone()
    }
}

pub static LOGGER_MANAGER: Lazy<LoggerManager> = Lazy::new(LoggerManager::new);

pub fn get_logger(name: &str) -> Arc<Mutex<Logger>> {
    LOGGER_MANAGER.get_logger(name)
}

pub fn get_root_logger() -> Arc<Mutex<Logger>> {
    LOGGER_MANAGER.get_root_logger()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn test_pure_rust_percent_positional() {
        let mut out = String::new();
        assert!(try_write_percent_args_rust(
            "user %s did %s, count=%d",
            &json!(["alice", "login", 42]),
            &mut out
        ));
        assert_eq!(out, "user alice did login, count=42");

        out.clear();
        assert!(try_write_percent_args_rust(
            "[%05d] [%-6s] [%5d] %s %d %%",
            &json!([-42, "hi", -7, true, false]),
            &mut out
        ));
        assert_eq!(out, "[-0042] [hi    ] [   -7] True 0 %");

        out.clear();
        assert!(try_write_percent_args_rust(
            "hex=%x HEX=%X null=%s",
            &json!([255, 255, null]),
            &mut out
        ));
        assert_eq!(out, "hex=ff HEX=FF null=None");
    }

    #[test]
    fn test_pure_rust_percent_mapping_and_rollback() {
        let mut out = String::from("PREFIX:");
        assert!(try_write_percent_args_rust(
            "uid=%(uid)04d role=%(role)-6s",
            &json!({"uid": 7, "role": "admin", "unused": 1}),
            &mut out
        ));
        assert_eq!(out, "PREFIX:uid=0007 role=admin ");

        // Rollback on type error ('%d' with string) so prefix is untouched
        let mut err_buf = String::from("KEEP:");
        assert!(!try_write_percent_args_rust(
            "ok=%s bad=%d",
            &json!(["fine", "not_an_int"]),
            &mut err_buf
        ));
        assert_eq!(err_buf, "KEEP:");

        // Rollback on arity mismatch
        assert!(!try_write_percent_args_rust(
            "only one %s",
            &json!(["a", "b"]),
            &mut err_buf
        ));
        assert_eq!(err_buf, "KEEP:");
    }
}
