//! # Log Handlers
//!
//! StreamHandler, HTTPHandler, OTLPHandler use crossbeam channels + background threads
//! for non-blocking emit(). FileHandler and RotatingFileHandler use synchronous direct writes.

use pyo3::prelude::*;
use pyo3::types::PyDict;
use serde_json::Value;
use std::collections::HashMap;
use std::fs::{File, OpenOptions};
use std::io::{BufWriter, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicI64, AtomicU64, AtomicU8, Ordering};
use std::sync::Arc;
use std::thread::JoinHandle;
use std::time::Duration;

use crate::core::LogRecord;
use crate::filter::Filter;
use crate::formatter::{Formatter, NoOpFormatter};

type ErrorCallback = Arc<dyn Fn(String) + Send + Sync>;

/// Report a handled native failure through Python's redirected stderr, without record data.
/// Called only after releasing handler locks; the successful native path stays GIL-free.
pub(crate) fn report_error(message: &str) {
    Python::attach(|py| {
        let result = py.import("sys").and_then(|sys| {
            sys.getattr("stderr")?
                .call_method1("write", (format!("[LogXide Error] {message}\n"),))
        });
        if let Err(error) = result {
            // stderr itself can fail (e.g. a broken pipe). Do not panic while reporting it.
            let _ = writeln!(
                std::io::stderr(),
                "[LogXide Error] {message}; stderr failed: {error}"
            );
        }
    });
}

fn default_formatter() -> Arc<dyn Formatter + Send + Sync> {
    Arc::new(NoOpFormatter)
}

thread_local! {
    /// True while the current thread is running the GIL-released (detached) producer
    /// dispatch (§4). In that window a Block send may block indefinitely without risking
    /// a same-GIL-sink deadlock, so it uses a true blocking send() instead of the
    /// Phase-2 bounded send_timeout.
    static BLOCK_CAN_WAIT: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
}

/// RAII scope marking the current thread as running detached (GIL-released) dispatch.
pub struct BlockWaitGuard;

impl BlockWaitGuard {
    pub fn enter() -> Self {
        BLOCK_CAN_WAIT.with(|c| c.set(true));
        BlockWaitGuard
    }
}

impl Drop for BlockWaitGuard {
    fn drop(&mut self) {
        BLOCK_CAN_WAIT.with(|c| c.set(false));
    }
}

fn block_can_wait() -> bool {
    BLOCK_CAN_WAIT.with(|c| c.get())
}

/// Runtime dispatch decision for a text-sink handler, shared with the Python wrapper via
/// the `_inner` Arc. Native = the Rust handler formats+writes directly (GIL-released fast
/// path). Python = the wrapper's `handle()` runs in Python (custom Formatter / {,$ style /
/// handler-level Python filter fallback).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum DispatchMode {
    Native = 0,
    Python = 1,
}

impl DispatchMode {
    fn from_u8(v: u8) -> Self {
        if v == DispatchMode::Python as u8 {
            DispatchMode::Python
        } else {
            DispatchMode::Native
        }
    }
}

pub trait Handler: Send + Sync {
    fn emit(&self, record: &LogRecord);
    fn flush(&self);
    /// Stop the handler's background worker (if any), draining/joining as appropriate.
    /// Default no-op for synchronous handlers (File/Stream/Rotating/Memory).
    fn shutdown(&self) {}
    /// Current dispatch mode. Defaults to Native; text-sink handlers override with an
    /// AtomicU8-backed flag so the wrapper can flip them to Python for fallback formatting.
    fn dispatch_mode(&self) -> DispatchMode {
        DispatchMode::Native
    }
    /// Set the dispatch mode. Default no-op (HTTP/OTLP/Memory never fall back).
    fn set_dispatch_mode(&self, _mode: DispatchMode) {}
    #[allow(dead_code)]
    fn set_formatter(&mut self, formatter: Arc<dyn Formatter + Send + Sync>);
    #[allow(dead_code)]
    fn add_filter(&mut self, filter: Arc<dyn Filter + Send + Sync>);
}

// ============================================================================
// StreamHandler — non-blocking stdout/stderr via background thread
// ============================================================================

#[derive(Clone, Copy)]
pub enum StreamDestination {
    Stdout,
    Stderr,
}

type FlushAck = Option<crossbeam_channel::Sender<()>>;

const MAX_DROP_OLDEST_RETRIES: usize = 64;

pub struct StreamHandler {
    sender: crossbeam_channel::Sender<String>,
    drop_rx: crossbeam_channel::Receiver<String>,
    flush_signal: crossbeam_channel::Sender<FlushAck>,
    level: AtomicI64,
    dispatch_mode: AtomicU8,
    overflow: OverflowStrategy,
    flush_timeout: Duration,
    shutdown: Arc<AtomicBool>,
    stopped: AtomicBool,
    join_handle: parking_lot::Mutex<Option<JoinHandle<()>>>,
    emitted: AtomicU64,
    queue_dropped: AtomicU64,
    formatter: parking_lot::Mutex<Arc<dyn Formatter + Send + Sync>>,
    error_callback: Arc<parking_lot::Mutex<Option<ErrorCallback>>>,
}

impl StreamHandler {
    fn new_with_dest(dest: StreamDestination) -> Self {
        let (tx, rx) = crossbeam_channel::bounded::<String>(8192);
        let drop_rx = rx.clone();
        let (flush_tx, flush_rx) = crossbeam_channel::bounded::<FlushAck>(32);
        let shutdown = Arc::new(AtomicBool::new(false));
        let shutdown_clone = shutdown.clone();

        let error_callback = Arc::new(parking_lot::Mutex::new(None));
        let worker_callback = error_callback.clone();
        let handle = std::thread::Builder::new()
            .name("logxide-stream".into())
            .spawn(move || {
                loop {
                    // Drain any explicit flush requests
                    while let Ok(ack) = flush_rx.try_recv() {
                        while let Ok(msg) = rx.try_recv() {
                            Self::write_to_dest(dest, &msg, &worker_callback);
                        }
                        if let Some(ack_tx) = ack {
                            let _ = ack_tx.try_send(());
                        }
                    }

                    if shutdown_clone.load(Ordering::Relaxed) {
                        while let Ok(msg) = rx.try_recv() {
                            Self::write_to_dest(dest, &msg, &worker_callback);
                        }
                        while let Ok(ack) = flush_rx.try_recv() {
                            if let Some(ack_tx) = ack {
                                let _ = ack_tx.try_send(());
                            }
                        }
                        break;
                    }

                    match rx.recv_timeout(Duration::from_millis(50)) {
                        Ok(msg) => {
                            Self::write_to_dest(dest, &msg, &worker_callback);
                        }
                        Err(crossbeam_channel::RecvTimeoutError::Timeout) => {}
                        Err(crossbeam_channel::RecvTimeoutError::Disconnected) => {
                            while let Ok(msg) = rx.try_recv() {
                                Self::write_to_dest(dest, &msg, &worker_callback);
                            }
                            while let Ok(ack) = flush_rx.try_recv() {
                                if let Some(ack_tx) = ack {
                                    let _ = ack_tx.try_send(());
                                }
                            }
                            break;
                        }
                    }
                }
            })
            .expect("Failed to spawn stream handler thread");

        Self {
            sender: tx,
            drop_rx,
            flush_signal: flush_tx,
            level: AtomicI64::new(10),
            dispatch_mode: AtomicU8::new(DispatchMode::Native as u8),
            overflow: OverflowStrategy::DropNewest,
            flush_timeout: DEFAULT_FLUSH_TIMEOUT,
            shutdown,
            stopped: AtomicBool::new(false),
            join_handle: parking_lot::Mutex::new(Some(handle)),
            emitted: AtomicU64::new(0),
            queue_dropped: AtomicU64::new(0),
            formatter: parking_lot::Mutex::new(default_formatter()),
            error_callback,
        }
    }

