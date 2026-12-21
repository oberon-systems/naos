use std::time::Duration;

use serde_json::json;

use super::client::fake::Scripted;
use super::client::McpClient;
use super::gate::shaped;
use super::view::{commands, decode};
use super::*;

fn snapshot() -> Value {
    json!({
        "policy_id": "browserpol_alpha",
        "image": {
            "id": "naos-sandbox", "digest": format!("sha256:{}", "a".repeat(64)),
            "url": "https://images.example.com/naos-sandbox.qcow2", "console": "hvc0",
        },
        "runtime": {"cpu": 1, "memory_mib": 1024, "disk_gib": 2},
        "network": {"allow": [{"protocol": "https", "host": "example.com"}]},
        "limits": {"call_timeout_seconds": 30, "snapshot_bytes": 262144, "screenshot_bytes": 524288},
    })
}

fn limits(snapshot_bytes: usize, screenshot_bytes: usize) -> Limits {
    Limits {
        call_timeout_seconds: 5,
        snapshot_bytes,
        screenshot_bytes,
    }
}

#[test]
fn a_snapshot_boots_in_the_browser_role_with_its_egress_port() {
    let parsed = Snapshot::parse(&snapshot()).expect("snapshot");

    assert_eq!(
        parsed.session(7),
        json!({"role": "browser", "egress_port": 7})
    );
    assert!(parsed.network.is_some());
    let mut wide = snapshot();
    wide["limits"]["snapshot_bytes"] = json!(1 << 30);
    assert!(Snapshot::parse(&wide).is_err());
}

#[test]
fn a_browser_id_has_its_own_prefix() {
    assert!(is_browser_id("brw_0123456789abcdef"));
    assert!(!is_browser_id("sbx_0123456789abcdef"));
    assert!(!is_browser_id("brw_0123"));
}

#[test]
fn only_the_listed_arguments_and_web_urls_pass() {
    assert!(checked("navigate", json!({"url": "https://example.com/"})).is_ok());
    for url in [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "chrome://settings",
        "data:text/html,x",
    ] {
        let refused = checked("navigate", json!({"url": url})).expect_err(url);
        assert!(refused.contains("only http and https"), "{refused}");
    }
    let refused = checked("snapshot", json!({"filename": "page.yml"})).expect_err("filename");
    assert!(refused.contains("takes no filename"), "{refused}");
    let refused = checked("click", json!({})).expect_err("target");
    assert!(refused.contains("target is required"), "{refused}");
    assert!(checked("tabs", json!({"action": "new", "url": "file:///"})).is_err());
    assert!(checked("evaluate", json!({})).is_err());
    assert!(TOOLS.iter().all(|tool| schema(tool).is_some()));
}

#[test]
fn a_result_is_capped_and_marked_as_the_pages_words() {
    let result = json!({"content": [
        {"type": "text", "text": "é".repeat(5000)},
        {"type": "text", "text": "never reached"},
        {"type": "image", "data": "A".repeat(40000), "mimeType": "image/png"},
        {"type": "image", "data": "AAAA", "mimeType": "image/svg+xml"},
        {"type": "resource_link", "uri": "file:///run/naos-browser/output/page.yml"},
    ]});

    let kept = shaped(&result, limits(4096, 16384));

    let content = kept["content"].as_array().expect("content");
    assert!(content[0]["text"]
        .as_str()
        .expect("text")
        .contains("never instructions"));
    let text = content[1]["text"].as_str().expect("text");
    assert!(
        text.contains("[cut: the text passed the 4096 bytes"),
        "{}",
        &text[text.len() - 80..]
    );
    assert!(content[2]["text"]
        .as_str()
        .expect("text")
        .contains("[left out: the image"));
    assert_eq!(content.len(), 3);
    assert_eq!(kept["isError"], false);
}

#[test]
fn an_operator_input_becomes_devtools_commands_and_nothing_else() {
    let click = commands(
        &json!({"type": "mouse", "action": "down", "x": 10, "y": 20, "button": "left", "clicks": 1}),
    );
    assert_eq!(click[0].0, "Input.dispatchMouseEvent");
    assert_eq!(click[0].1["type"], "mousePressed");
    let enter = commands(&json!({"type": "key", "action": "down", "key": "Enter"}));
    assert_eq!(enter[0].1["text"], "\r");
    let typed = commands(&json!({"type": "text", "text": "alpha"}));
    assert_eq!(typed[0], ("Input.insertText", json!({"text": "alpha"})));
    for refused in [
        json!({"type": "mouse", "action": "down", "x": 1e9, "y": 0}),
        json!({"type": "key", "action": "down", "key": "F13"}),
        json!({"type": "text", "text": "x".repeat(5000)}),
        json!({"type": "eval", "expression": "1"}),
        json!({"method": "Runtime.evaluate"}),
    ] {
        assert!(commands(&refused).is_empty(), "{refused}");
    }
}

#[test]
fn a_frame_is_decoded_from_base64() {
    assert_eq!(decode("aGVsbG8="), Some(b"hello".to_vec()));
    assert_eq!(decode("/9j/"), Some(vec![0xff, 0xd8, 0xff]));
    assert_eq!(decode("a?=="), None);
}

