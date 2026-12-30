//! unix socket 上的最小 HTTP/1.1 服务。
//!
//! 只暴露两个端点（规格第 2 节）：
//!   GET  /api/state   完整状态（含 csrf）
//!   POST /api/action  动作分发，要求 X-CSRF-Token
//! 同时兼容 fnOS 网关转发时带上的 /app/smr-manager 前缀。

use crate::backend::{ActionError, ActionRequest, Backend};
use serde_json::json;
use std::fs;
use std::io::{self, Read, Write};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::sync::Arc;
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

pub const MAX_HEADER_BYTES: usize = 64 * 1024;
pub const MAX_BODY_BYTES: usize = 64 * 1024;
pub const IO_TIMEOUT: Duration = Duration::from_secs(30);
pub const API_PREFIX: &str = "/app/smr-manager";

// ---------------------------------------------------------------------------
// CSRF
// ---------------------------------------------------------------------------

/// 生成 32 位十六进制 CSRF token；优先 /dev/urandom，退化到时间/pid 混合。
pub fn generate_token() -> String {
    let mut bytes = [0u8; 16];
    let from_urandom = fs::File::open("/dev/urandom")
        .and_then(|mut file| file.read_exact(&mut bytes))
        .is_ok();
    if !from_urandom {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|duration| duration.as_nanos())
            .unwrap_or(0);
        let pid = std::process::id() as u128;
        let mut seed = nanos ^ (pid << 64);
        for chunk in bytes.chunks_mut(8) {
            seed = seed
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            let value = seed.to_le_bytes();
            for (index, byte) in chunk.iter_mut().enumerate() {
                *byte = value[index];
            }
        }
    }
    let mut token = String::with_capacity(32);
    for byte in bytes {
        token.push_str(&format!("{byte:02x}"));
    }
    token
}

/// 常数时间比较，避免通过响应时间猜测 token。
pub fn constant_time_eq(left: &str, right: &str) -> bool {
    let left = left.as_bytes();
    let right = right.as_bytes();
    if left.len() != right.len() {
        return false;
    }
    let mut difference = 0u8;
    for (a, b) in left.iter().zip(right.iter()) {
        difference |= a ^ b;
    }
    difference == 0
}

/// 校验请求头里的 token。
pub fn verify_token(expected: &str, supplied: &str) -> bool {
    if expected.is_empty() || supplied.is_empty() {
        return false;
    }
    constant_time_eq(expected, supplied)
}

// ---------------------------------------------------------------------------
// 请求 / 响应
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
pub struct Request {
    pub method: String,
    pub path: String,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

impl Request {
    pub fn header(&self, name: &str) -> Option<&str> {
        let name = name.to_ascii_lowercase();
        self.headers
            .iter()
            .find(|(key, _)| key.eq_ignore_ascii_case(&name))
            .map(|(_, value)| value.as_str())
    }

    pub fn is_admin(&self) -> bool {
        matches!(
            self.header("x-trim-isadmin").map(str::trim),
            Some("true") | Some("1") | Some("yes")
        )
    }
}

#[derive(Debug)]
pub struct Response {
    pub status: u16,
    pub content_type: &'static str,
    pub body: Vec<u8>,
}

impl Response {
    pub fn json(status: u16, value: &serde_json::Value) -> Response {
        Response {
            status,
            content_type: "application/json; charset=utf-8",
            body: serde_json::to_vec(value).unwrap_or_else(|_| b"{}".to_vec()),
        }
    }

    pub fn error(error: &ActionError) -> Response {
        Response::json(error.status, &json!({ "error": error.message }))
    }

    pub fn ok_json(value: &serde_json::Value) -> Response {
        Response::json(200, value)
    }

    fn reason(&self) -> &'static str {
        match self.status {
            200 => "OK",
            201 => "Created",
            202 => "Accepted",
            204 => "No Content",
            400 => "Bad Request",
            409 => "Conflict",
            422 => "Unprocessable Entity",
            403 => "Forbidden",
            404 => "Not Found",
            405 => "Method Not Allowed",
            408 => "Request Timeout",
            413 => "Payload Too Large",
            431 => "Request Header Fields Too Large",
            500 => "Internal Server Error",
            503 => "Service Unavailable",
            _ => "Unknown",
        }
    }