    pub fn stdout() -> Self {
        Self::new_with_dest(StreamDestination::Stdout)
    }

    pub fn stderr() -> Self {
        Self::new_with_dest(StreamDestination::Stderr)
    }

    fn write_to_dest(
        dest: StreamDestination,
        msg: &str,
        error_callback: &parking_lot::Mutex<Option<ErrorCallback>>,
    ) {
        let result = match dest {
            StreamDestination::Stdout => writeln!(std::io::stdout().lock(), "{msg}"),
            StreamDestination::Stderr => writeln!(std::io::stderr().lock(), "{msg}"),
        };
        if let Err(error) = result {
            let message = format!("StreamHandler write failed: {error}");
            report_error(&message);
            let callback = error_callback.lock().clone();
            if let Some(callback) = callback {
                callback(message);
            }
        }
    }

    pub fn set_level(&self, level: i64) {
        self.level.store(level, Ordering::Relaxed);
    }

    /// Set an error callback for this handler.
    pub fn set_error_callback(&self, callback: Option<Arc<dyn Fn(String) + Send + Sync>>) {
        *self.error_callback.lock() = callback;
    }

    fn handle_error(&self, message: String) {
        report_error(&message);
        let callback = self.error_callback.lock().clone();
        if let Some(callback) = callback {
            callback(message);
        }
    }

    /// Set a formatter for this handler.
    /// Thread-safe: can be called while the handler is in use.
    pub fn set_formatter_instance(&self, formatter: Arc<dyn Formatter + Send + Sync>) {
        *self.formatter.lock() = formatter;
    }

    /// Format a record using the configured formatter, or return the raw message.
    fn format_record(&self, record: &LogRecord) -> PyResult<String> {
        let formatter = self.formatter.lock().clone();
        formatter.format(record)
    }