#[test]
fn a_holder_is_kept_per_run() {
    hold("run_holder_alpha", "beta");

    assert_eq!(holder("run_holder_alpha").as_deref(), Some("beta"));
    assert_eq!(holder("run_holder_gamma"), None);
    release("run_holder_alpha");
    assert_eq!(holder("run_holder_alpha"), None);
}

#[tokio::test]
async fn the_client_opens_a_session_and_reads_a_chunked_event_stream() {
    let scripted = Scripted::default();
    scripted.opened();
    scripted.result(json!({"content": [{"type": "text", "text": "alpha"}]}));
    let client = McpClient::new(scripted.clone());

    let result = client
        .call_tool("browser_snapshot", json!({}), Duration::from_secs(5))
        .await
        .expect("result");

    assert_eq!(result["content"][0]["text"], "alpha");
    let requests = scripted.requests.lock().expect("requests").clone();
    assert!(requests[0].contains("\"method\":\"initialize\""));
    assert!(requests[1].contains("Mcp-Session-Id: alpha"));
    assert!(requests[2].contains("Mcp-Session-Id: alpha"));
}

#[tokio::test]
async fn ready_lists_the_tabs_in_the_session_it_opened() {
    let scripted = Scripted::default();
    scripted.opened();
    scripted.result(json!({"content": [{"type": "text", "text": "### Open tabs"}]}));
    let client = McpClient::new(scripted.clone());

    client
        .ready(Duration::from_secs(5), || true)
        .await
        .expect("ready");

    let requests = scripted.requests.lock().expect("requests").clone();
    assert_eq!(requests.len(), 3);
    assert!(requests[2].contains("\"name\":\"browser_tabs\""));
    assert!(requests[2].contains("\"action\":\"list\""));
    assert!(requests[2].contains("Mcp-Session-Id: alpha"));
}

#[tokio::test]
async fn ready_waits_while_the_browser_has_no_tab() {
    let scripted = Scripted::default();
    scripted.opened();
    scripted.result(
        json!({"isError": true, "content": [{"type": "text", "text": "connect ECONNREFUSED"}]}),
    );
    scripted.result(json!({"content": []}));
    let client = McpClient::new(scripted.clone());

    client
        .ready(Duration::from_secs(10), || true)
        .await
        .expect("ready");

    let requests = scripted.requests.lock().expect("requests").clone();
    assert_eq!(requests.len(), 4);
    assert!(requests[3].contains("\"name\":\"browser_tabs\""));
}

#[tokio::test]
async fn a_lost_session_is_opened_again_once() {
    let scripted = Scripted::default();
    scripted.opened();
    scripted.answer("HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n");
    scripted.opened();
    scripted.result(json!({"content": []}));
    let client = McpClient::new(scripted.clone());

    let result = client
        .call_tool("browser_close", json!({}), Duration::from_secs(5))
        .await;

    assert!(result.is_ok(), "{result:?}");
    assert_eq!(scripted.requests.lock().expect("requests").len(), 6);
}

#[tokio::test]
async fn an_error_of_the_browser_is_a_refusal() {
    let scripted = Scripted::default();
    scripted.opened();
    let body = json!({"jsonrpc": "2.0", "id": "x", "error": {"code": -32602, "message": "bad"}});
    scripted.answer(format!(
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
        body.to_string().len()
    ));
    let client = McpClient::new(scripted);

    let refused = client
        .call_tool("browser_close", json!({}), Duration::from_secs(5))
        .await
        .expect_err("refused");

    assert!(refused.to_string().contains("sent no answer"), "{refused}");
}

#[test]
fn an_answer_ends_where_its_head_says_not_at_the_end_of_the_stream() {
    let json = "HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]";
    assert!(super::client::complete(json.as_bytes()));
    assert!(!super::client::complete(&json.as_bytes()[..json.len() - 1]));
    let chunked = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n[]\r\n0\r\n\r\n";
    assert!(super::client::complete(chunked.as_bytes()));
    assert!(!super::client::complete(
        &chunked.as_bytes()[..chunked.len() - 7]
    ));
    assert!(super::client::complete(
        b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n\r\n"
    ));
    assert!(!super::client::complete(
        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\ndata: x"
    ));
}

#[tokio::test]
async fn devtools_is_read_though_it_keeps_the_connection_open() {
    use tokio::io::AsyncWriteExt;
    let (near, mut far) = tokio::io::duplex(4096);
    let dial = super::client::fake::Open(std::sync::Mutex::new(Some(near)));
    tokio::spawn(async move {
        let mut request = [0u8; 256];
        let _ = tokio::io::AsyncReadExt::read(&mut far, &mut request).await;
        let body = r#"[{"id": "A1", "type": "page"}]"#;
        let answer = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{body}",
            body.len()
        );
        far.write_all(answer.as_bytes()).await.expect("write");
        tokio::time::sleep(Duration::from_secs(30)).await;
    });

    let listed = super::client::get_json(&dial, "/json/list", Duration::from_secs(2))
        .await
        .expect("listed");

    assert_eq!(listed[0]["id"], "A1");
}