    pub fn write_to(&self, stream: &mut UnixStream) -> io::Result<()> {
        let head = format!(
            "HTTP/1.1 {} {}\r\nContent-Type: {}\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            self.status,
            self.reason(),
            self.content_type,
            self.body.len()
        );
        stream.write_all(head.as_bytes())?;
        stream.write_all(&self.body)?;
        stream.flush()
    }
}

#[derive(Debug)]
pub enum HttpError {
    Io(io::Error),
    Incomplete,
    HeaderTooLarge,
    PayloadTooLarge,
    Malformed(String),
    Timeout,
}

impl From<io::Error> for HttpError {
    fn from(error: io::Error) -> Self {
        match error.kind() {
            io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut => HttpError::Timeout,
            _ => HttpError::Io(error),
        }
    }
}

impl HttpError {
    pub fn response(&self) -> Response {
        match self {
            HttpError::HeaderTooLarge => {
                Response::json(431, &json!({ "error": "请求头过大" }))
            }
            HttpError::PayloadTooLarge => {
                Response::json(413, &json!({ "error": "请求体过大" }))
            }
            HttpError::Timeout => Response::json(408, &json!({ "error": "请求超时" })),
            HttpError::Malformed(message) => {
                Response::json(400, &json!({ "error": message }))
            }
            HttpError::Io(error) => Response::json(
                400,
                &json!({ "error": format!("读取请求失败：{error}") }),
            ),
            HttpError::Incomplete => Response::json(400, &json!({ "error": "请求不完整" })),
        }
    }
}

fn find_header_end(buffer: &[u8]) -> Option<usize> {
    buffer
        .windows(4)
        .position(|window| window == b"\r\n\r\n")
        .map(|index| index + 4)
}

/// 读取并解析一个 HTTP 请求。
pub fn read_request(stream: &mut UnixStream) -> Result<Request, HttpError> {
    let mut buffer: Vec<u8> = Vec::with_capacity(4096);
    let mut chunk = [0u8; 8192];
    let header_end = loop {
        if let Some(end) = find_header_end(&buffer) {
            break end;
        }
        if buffer.len() > MAX_HEADER_BYTES {
            return Err(HttpError::HeaderTooLarge);
        }
        let read = stream.read(&mut chunk)?;
        if read == 0 {
            return Err(HttpError::Incomplete);
        }
        buffer.extend_from_slice(&chunk[..read]);
    };

    let head = String::from_utf8_lossy(&buffer[..header_end - 4]).into_owned();
    let mut lines = head.split("\r\n");
    let request_line = lines.next().unwrap_or("").trim();
    let mut parts = request_line.split_whitespace();
    let method = parts.next().unwrap_or("").to_ascii_uppercase();
    let target = parts.next().unwrap_or("");
    let version = parts.next().unwrap_or("");
    if method.is_empty() || target.is_empty() || !version.starts_with("HTTP/") {
        return Err(HttpError::Malformed("请求行无效".to_string()));
    }

    let mut headers = Vec::new();
    for line in lines {
        if line.is_empty() {
            continue;
        }
        match line.split_once(':') {
            Some((name, value)) => headers.push((name.trim().to_string(), value.trim().to_string())),
            None => return Err(HttpError::Malformed("请求头无效".to_string())),
        }
    }

    let mut content_length = 0usize;
    for (name, value) in &headers {
        if name.eq_ignore_ascii_case("content-length") {
            content_length = value
                .parse::<usize>()
                .map_err(|_| HttpError::Malformed("Content-Length 无效".to_string()))?;
        }
    }
    if content_length > MAX_BODY_BYTES {
        return Err(HttpError::PayloadTooLarge);
    }

    let mut body = buffer[header_end..].to_vec();
    while body.len() < content_length {
        let read = stream.read(&mut chunk)?;
        if read == 0 {
            return Err(HttpError::Incomplete);
        }
        body.extend_from_slice(&chunk[..read]);
    }
    body.truncate(content_length);

    Ok(Request {
        method,
        path: target.to_string(),
        headers,
        body,
    })
}

/// 去掉 query 与 fnOS 网关前缀，得到内部路由。
pub fn normalize_path(path: &str) -> String {
    let without_query = path.split(['?', '#']).next().unwrap_or("");
    let trimmed = without_query.trim_end_matches('/');
    let without_prefix = if let Some(rest) = trimmed.strip_prefix(API_PREFIX) {
        rest
    } else {
        trimmed
    };
    if without_prefix.is_empty() {
        "/".to_string()
    } else {
        without_prefix.to_string()
    }
}