    fn enqueue(&self, output: String) {
        match self.overflow {
            OverflowStrategy::DropNewest => {
                if self.sender.try_send(output).is_err() {
                    self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
            OverflowStrategy::DropOldest => {
                let mut output = output;
                let mut sent = false;
                for _ in 0..MAX_DROP_OLDEST_RETRIES {
                    match self.sender.try_send(output) {
                        Ok(()) => {
                            sent = true;
                            break;
                        }
                        Err(crossbeam_channel::TrySendError::Full(returned)) => {
                            if self.drop_rx.try_recv().is_ok() {
                                self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                            }
                            output = returned;
                        }
                        Err(crossbeam_channel::TrySendError::Disconnected(_)) => {
                            break;
                        }
                    }
                }
                if !sent {
                    self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
            OverflowStrategy::Block => {
                // True blocking send on the detached path (§4); bounded on the attached path.
                if block_can_wait() {
                    if self.sender.send(output).is_err() {
                        self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                    }
                } else if self
                    .sender
                    .send_timeout(output, self.flush_timeout)
                    .is_err()
                {
                    self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
        }
    }

    pub fn metrics_snapshot(&self) -> (u64, u64) {
        (
            self.emitted.load(Ordering::Relaxed),
            self.queue_dropped.load(Ordering::Relaxed),
        )
    }

    pub fn shutdown(&self) {
        if self.stopped.swap(true, Ordering::SeqCst) {
            return;
        }
        self.shutdown.store(true, Ordering::Relaxed);
        let _ = self.flush_signal.try_send(None);
        if let Some(handle) = self.join_handle.lock().take() {
            let _ = handle.join();
        }
    }
}

impl Handler for StreamHandler {
    fn emit(&self, record: &LogRecord) {
        let level = self.level.load(Ordering::Relaxed);
        if record.levelno < level {
            return;
        }
        self.emitted.fetch_add(1, Ordering::Relaxed);
        let output = match self.format_record(record) {
            Ok(output) => output,
            Err(error) => {
                self.handle_error(format!("record formatting failed: {error}"));
                return;
            }
        };
        self.enqueue(output);
    }

    fn flush(&self) {
        if self.stopped.load(Ordering::Relaxed) {
            return;
        }
        let (ack_tx, ack_rx) = crossbeam_channel::bounded::<()>(1);
        if self
            .flush_signal
            .send_timeout(Some(ack_tx), Duration::from_secs(5))
            .is_ok()
        {
            let _ = ack_rx.recv_timeout(Duration::from_secs(5));
        }
    }

    fn shutdown(&self) {
        StreamHandler::shutdown(self);
    }

    fn dispatch_mode(&self) -> DispatchMode {
        DispatchMode::from_u8(self.dispatch_mode.load(Ordering::Relaxed))
    }

    fn set_dispatch_mode(&self, mode: DispatchMode) {
        self.dispatch_mode.store(mode as u8, Ordering::Relaxed);
    }

    fn set_formatter(&mut self, formatter: Arc<dyn Formatter + Send + Sync>) {
        *self.formatter.lock() = formatter;
    }

    fn add_filter(&mut self, _: Arc<dyn Filter + Send + Sync>) {}
}

impl Drop for StreamHandler {
    fn drop(&mut self) {
        self.shutdown.store(true, Ordering::Relaxed);
        let _ = self.flush_signal.try_send(None);
    }
}

// ============================================================================
// FileHandler — synchronous direct file write
// ============================================================================

pub struct FileHandler {
    writer: parking_lot::Mutex<BufWriter<File>>,
    level: AtomicI64,
    flush_level: AtomicI64,
    dispatch_mode: AtomicU8,
    formatter: parking_lot::Mutex<Arc<dyn Formatter + Send + Sync>>,
    error_callback: Arc<parking_lot::Mutex<Option<ErrorCallback>>>,
}

impl FileHandler {
    pub fn new<P: AsRef<Path>>(path: P) -> std::io::Result<Self> {
        let f = OpenOptions::new().create(true).append(true).open(path)?;
        Ok(Self {
            writer: parking_lot::Mutex::new(BufWriter::new(f)),
            level: AtomicI64::new(10),
            flush_level: AtomicI64::new(40),
            dispatch_mode: AtomicU8::new(DispatchMode::Native as u8),
            formatter: parking_lot::Mutex::new(default_formatter()),
            error_callback: Arc::new(parking_lot::Mutex::new(None)),
        })
    }

    pub fn set_level(&self, level: i64) {
        self.level.store(level, Ordering::Relaxed);
    }

    /// Set the flush level. Records at or above this level trigger immediate flush.
    /// Default is ERROR (40).
    pub fn set_flush_level(&self, level: i64) {
        self.flush_level.store(level, Ordering::Relaxed);
    }

    /// Get the current flush level.
    pub fn get_flush_level(&self) -> i64 {
        self.flush_level.load(Ordering::Relaxed)
    }

    /// Set an error callback for this handler.
    pub fn set_error_callback(&self, callback: Option<Arc<dyn Fn(String) + Send + Sync>>) {
        *self.error_callback.lock() = callback;
    }

    fn handle_error(&self, message: String) {
        report_error(&message);
        let callback = self.error_callback.lock().clone();
        if let Some(callback) = callback {
            callback(message);
        }
    }

    /// Set a formatter for this handler.
    pub fn set_formatter_instance(&self, formatter: Arc<dyn Formatter + Send + Sync>) {
        *self.formatter.lock() = formatter;
    }

    /// Format a record using the configured formatter, or return the raw message.
    fn format_record(&self, record: &LogRecord) -> PyResult<String> {
        let formatter = self.formatter.lock().clone();
        formatter.format(record)
    }
}

impl Handler for FileHandler {
    fn emit(&self, record: &LogRecord) {
        let level = self.level.load(Ordering::Relaxed);
        if record.levelno < level {
            return;
        }
        let output = match self.format_record(record) {
            Ok(output) => output,
            Err(error) => {
                self.handle_error(format!("record formatting failed: {error}"));
                return;
            }
        };
        let result = (|| {
            let mut writer = self.writer.lock();
            writeln!(writer, "{output}")?;
            if record.levelno >= self.flush_level.load(Ordering::Relaxed) {
                writer.flush()?;
            }
            Ok::<(), std::io::Error>(())
        })();
        if let Err(error) = result {
            self.handle_error(format!("FileHandler write/flush failed: {error}"));
        }
    }

    fn flush(&self) {
        let result = self.writer.lock().flush();
        if let Err(error) = result {
            self.handle_error(format!("FileHandler flush failed: {error}"));
        }
    }

    fn dispatch_mode(&self) -> DispatchMode {
        DispatchMode::from_u8(self.dispatch_mode.load(Ordering::Relaxed))
    }

    fn set_dispatch_mode(&self, mode: DispatchMode) {
        self.dispatch_mode.store(mode as u8, Ordering::Relaxed);
    }

    fn set_formatter(&mut self, formatter: Arc<dyn Formatter + Send + Sync>) {
        *self.formatter.lock() = formatter;
    }

    fn add_filter(&mut self, _: Arc<dyn Filter + Send + Sync>) {}
}

// ============================================================================
// RotatingFileHandler — synchronous direct file write with rotation
// ============================================================================

pub struct RotatingFileHandler {
    writer: parking_lot::Mutex<Option<BufWriter<File>>>,
    filename: PathBuf,
    max_bytes: u64,
    backup_count: u32,
    current_size: std::sync::atomic::AtomicU64,
    level: AtomicI64,
    flush_level: AtomicI64,
    dispatch_mode: AtomicU8,
    formatter: parking_lot::Mutex<Arc<dyn Formatter + Send + Sync>>,
    error_callback: Arc<parking_lot::Mutex<Option<ErrorCallback>>>,
}

impl RotatingFileHandler {
    pub fn new(filename: String, max_bytes: u64, backup_count: u32) -> std::io::Result<Self> {
        let path = PathBuf::from(&filename);

        let initial_size = std::fs::metadata(&path).map(|m| m.len()).unwrap_or(0);

        let file = OpenOptions::new().create(true).append(true).open(&path)?;

        Ok(Self {
            writer: parking_lot::Mutex::new(Some(BufWriter::new(file))),
            filename: path,
            max_bytes,
            backup_count,
            current_size: std::sync::atomic::AtomicU64::new(initial_size),
            level: AtomicI64::new(10),
            flush_level: AtomicI64::new(40),
            dispatch_mode: AtomicU8::new(DispatchMode::Native as u8),
            formatter: parking_lot::Mutex::new(default_formatter()),
            error_callback: Arc::new(parking_lot::Mutex::new(None)),
        })
    }

    pub fn set_level(&self, level: i64) {
        self.level.store(level, Ordering::Relaxed);
    }

    /// Set the flush level. Records at or above this level trigger immediate flush.
    pub fn set_flush_level(&self, level: i64) {
        self.flush_level.store(level, Ordering::Relaxed);
    }

    /// Get the current flush level.
    pub fn get_flush_level(&self) -> i64 {
        self.flush_level.load(Ordering::Relaxed)
    }

    /// Set a formatter for this handler.
    pub fn set_formatter_instance(&self, formatter: Arc<dyn Formatter + Send + Sync>) {
        *self.formatter.lock() = formatter;
    }

    /// Set an error callback for this handler.
    pub fn set_error_callback(&self, callback: Option<Arc<dyn Fn(String) + Send + Sync>>) {
        *self.error_callback.lock() = callback;
    }

    fn handle_error(&self, message: String) {
        report_error(&message);
        let callback = self.error_callback.lock().clone();
        if let Some(callback) = callback {
            callback(message);
        }
    }

    /// Format a record using the configured formatter, or return the raw message.
    fn format_record(&self, record: &LogRecord) -> PyResult<String> {
        let formatter = self.formatter.lock().clone();
        formatter.format(record)
    }

    /// Generate backup filename for given index (e.g., app.log.1, app.log.2)
    fn backup_filename(path: &Path, index: u32) -> PathBuf {
        let mut backup = path.to_path_buf();
        let filename = backup
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("app.log");
        backup.set_file_name(format!("{filename}.{index}"));
        backup
    }

    /// Perform rotation. Closes the active file handle before renaming so Windows
    /// does not reject the rename with ERROR_SHARING_VIOLATION.
    fn do_rotation(
        path: &Path,
        backup_count: u32,
        writer: &mut Option<BufWriter<File>>,
        current_size: &std::sync::atomic::AtomicU64,
    ) -> std::io::Result<()> {
        if let Some(ref mut w) = writer {
            w.flush()?;
        }
        // Drop the active BufWriter<File> so the OS file handle is closed prior to rename.
        *writer = None;

        if backup_count > 0 {
            for i in (1..backup_count).rev() {
                let src = Self::backup_filename(path, i);
                let dst = Self::backup_filename(path, i + 1);
                if src.exists() {
                    #[cfg(windows)]
                    if dst.exists() {
                        let _ = std::fs::remove_file(&dst);
                    }
                    std::fs::rename(&src, &dst)?;
                }
            }
            let backup_1 = Self::backup_filename(path, 1);
            #[cfg(windows)]
            if backup_1.exists() {
                let _ = std::fs::remove_file(&backup_1);
            }
            // Never truncate the active file unless its backup rename succeeded.
            if let Err(err) = std::fs::rename(path, backup_1) {
                // Reopen the original file in append mode so subsequent writes still work.
                if let Ok(file) = OpenOptions::new().create(true).append(true).open(path) {
                    *writer = Some(BufWriter::new(file));
                }
                return Err(err);
            }
        }

        let file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(path)?;
        *writer = Some(BufWriter::new(file));
        current_size.store(0, Ordering::Relaxed);
        Ok(())
    }
}

impl Handler for RotatingFileHandler {
    fn emit(&self, record: &LogRecord) {
        let level = self.level.load(Ordering::Relaxed);
        if record.levelno < level {
            return;
        }

        let output = match self.format_record(record) {
            Ok(output) => output,
            Err(error) => {
                self.handle_error(format!("record formatting failed: {error}"));
                return;
            }
        };
        let message_bytes = output.len() as u64 + 1;

        let result = (|| {
            let mut writer_guard = self.writer.lock();
            let cur = self.current_size.load(Ordering::Relaxed);
            if self.max_bytes > 0 && cur + message_bytes > self.max_bytes {
                Self::do_rotation(
                    &self.filename,
                    self.backup_count,
                    &mut writer_guard,
                    &self.current_size,
                )?;
            }
            if writer_guard.is_none() {
                let file = OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(&self.filename)?;
                *writer_guard = Some(BufWriter::new(file));
            }
            let writer = writer_guard.as_mut().unwrap();
            writeln!(writer, "{output}")?;
            self.current_size
                .fetch_add(message_bytes, Ordering::Relaxed);
            if record.levelno >= self.flush_level.load(Ordering::Relaxed) {
                writer.flush()?;
            }
            Ok::<(), std::io::Error>(())
        })();
        if let Err(error) = result {
            self.handle_error(format!(
                "RotatingFileHandler rotation/write/flush failed: {error}"
            ));
        }
    }

    fn flush(&self) {
        let result = self
            .writer
            .lock()
            .as_mut()
            .map_or(Ok(()), |writer| writer.flush());
        if let Err(error) = result {
            self.handle_error(format!("RotatingFileHandler flush failed: {error}"));
        }
    }

    fn dispatch_mode(&self) -> DispatchMode {
        DispatchMode::from_u8(self.dispatch_mode.load(Ordering::Relaxed))
    }

    fn set_dispatch_mode(&self, mode: DispatchMode) {
        self.dispatch_mode.store(mode as u8, Ordering::Relaxed);
    }

    fn set_formatter(&mut self, formatter: Arc<dyn Formatter + Send + Sync>) {
        *self.formatter.lock() = formatter;
    }

    fn add_filter(&mut self, _: Arc<dyn Filter + Send + Sync>) {}
}

// ============================================================================
// HTTPHandler — batch JSON to remote endpoint (already uses channel pattern)
// ============================================================================

pub struct HTTPHandler {
    sender: crossbeam_channel::Sender<LogRecord>,
    drop_rx: crossbeam_channel::Receiver<LogRecord>,
    flush_signal: crossbeam_channel::Sender<FlushAck>,
    level: AtomicI64,
    flush_level: AtomicI64,
    shutdown: Arc<AtomicBool>,
    stopped: AtomicBool,
    overflow: OverflowStrategy,
    flush_timeout: Duration,
    join_handle: parking_lot::Mutex<Option<JoinHandle<()>>>,
    emitted: AtomicU64,
    queue_dropped: AtomicU64,
    sink_acknowledged: Arc<AtomicU64>,
    delivery_failed: Arc<AtomicU64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OverflowStrategy {
    DropOldest,
    DropNewest,
    Block,
}

/// Default bound for the flush/shutdown handshake so callers never hang unboundedly.
const DEFAULT_FLUSH_TIMEOUT: Duration = Duration::from_secs(30);

impl OverflowStrategy {
    pub fn from_overflow_str(s: &str) -> Self {
        match s.to_ascii_lowercase().replace(['-', '_'], "").as_str() {
            "dropoldest" => OverflowStrategy::DropOldest,
            "dropnewest" => OverflowStrategy::DropNewest,
            _ => OverflowStrategy::Block,
        }
    }
}

pub struct HTTPHandlerConfig {
    pub url: String,
    pub headers: HashMap<String, String>,
    pub global_context: HashMap<String, Value>,
    pub transform_callback: Option<Py<PyAny>>,
    pub context_provider: Option<Py<PyAny>>,
    pub error_callback: Option<Py<PyAny>>,
    pub overflow: OverflowStrategy,
}

impl HTTPHandler {
    pub fn new(
        url: String,
        headers: HashMap<String, String>,
        capacity: usize,
        batch_size: usize,
        flush_interval: u64,
        overflow: OverflowStrategy,
    ) -> Self {
        Self::with_config(
            HTTPHandlerConfig {
                url,
                headers,
                global_context: HashMap::new(),
                transform_callback: None,
                context_provider: None,
                error_callback: None,
                overflow,
            },
            capacity,
            batch_size,
            flush_interval,
        )
    }

    pub fn with_config(
        config: HTTPHandlerConfig,
        capacity: usize,
        batch_size: usize,
        flush_interval: u64,
    ) -> Self {
        let capacity = capacity.max(1);
        let batch_size = batch_size.max(1);
        let (s, r) = crossbeam_channel::bounded(capacity);
        let drop_rx = r.clone();
        let (flush_tx, flush_rx) = crossbeam_channel::bounded::<FlushAck>(32);
        let shutdown = Arc::new(AtomicBool::new(false));
        let shutdown_clone = shutdown.clone();

        let url = config.url;
        let headers = config.headers;
        let global_context = config.global_context;
        let transform_callback = config.transform_callback;
        let context_provider = config.context_provider;
        let error_callback = config.error_callback;

        let sink_acknowledged = Arc::new(AtomicU64::new(0));
        let delivery_failed = Arc::new(AtomicU64::new(0));
        let sink_ack_worker = sink_acknowledged.clone();
        let delivery_failed_worker = delivery_failed.clone();

        let flush_timeout = DEFAULT_FLUSH_TIMEOUT;
        let agent = ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(10).min(flush_timeout))
            .timeout(flush_timeout)
            .build();
        let handle = std::thread::spawn(move || {
            let mut buffer = Vec::with_capacity(batch_size);
            let mut last_flush = std::time::Instant::now();

            let send = |buffer: &mut Vec<LogRecord>| {
                Self::send_batch_with_callbacks(
                    &agent,
                    &url,
                    &headers,
                    &global_context,
                    &transform_callback,
                    &context_provider,
                    &error_callback,
                    buffer,
                    &sink_ack_worker,
                    &delivery_failed_worker,
                );
            };

            loop {
                while let Ok(ack) = flush_rx.try_recv() {
                    // Drain the queue to empty (batching) before signalling done, so a
                    // returning flush() has attempted every record enqueued at signal time.
                    while let Ok(rec) = r.try_recv() {
                        buffer.push(rec);
                        if buffer.len() >= batch_size {
                            send(&mut buffer);
                        }
                    }
                    send(&mut buffer);
                    last_flush = std::time::Instant::now();
                    if let Some(ack_tx) = ack {
                        let _ = ack_tx.try_send(());
                    }
                }

                if shutdown_clone.load(Ordering::Relaxed) {
                    while let Ok(rec) = r.try_recv() {
                        buffer.push(rec);
                        if buffer.len() >= batch_size {
                            send(&mut buffer);
                        }
                    }
                    send(&mut buffer);
                    while let Ok(ack) = flush_rx.try_recv() {
                        if let Some(ack_tx) = ack {
                            let _ = ack_tx.try_send(());
                        }
                    }
                    break;
                }

                match r.recv_timeout(Duration::from_millis(100)) {
                    Ok(rec) => {
                        buffer.push(rec);
                        if buffer.len() >= batch_size {
                            send(&mut buffer);
                            last_flush = std::time::Instant::now();
                        }
                    }
                    Err(crossbeam_channel::RecvTimeoutError::Timeout) => {
                        if !buffer.is_empty() && last_flush.elapsed().as_secs() >= flush_interval {
                            send(&mut buffer);
                            last_flush = std::time::Instant::now();
                        }
                    }
                    Err(crossbeam_channel::RecvTimeoutError::Disconnected) => {
                        while let Ok(rec) = r.try_recv() {
                            buffer.push(rec);
                            if buffer.len() >= batch_size {
                                send(&mut buffer);
                            }
                        }
                        send(&mut buffer);
                        while let Ok(ack) = flush_rx.try_recv() {
                            if let Some(ack_tx) = ack {
                                let _ = ack_tx.try_send(());
                            }
                        }
                        break;
                    }
                }
            }
        });

        Self {
            sender: s,
            drop_rx,
            flush_signal: flush_tx,
            level: AtomicI64::new(10),
            flush_level: AtomicI64::new(40),
            shutdown,
            stopped: AtomicBool::new(false),
            overflow: config.overflow,
            flush_timeout: DEFAULT_FLUSH_TIMEOUT,
            join_handle: parking_lot::Mutex::new(Some(handle)),
            emitted: AtomicU64::new(0),
            queue_dropped: AtomicU64::new(0),
            sink_acknowledged,
            delivery_failed,
        }
    }

    /// Enqueue a record honoring the configured overflow strategy, counting drops.
    fn enqueue(&self, record: LogRecord) {
        match self.overflow {
            OverflowStrategy::DropNewest => {
                if self.sender.try_send(record).is_err() {
                    self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
            OverflowStrategy::DropOldest => {
                let mut record = record;
                let mut sent = false;
                for _ in 0..MAX_DROP_OLDEST_RETRIES {
                    match self.sender.try_send(record) {
                        Ok(()) => {
                            sent = true;
                            break;
                        }
                        Err(crossbeam_channel::TrySendError::Full(returned)) => {
                            if self.drop_rx.try_recv().is_ok() {
                                self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                            }
                            record = returned;
                        }
                        Err(crossbeam_channel::TrySendError::Disconnected(_)) => {
                            break;
                        }
                    }
                }
                if !sent {
                    self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
            OverflowStrategy::Block => {
                if block_can_wait() {
                    // Detached producer path (§4): GIL is released, so a true blocking
                    // send is safe (a same-GIL sink can still make progress) and never
                    // drops — it only errors on channel disconnect.
                    if self.sender.send(record).is_err() {
                        self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                    }
                } else if self
                    .sender
                    .send_timeout(record, self.flush_timeout)
                    .is_err()
                {
                    // Attached path (GIL may be held): bound the wait by flush_timeout so a
                    // stalled same-GIL sink degrades to a counted drop instead of a
                    // deadlock. Fully GIL-safe blocking is the detached branch above.
                    self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
        }
    }

    fn send_batch_with_callbacks(
        agent: &ureq::Agent,
        url: &str,
        headers: &HashMap<String, String>,
        global_context: &HashMap<String, Value>,
        transform_callback: &Option<Py<PyAny>>,
        context_provider: &Option<Py<PyAny>>,
        error_callback: &Option<Py<PyAny>>,
        buffer: &mut Vec<LogRecord>,
        sink_acknowledged: &AtomicU64,
        delivery_failed: &AtomicU64,
    ) {
        if buffer.is_empty() {
            return;
        }

        let batch = std::mem::take(buffer);
        let batch_len = batch.len() as u64;

        let payload: PyResult<Value> = (|| {
            let records_with_context = batch
                .iter()
                .map(|rec| {
                    let mut value = serde_json::to_value(rec).map_err(|error| {
                        pyo3::exceptions::PyValueError::new_err(error.to_string())
                    })?;
                    if let Value::Object(ref mut obj) = value {
                        for (key, value) in global_context {
                            obj.insert(key.clone(), value.clone());
                        }
                    }
                    Ok(value)
                })
                .collect::<PyResult<Vec<_>>>()?;
            if transform_callback.is_none() && context_provider.is_none() {
                // No callbacks: successful serialization and delivery stay GIL-free.
                return Ok(Value::Array(records_with_context));
            }
            Python::attach(|py| {
                let dynamic_context: HashMap<String, Value> = match context_provider.as_ref() {
                    Some(cb) => match cb.call0(py) {
                        Ok(result) => {
                            if let Ok(dict) = result.cast_bound::<PyDict>(py) {
                                let mut map = HashMap::new();
                                for (k, v) in dict.iter() {
                                    if let Ok(key) = k.extract::<String>() {
                                        map.insert(key, crate::py_logger::py_to_json_value(&v));
                                    }
                                }
                                map
                            } else {
                                report_error("HTTPHandler context_provider did not return a dict");
                                HashMap::new()
                            }
                        }
                        Err(err) => {
                            report_error(&format!("HTTPHandler context_provider failed: {err}"));
                            if let Some(ref err_cb) = error_callback {
                                if let Err(cb_err) = err_cb.call1(py, (err.to_string(),)) {
                                    cb_err.write_unraisable(py, Some(err_cb.bind(py)));
                                }
                            }
                            HashMap::new()
                        }
                    },
                    None => HashMap::new(),
                };
                let mut records = records_with_context;
                for value in &mut records {
                    if let Value::Object(ref mut obj) = value {
                        for (key, value) in &dynamic_context {
                            obj.insert(key.clone(), value.clone());
                        }
                    }
                }
                if let Some(cb) = transform_callback {
                    let json = py.import("json")?;
                    let serialized = serde_json::to_string(&records).map_err(|error| {
                        pyo3::exceptions::PyValueError::new_err(error.to_string())
                    })?;
                    let py_records = json.call_method1("loads", (serialized,))?;
                    let transformed = cb.call1(py, (py_records,))?;
                    let serialized: String =
                        json.call_method1("dumps", (transformed,))?.extract()?;
                    return serde_json::from_str(&serialized).map_err(|error| {
                        pyo3::exceptions::PyValueError::new_err(error.to_string())
                    });
                }
                Ok(Value::Array(records))
            })
        })();
        let json_payload = match payload {
            Ok(payload) => payload,
            Err(error) => {
                delivery_failed.fetch_add(batch_len, Ordering::Relaxed);
                let message = format!("HTTPHandler transform/serialization failed: {error}");
                report_error(&message);
                if let Some(cb) = error_callback {
                    Python::attach(|py| {
                        if let Err(error) = cb.call1(py, (message,)) {
                            error.write_unraisable(py, Some(cb.bind(py)));
                        }
                    });
                }
                // Fail closed: the original batch must never be used as a fallback.
                return;
            }
        };

        let mut request = agent.post(url).set("Content-Type", "application/json");
        for (key, value) in headers {
            request = request.set(key, value);
        }

        match request.send_json(&json_payload) {
            Ok(_) => {
                sink_acknowledged.fetch_add(batch_len, Ordering::Relaxed);
            }
            Err(e) => {
                delivery_failed.fetch_add(batch_len, Ordering::Relaxed);
                let err_msg = e.to_string();
                if let Some(ref cb) = error_callback {
                    Python::attach(|py| {
                        if let Err(error) = cb.call1(py, (err_msg.clone(),)) {
                            error.write_unraisable(py, Some(cb.bind(py)));
                        }
                    });
                } else {
                    report_error(&format!("HTTPHandler delivery failed: {err_msg}"));
                }
            }
        }
    }

    pub fn flush(&self) {
        if self.stopped.load(Ordering::Relaxed) {
            return;
        }
        let (ack_tx, ack_rx) = crossbeam_channel::bounded::<()>(1);
        if self
            .flush_signal
            .send_timeout(Some(ack_tx), self.flush_timeout)
            .is_ok()
        {
            let _ = ack_rx.recv_timeout(self.flush_timeout);
        }
    }

    pub fn shutdown(&self) {
        if self.stopped.swap(true, Ordering::SeqCst) {
            return;
        }
        self.shutdown.store(true, Ordering::Relaxed);
        let _ = self.flush_signal.try_send(None);
        if let Some(handle) = self.join_handle.lock().take() {
            let _ = handle.join();
        }
    }

    pub fn metrics_snapshot(&self) -> (u64, u64, u64, u64) {
        (
            self.emitted.load(Ordering::Relaxed),
            self.sink_acknowledged.load(Ordering::Relaxed),
            self.queue_dropped.load(Ordering::Relaxed),
            self.delivery_failed.load(Ordering::Relaxed),
        )
    }

    pub fn set_level(&self, level: i64) {
        self.level.store(level, Ordering::Relaxed);
    }

    /// Set the flush level. Records at or above this level trigger immediate flush.
    /// Default is ERROR (40).
    pub fn set_flush_level(&self, level: i64) {
        self.flush_level.store(level, Ordering::Relaxed);
    }

    /// Get the current flush level.
    pub fn get_flush_level(&self) -> i64 {
        self.flush_level.load(Ordering::Relaxed)
    }
}

impl Handler for HTTPHandler {
    fn emit(&self, record: &LogRecord) {
        let level = self.level.load(Ordering::Relaxed);
        if record.levelno < level {
            return;
        }
        self.emitted.fetch_add(1, Ordering::Relaxed);
        self.enqueue(record.clone());

        // Level-based flush: immediately flush if record level >= flush_level
        let flush_level = self.flush_level.load(Ordering::Relaxed);
        if record.levelno >= flush_level {
            let _ = self.flush_signal.try_send(None);
        }
    }

    fn flush(&self) {
        HTTPHandler::flush(self);
    }

    fn shutdown(&self) {
        HTTPHandler::shutdown(self);
    }

    fn set_formatter(&mut self, _: Arc<dyn Formatter + Send + Sync>) {}
    fn add_filter(&mut self, _: Arc<dyn Filter + Send + Sync>) {}
}

impl Drop for HTTPHandler {
    fn drop(&mut self) {
        // Do NOT join here: Drop may run under the GIL (e.g. gc.collect) while the worker
        // needs the GIL for a callback/error path — joining would deadlock. Signalling
        // shutdown and dropping `sender` (which disconnects the channel) still terminates
        // the worker; explicit shutdown()/close() via py.detach performs the join.
        self.shutdown.store(true, Ordering::Relaxed);
        let _ = self.flush_signal.try_send(None);
    }
}

// ============================================================================
// OTLPHandler — batch protobuf to OTLP endpoint
// ============================================================================

pub struct OTLPHandler {
    sender: crossbeam_channel::Sender<LogRecord>,
    drop_rx: crossbeam_channel::Receiver<LogRecord>,
    flush_signal: crossbeam_channel::Sender<FlushAck>,
    level: AtomicI64,
    shutdown: Arc<AtomicBool>,
    stopped: AtomicBool,
    overflow: OverflowStrategy,
    flush_timeout: Duration,
    join_handle: parking_lot::Mutex<Option<JoinHandle<()>>>,
    emitted: AtomicU64,
    queue_dropped: AtomicU64,
    sink_acknowledged: Arc<AtomicU64>,
    delivery_failed: Arc<AtomicU64>,
}

pub struct OTLPHandlerConfig {
    pub url: String,
    pub headers: HashMap<String, String>,
    pub service_name: String,
    pub error_callback: Option<Py<PyAny>>,
    pub overflow: OverflowStrategy,
}

impl OTLPHandler {
    pub fn new(
        url: String,
        headers: HashMap<String, String>,
        service_name: String,
        capacity: usize,
        batch_size: usize,
        flush_interval: u64,
        overflow: OverflowStrategy,
    ) -> Self {
        Self::with_config(
            OTLPHandlerConfig {
                url,
                headers,
                service_name,
                error_callback: None,
                overflow,
            },
            capacity,
            batch_size,
            flush_interval,
        )
    }

    pub fn with_config(
        config: OTLPHandlerConfig,
        capacity: usize,
        batch_size: usize,
        flush_interval: u64,
    ) -> Self {
        let capacity = capacity.max(1);
        let batch_size = batch_size.max(1);
        let (s, r) = crossbeam_channel::bounded(capacity);
        let drop_rx = r.clone();
        let (flush_tx, flush_rx) = crossbeam_channel::bounded::<FlushAck>(32);
        let shutdown = Arc::new(AtomicBool::new(false));
        let shutdown_clone = shutdown.clone();

        let url = config.url;
        let headers = config.headers;
        let service_name = config.service_name;
        let error_callback = config.error_callback;

        let sink_acknowledged = Arc::new(AtomicU64::new(0));
        let delivery_failed = Arc::new(AtomicU64::new(0));
        let sink_ack_worker = sink_acknowledged.clone();
        let delivery_failed_worker = delivery_failed.clone();

        let flush_timeout = DEFAULT_FLUSH_TIMEOUT;
        let agent = ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(10).min(flush_timeout))
            .timeout(flush_timeout)
            .build();
        let handle = std::thread::spawn(move || {
            let mut buffer = Vec::with_capacity(batch_size);
            let mut last_flush = std::time::Instant::now();

            let send = |buffer: &mut Vec<LogRecord>| {
                Self::send_otlp_batch(
                    &agent,
                    &url,
                    &headers,
                    &service_name,
                    &error_callback,
                    buffer,
                    &sink_ack_worker,
                    &delivery_failed_worker,
                );
            };

            loop {
                while let Ok(ack) = flush_rx.try_recv() {
                    while let Ok(rec) = r.try_recv() {
                        buffer.push(rec);
                        if buffer.len() >= batch_size {
                            send(&mut buffer);
                        }
                    }
                    send(&mut buffer);
                    last_flush = std::time::Instant::now();
                    if let Some(ack_tx) = ack {
                        let _ = ack_tx.try_send(());
                    }
                }

                if shutdown_clone.load(Ordering::Relaxed) {
                    while let Ok(rec) = r.try_recv() {
                        buffer.push(rec);
                        if buffer.len() >= batch_size {
                            send(&mut buffer);
                        }
                    }
                    send(&mut buffer);
                    while let Ok(ack) = flush_rx.try_recv() {
                        if let Some(ack_tx) = ack {
                            let _ = ack_tx.try_send(());
                        }
                    }
                    break;
                }

                match r.recv_timeout(Duration::from_millis(100)) {
                    Ok(rec) => {
                        buffer.push(rec);
                        if buffer.len() >= batch_size {
                            send(&mut buffer);
                            last_flush = std::time::Instant::now();
                        }
                    }
                    Err(crossbeam_channel::RecvTimeoutError::Timeout) => {
                        if !buffer.is_empty() && last_flush.elapsed().as_secs() >= flush_interval {
                            send(&mut buffer);
                            last_flush = std::time::Instant::now();
                        }
                    }
                    Err(crossbeam_channel::RecvTimeoutError::Disconnected) => {
                        while let Ok(rec) = r.try_recv() {
                            buffer.push(rec);
                            if buffer.len() >= batch_size {
                                send(&mut buffer);
                            }
                        }
                        send(&mut buffer);
                        while let Ok(ack) = flush_rx.try_recv() {
                            if let Some(ack_tx) = ack {
                                let _ = ack_tx.try_send(());
                            }
                        }
                        break;
                    }
                }
            }
        });

        Self {
            sender: s,
            drop_rx,
            flush_signal: flush_tx,
            level: AtomicI64::new(10),
            shutdown,
            stopped: AtomicBool::new(false),
            overflow: config.overflow,
            flush_timeout: DEFAULT_FLUSH_TIMEOUT,
            join_handle: parking_lot::Mutex::new(Some(handle)),
            emitted: AtomicU64::new(0),
            queue_dropped: AtomicU64::new(0),
            sink_acknowledged,
            delivery_failed,
        }
    }

    fn enqueue(&self, record: LogRecord) {
        match self.overflow {
            OverflowStrategy::DropNewest => {
                if self.sender.try_send(record).is_err() {
                    self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
            OverflowStrategy::DropOldest => {
                let mut record = record;
                let mut sent = false;
                for _ in 0..MAX_DROP_OLDEST_RETRIES {
                    match self.sender.try_send(record) {
                        Ok(()) => {
                            sent = true;
                            break;
                        }
                        Err(crossbeam_channel::TrySendError::Full(returned)) => {
                            if self.drop_rx.try_recv().is_ok() {
                                self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                            }
                            record = returned;
                        }
                        Err(crossbeam_channel::TrySendError::Disconnected(_)) => {
                            break;
                        }
                    }
                }
                if !sent {
                    self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
            OverflowStrategy::Block => {
                // See HTTPHandler::enqueue: true blocking send on the detached path (§4),
                // bounded send_timeout on the attached path to avoid same-GIL deadlock.
                if block_can_wait() {
                    if self.sender.send(record).is_err() {
                        self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                    }
                } else if self
                    .sender
                    .send_timeout(record, self.flush_timeout)
                    .is_err()
                {
                    self.queue_dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
        }
    }

    fn send_otlp_batch(
        agent: &ureq::Agent,
        url: &str,
        headers: &HashMap<String, String>,
        service_name: &str,
        error_callback: &Option<Py<PyAny>>,
        buffer: &mut Vec<LogRecord>,
        sink_acknowledged: &AtomicU64,
        delivery_failed: &AtomicU64,
    ) {
        use opentelemetry_proto::tonic::collector::logs::v1::ExportLogsServiceRequest;
        use opentelemetry_proto::tonic::common::v1::{any_value, AnyValue, KeyValue};
        use opentelemetry_proto::tonic::logs::v1::{
            LogRecord as OtlpLogRecord, ResourceLogs, ScopeLogs,
        };
        use opentelemetry_proto::tonic::resource::v1::Resource;
        use prost::Message;

        if buffer.is_empty() {
            return;
        }

        let batch = std::mem::take(buffer);
        let batch_len = batch.len() as u64;

        let json_to_otlp_any = |val: &Value| -> AnyValue {
            let v = match val {
                Value::String(s) => any_value::Value::StringValue(s.clone()),
                Value::Bool(b) => any_value::Value::BoolValue(*b),
                Value::Number(n) => {
                    if let Some(i) = n.as_i64() {
                        any_value::Value::IntValue(i)
                    } else if let Some(f) = n.as_f64() {
                        any_value::Value::DoubleValue(f)
                    } else {
                        any_value::Value::StringValue(n.to_string())
                    }
                }
                Value::Null => any_value::Value::StringValue(String::new()),
                other => any_value::Value::StringValue(other.to_string()),
            };
            AnyValue { value: Some(v) }
        };

        let log_records: Vec<OtlpLogRecord> = batch
            .iter()
            .map(|rec| {
                let formatted_body = rec.get_message().unwrap_or_else(|_| rec.msg.clone());
                let mut attributes = vec![
                    KeyValue {
                        key: "logger.name".to_string(),
                        value: Some(AnyValue {
                            value: Some(any_value::Value::StringValue(rec.name.clone())),
                        }),
                    },
                    KeyValue {
                        key: "code.filepath".to_string(),
                        value: Some(AnyValue {
                            value: Some(any_value::Value::StringValue(rec.pathname.clone())),
                        }),
                    },
                    KeyValue {
                        key: "code.lineno".to_string(),
                        value: Some(AnyValue {
                            value: Some(any_value::Value::IntValue(rec.lineno as i64)),
                        }),
                    },
                    KeyValue {
                        key: "code.function".to_string(),
                        value: Some(AnyValue {
                            value: Some(any_value::Value::StringValue(rec.func_name.clone())),
                        }),
                    },
                ];
                if let Some(ref exc_text) = rec.exc_text {
                    attributes.push(KeyValue {
                        key: "exception.stacktrace".to_string(),
                        value: Some(AnyValue {
                            value: Some(any_value::Value::StringValue(exc_text.clone())),
                        }),
                    });
                }
                if let Some(ref stack_info) = rec.stack_info {
                    attributes.push(KeyValue {
                        key: "code.stacktrace".to_string(),
                        value: Some(AnyValue {
                            value: Some(any_value::Value::StringValue(stack_info.clone())),
                        }),
                    });
                }
                if let Some(ref extra) = rec.extra {
                    for (k, v) in extra {
                        attributes.push(KeyValue {
                            key: k.clone(),
                            value: Some(json_to_otlp_any(v)),
                        });
                    }
                }
                OtlpLogRecord {
                    time_unix_nano: (rec.created * 1_000_000_000.0) as u64,
                    observed_time_unix_nano: (rec.created * 1_000_000_000.0) as u64,
                    severity_number: match rec.levelno {
                        l if l >= 50 => 21, // FATAL
                        l if l >= 40 => 17, // ERROR
                        l if l >= 30 => 13, // WARN
                        l if l >= 20 => 9,  // INFO
                        l if l >= 10 => 5,  // DEBUG
                        l if l > 0 => 1,    // TRACE
                        _ => 0,
                    },
                    severity_text: rec.levelname.clone(),
                    body: Some(AnyValue {
                        value: Some(any_value::Value::StringValue(formatted_body)),
                    }),
                    attributes,
                    ..Default::default()
                }
            })
            .collect();

        let resource_logs = ResourceLogs {
            resource: Some(Resource {
                attributes: vec![KeyValue {
                    key: "service.name".to_string(),
                    value: Some(AnyValue {
                        value: Some(any_value::Value::StringValue(service_name.to_string())),
                    }),
                }],
                ..Default::default()
            }),
            scope_logs: vec![ScopeLogs {
                log_records,
                ..Default::default()
            }],
            ..Default::default()
        };

        let export_request = ExportLogsServiceRequest {
            resource_logs: vec![resource_logs],
        };
        let payload = export_request.encode_to_vec();

        let mut request = agent
            .post(url)
            .set("Content-Type", "application/x-protobuf");
        for (key, value) in headers {
            request = request.set(key, value);
        }

        match request.send_bytes(&payload) {
            Ok(_) => {
                sink_acknowledged.fetch_add(batch_len, Ordering::Relaxed);
            }
            Err(e) => {
                delivery_failed.fetch_add(batch_len, Ordering::Relaxed);
                let err_msg = e.to_string();
                if let Some(ref cb) = error_callback {
                    Python::attach(|py| {
                        if let Err(error) = cb.call1(py, (err_msg.clone(),)) {
                            error.write_unraisable(py, Some(cb.bind(py)));
                        }
                    });
                } else {
                    report_error(&format!("OTLPHandler delivery failed: {err_msg}"));
                }
            }
        }
    }

    pub fn flush(&self) {
        if self.stopped.load(Ordering::Relaxed) {
            return;
        }
        let (ack_tx, ack_rx) = crossbeam_channel::bounded::<()>(1);
        if self
            .flush_signal
            .send_timeout(Some(ack_tx), self.flush_timeout)
            .is_ok()
        {
            let _ = ack_rx.recv_timeout(self.flush_timeout);
        }
    }

    pub fn shutdown(&self) {
        if self.stopped.swap(true, Ordering::SeqCst) {
            return;
        }
        self.shutdown.store(true, Ordering::Relaxed);
        let _ = self.flush_signal.try_send(None);
        if let Some(handle) = self.join_handle.lock().take() {
            let _ = handle.join();
        }
    }

    pub fn metrics_snapshot(&self) -> (u64, u64, u64, u64) {
        (
            self.emitted.load(Ordering::Relaxed),
            self.sink_acknowledged.load(Ordering::Relaxed),
            self.queue_dropped.load(Ordering::Relaxed),
            self.delivery_failed.load(Ordering::Relaxed),
        )
    }

    pub fn set_level(&self, level: i64) {
        self.level.store(level, Ordering::Relaxed);
    }
}

impl Handler for OTLPHandler {
    fn emit(&self, record: &LogRecord) {
        let level = self.level.load(Ordering::Relaxed);
        if record.levelno < level {
            return;
        }
        self.emitted.fetch_add(1, Ordering::Relaxed);
        self.enqueue(record.clone());
    }

    fn flush(&self) {
        OTLPHandler::flush(self);
    }

    fn shutdown(&self) {
        OTLPHandler::shutdown(self);
    }

    fn set_formatter(&mut self, _: Arc<dyn Formatter + Send + Sync>) {}
    fn add_filter(&mut self, _: Arc<dyn Filter + Send + Sync>) {}
}

impl Drop for OTLPHandler {
    fn drop(&mut self) {
        // See HTTPHandler::drop — never join under the GIL; signal + channel disconnect
        // terminate the worker, explicit shutdown() (via py.detach) joins.
        self.shutdown.store(true, Ordering::Relaxed);
        let _ = self.flush_signal.try_send(None);
    }
}

// ============================================================================
// MemoryHandler — in-memory log capture (synchronous, no channel needed)
// ============================================================================

/// Handler that stores log records in memory.
/// Highly efficient for testing and log capture.
///
/// Provides pytest-compatible access to captured logs:
/// - `get_records()` - Returns all captured LogRecord objects
/// - `get_text()` - Returns all captured messages as a single string
/// - `get_record_tuples()` - Returns (logger_name, level, message) tuples
pub struct MemoryHandler {
    records: Arc<parking_lot::Mutex<Vec<LogRecord>>>,
    level: AtomicI64,
    formatter: parking_lot::Mutex<Option<Arc<dyn Formatter + Send + Sync>>>,
}

impl MemoryHandler {
    pub fn new() -> Self {
        Self {
            records: Arc::new(parking_lot::Mutex::new(Vec::new())),
            level: AtomicI64::new(10),
            formatter: parking_lot::Mutex::new(None),
        }
    }

    /// Returns all captured log records.
    pub fn get_records(&self) -> Vec<LogRecord> {
        self.records.lock().clone()
    }

    /// Returns all captured log messages as a single newline-separated string.
    /// Uses the formatter if set, otherwise returns raw messages.
    pub fn get_text(&self) -> PyResult<String> {
        let records = self.get_records();
        let formatter = self.formatter.lock().clone();
        Ok(records
            .iter()
            .map(|r| {
                if let Some(ref fmt) = formatter {
                    fmt.format(r)
                } else {
                    let mut s = format!("{} {} {}\n", r.name, r.levelname, r.get_message()?);
                    if let Some(ref exc_text) = r.exc_text {
                        s.push_str(exc_text);
                    }
                    Ok(s)
                }
            })
            .collect::<PyResult<Vec<_>>>()?
            .join(""))
    }

    /// Returns record tuples in pytest caplog format: (logger_name, level_num, message).
    pub fn get_record_tuples(&self) -> PyResult<Vec<(String, i64, String)>> {
        self.get_records()
            .iter()
            .map(|r| Ok((r.name.clone(), r.levelno, r.get_message()?)))
            .collect()
    }

    /// Clear all captured records.
    pub fn clear(&self) {
        self.records.lock().clear();
    }

    pub fn set_level(&self, level: i64) {
        self.level.store(level, Ordering::Relaxed);
    }

    /// Set a formatter for this handler.
    /// Thread-safe: can be called while the handler is in use.
    pub fn set_formatter_instance(&self, formatter: Arc<dyn Formatter + Send + Sync>) {
        *self.formatter.lock() = Some(formatter);
    }

    /// Format a record using the configured formatter, or return the raw message.
    #[allow(dead_code)]
    fn format_record(&self, record: &LogRecord) -> PyResult<String> {
        let formatter = self.formatter.lock().clone();
        if let Some(ref formatter) = formatter {
            formatter.format(record)
        } else {
            record.get_message()
        }
    }
}

impl Handler for MemoryHandler {
    fn emit(&self, record: &LogRecord) {
        let level = self.level.load(Ordering::Relaxed);
        if record.levelno < level {
            return;
        }
        self.records.lock().push(record.clone());
    }

    fn flush(&self) {}

    fn set_formatter(&mut self, formatter: Arc<dyn Formatter + Send + Sync>) {
        *self.formatter.lock() = Some(formatter);
    }

    fn add_filter(&mut self, _: Arc<dyn Filter + Send + Sync>) {}
}

impl Default for MemoryHandler {
    fn default() -> Self {
        Self::new()
    }
}