/// 路由一个请求。
pub fn route(request: &Request, backend: &Arc<Backend>) -> Response {
    let path = normalize_path(&request.path);
    let method = request.method.as_str();
    // 先按路径分发，再判断方法：未知端点一律 404，已知端点方法不符才是 405。
    match path.as_str() {
        "/api/state" => match method {
            "GET" | "HEAD" => {
                let state = backend.state();
                match serde_json::to_value(&state) {
                    Ok(value) => Response::ok_json(&value),
                    Err(error) => Response::json(
                        500,
                        &json!({ "error": format!("状态序列化失败：{error}") }),
                    ),
                }
            }
            _ => Response::json(405, &json!({ "error": "该端点只支持 GET" })),
        },
        "/api/action" => match method {
            "POST" => handle_action(request, backend),
            _ => Response::json(405, &json!({ "error": "该端点只支持 POST" })),
        },
        "/" => match method {
            "GET" | "HEAD" => serve_static(&path, backend),
            _ => Response::json(405, &json!({ "error": "该端点只支持 GET" })),
        },
        _ => match method {
            // 页面资源（app.js / style.css）与根路径共用同一个静态目录。
            "GET" | "HEAD" => serve_static(&path, backend),
            _ => Response::json(404, &json!({ "error": "未知端点" })),
        },
    }
}


/// 静态资源的内容类型。www 下只有三种文件，用不着引 HTTP 库。
fn static_content_type(name: &str) -> &'static str {
    match name.rsplit('.').next().unwrap_or("") {
        "html" => "text/html; charset=utf-8",
        "js" => "application/javascript; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "json" => "application/json; charset=utf-8",
        "png" => "image/png",
        "svg" => "image/svg+xml",
        "ico" => "image/x-icon",
        "woff2" => "font/woff2",
        _ => "application/octet-stream",
    }
}

/// 从 <root>/www 输出页面资源。
///
/// 只认单层文件名：路径分隔符和 .. 一律拒绝，避免 ../../etc/passwd 这类请求
/// 把 www 之外的文件读出去。
fn serve_static(path: &str, backend: &Arc<Backend>) -> Response {
    let name = match path {
        "/" | "" => "index.html",
        other => other.trim_start_matches('/'),
    };
    if name.is_empty()
        || name.contains('/')
        || name.contains('\\')
        || name.contains("..")
        || name.starts_with('.')
    {
        return Response::json(404, &json!({ "error": "未知端点" }));
    }
    let file = backend.env.root.join("www").join(name);
    let Ok(body) = std::fs::read(&file) else {
        return Response::json(404, &json!({ "error": "未知端点" }));
    };
    Response {
        status: 200,
        content_type: static_content_type(name),
        body,
    }
}

fn handle_action(request: &Request, backend: &Arc<Backend>) -> Response {
    let supplied = request.header("x-csrf-token").unwrap_or("");
    if !verify_token(&backend.csrf, supplied) {
        return Response::json(403, &json!({ "error": "CSRF 校验失败" }));
    }

    let action: ActionRequest = match serde_json::from_slice(&request.body) {
        Ok(action) => action,
        Err(error) => {
            return Response::json(
                400,
                &json!({ "error": format!("请求体不是合法的动作 JSON：{error}") }),
            )
        }
    };

    match backend.submit(action, request.is_admin()) {
        Ok(operation) => Response::json(202, &json!({ "accepted": true, "operation": operation })),
        Err(error) => Response::error(&error),
    }
}

fn handle_connection(mut stream: UnixStream, backend: Arc<Backend>) {
    let _ = stream.set_read_timeout(Some(IO_TIMEOUT));
    let _ = stream.set_write_timeout(Some(IO_TIMEOUT));
    let response = match read_request(&mut stream) {
        Ok(request) => route(&request, &backend),
        Err(error) => error.response(),
    };
    let _ = response.write_to(&mut stream);
}

/// 在已 bind 的 listener 上循环处理连接。
pub fn serve(listener: UnixListener, backend: Arc<Backend>) -> io::Result<()> {
    for stream in listener.incoming() {
        match stream {
            Ok(stream) => {
                let backend = Arc::clone(&backend);
                thread::spawn(move || handle_connection(stream, backend));
            }
            Err(error) => {
                if error.kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                return Err(error);
            }
        }
    }
    Ok(())
}

/// 绑定 socket 并开始服务；返回时删除 socket 文件。
pub fn run(backend: Arc<Backend>) -> io::Result<()> {
    let path = backend.env.socket_path();
    let listener = bind(&path)?;
    let result = serve(listener, Arc::clone(&backend));
    let _ = fs::remove_file(&path);
    result
}

/// 绑定前清理残留 socket。
pub fn bind(path: &Path) -> io::Result<UnixListener> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    if path.exists() {
        match UnixStream::connect(path) {
            Ok(_) => {
                return Err(io::Error::new(
                    io::ErrorKind::AddrInUse,
                    format!("socket {} 已被占用", path.display()),
                ))
            }
            Err(_) => {
                let _ = fs::remove_file(path);
            }
        }
    }
    let listener = UnixListener::bind(path)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o660));
    }
    Ok(listener)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backend::Env;
    use std::io::BufRead;
    use std::io::BufReader;
    use std::path::PathBuf;

    fn temp_root(tag: &str) -> PathBuf {
        let unique = std::sync::atomic::AtomicU32::new(0);
        let _ = &unique;
        let path = std::env::temp_dir().join(format!(
            "smr-daemon-{}-{}-{}",
            std::process::id(),
            tag,
            std::time::SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|duration| duration.as_nanos())
                .unwrap_or(0)
        ));
        let _ = fs::remove_dir_all(&path);
        fs::create_dir_all(&path).expect("建目录");
        path
    }

    fn fake_backend(root: &Path, token: &str) -> Arc<Backend> {
        let var = root.join("var");
        fs::create_dir_all(&var).expect("建目录");
        let sysfs = root.join("sys");
        fs::create_dir_all(sysfs.join("class/block")).expect("建目录");
        let env = Env::with_paths(root, &var, &sysfs, root.join("dev"), root.join("mountinfo"));
        Arc::new(Backend::new(env, token.to_string()))
    }

    #[test]
    fn token_has_32_hex_chars_and_is_random() {
        let first = generate_token();
        let second = generate_token();
        assert_eq!(first.len(), 32);
        assert!(first.chars().all(|ch| ch.is_ascii_hexdigit()));
        assert_ne!(first, second);
    }

    #[test]
    fn constant_time_comparison() {
        assert!(constant_time_eq("abc", "abc"));
        assert!(!constant_time_eq("abc", "abd"));
        assert!(!constant_time_eq("abc", "ab"));
        assert!(!constant_time_eq("", "a"));
        assert!(verify_token("deadbeef", "deadbeef"));
        assert!(!verify_token("deadbeef", "deadbeee"));
        assert!(!verify_token("", ""), "空 token 必须校验失败");
        assert!(!verify_token("deadbeef", ""));
    }

    #[test]
    fn path_normalization_strips_prefix_and_query() {
        assert_eq!(normalize_path("/api/state"), "/api/state");
        assert_eq!(normalize_path("/app/smr-manager/api/state?x=1"), "/api/state");
        assert_eq!(normalize_path("/app/smr-manager/api/action"), "/api/action");
        assert_eq!(normalize_path("/api/state/"), "/api/state");
        assert_eq!(normalize_path("/"), "/");
        assert_eq!(normalize_path(""), "/");
    }

    fn request(method: &str, path: &str, headers: &[(&str, &str)], body: &str) -> Request {
        Request {
            method: method.to_string(),
            path: path.to_string(),
            headers: headers
                .iter()
                .map(|(name, value)| (name.to_string(), value.to_string()))
                .collect(),
            body: body.as_bytes().to_vec(),
        }
    }

    #[test]
    fn csrf_is_enforced_on_action() {
        let root = temp_root("csrf");
        let backend = fake_backend(&root, "token-123");
        let response = route(&request("POST", "/api/action", &[], r#"{"action":"identify"}"#), &backend);
        assert_eq!(response.status, 403);
        let body = String::from_utf8(response.body).expect("utf8");
        assert!(body.contains("CSRF"));

        let wrong = route(
            &request(
                "POST",
                "/api/action",
                &[("X-CSRF-Token", "wrong")],
                r#"{"action":"identify"}"#,
            ),
            &backend,
        );
        assert_eq!(wrong.status, 403);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn state_is_served_without_csrf() {
        let root = temp_root("state");
        let backend = fake_backend(&root, "token-abc");
        let response = route(&request("GET", "/api/state", &[], ""), &backend);
        assert_eq!(response.status, 200);
        let value: serde_json::Value = serde_json::from_slice(&response.body).expect("json");
        assert_eq!(value["csrf"], serde_json::json!("token-abc"));
        assert!(value["version"].is_string());
        assert!(value.get("services").is_none());
        assert!(value["disks"].is_array());
        assert!(value["dependencies"]["items"].is_array());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn action_validation_errors_are_reported() {
        let root = temp_root("action");
        let backend = fake_backend(&root, "token-abc");
        let response = route(
            &request(
                "POST",
                "/app/smr-manager/api/action",
                &[("X-CSRF-Token", "token-abc")],
                r#"{"action":"activate"}"#,
            ),
            &backend,
        );
        assert_eq!(response.status, 400);
        let value: serde_json::Value = serde_json::from_slice(&response.body).expect("json");
        assert!(value["error"].as_str().unwrap_or("").contains("不支持该操作"));
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn unknown_routes_and_methods() {
        let root = temp_root("routes");
        let backend = fake_backend(&root, "t");
        // serve_static 从 <root>/www 读页面，而夹具只建了 var/sys，GET "/" 便一直
        // 是 404。补上 index.html，这条与依赖检查无关的历史夹具缺口才不再误报。
        fs::create_dir_all(root.join("www")).expect("建 www");
        fs::write(root.join("www").join("index.html"), "<!doctype html>").expect("写页面");
        // 未知端点：无论方法，都是 404
        assert_eq!(route(&request("GET", "/api/nope", &[], ""), &backend).status, 404);
        assert_eq!(route(&request("POST", "/nope", &[], ""), &backend).status, 404);
        // 已知端点方法不符：405
        assert_eq!(route(&request("POST", "/api/state", &[], ""), &backend).status, 405);
        assert_eq!(route(&request("DELETE", "/api/action", &[], ""), &backend).status, 405);
        assert_eq!(route(&request("GET", "/", &[], ""), &backend).status, 200);
        // 带 fnOS 前缀的路径同样可用
        assert_eq!(
            route(&request("GET", "/app/smr-manager/api/state", &[], ""), &backend).status,
            200
        );
        let _ = fs::remove_dir_all(&root);
    }

    /// 端到端：真实 unix socket 上跑一个 GET 与一个 POST。
    #[test]
    fn serves_over_unix_socket() {
        let root = temp_root("socket");
        let backend = fake_backend(&root, "socket-token");
        let socket = root.join("app.sock");
        let listener = bind(&socket).expect("bind");
        let serving = Arc::clone(&backend);
        thread::spawn(move || {
            let _ = serve(listener, serving);
        });
        // 等待 socket 可连接
        let mut stream = None;
        for _ in 0..50 {
            match UnixStream::connect(&socket) {
                Ok(connection) => {
                    stream = Some(connection);
                    break;
                }
                Err(_) => thread::sleep(Duration::from_millis(20)),
            }
        }
        let stream = stream.expect("应能连接到 socket");
        let mut writer = stream.try_clone().expect("clone");
        writer
            .write_all(b"GET /api/state HTTP/1.1\r\nHost: localhost\r\n\r\n")
            .expect("写请求");
        let mut reader = BufReader::new(stream);
        let mut status_line = String::new();
        reader.read_line(&mut status_line).expect("读状态行");
        assert!(status_line.starts_with("HTTP/1.1 200"), "实际 {status_line}");

        let mut content_length = 0usize;
        loop {
            let mut line = String::new();
            reader.read_line(&mut line).expect("读头");
            if line == "\r\n" {
                break;
            }
            if let Some(value) = line.strip_prefix("Content-Length: ") {
                content_length = value.trim().parse().unwrap_or(0);
            }
        }
        let mut body = vec![0u8; content_length];
        reader.read_exact(&mut body).expect("读 body");
        let value: serde_json::Value = serde_json::from_slice(&body).expect("json");
        assert_eq!(value["csrf"], serde_json::json!("socket-token"));

        // 无 token 的 POST 必须 403
        let mut second = UnixStream::connect(&socket).expect("连接");
        second
            .write_all(b"POST /api/action HTTP/1.1\r\nContent-Length: 21\r\n\r\n{\"action\":\"identify\"}")
            .expect("写请求");
        let mut reader = BufReader::new(second);
        let mut line = String::new();
        reader.read_line(&mut line).expect("读");
        assert!(line.starts_with("HTTP/1.1 403"), "实际 {line}");
        let _ = fs::remove_dir_all(&root);
    }
}
