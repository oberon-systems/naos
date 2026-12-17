//! The browser of a Run: Chromium in a VM of its own booted from the sandbox image, driven by the
//! agent through the built-in MCP server `browser` and watched or taken over by an operator.
pub mod client;
pub mod gate;
pub mod host;
pub mod view;
pub mod vm;

use std::collections::HashMap;
use std::sync::{LazyLock, Mutex};

use serde::Deserialize;
use serde_json::{json, Map, Value};

use crate::libs::api::RuntimeSpec;
use crate::libs::error::AgentError;
use crate::libs::sandbox::SandboxImage;

pub const SERVER: &str = "browser";
pub const BROWSER_DIR: &str = "browsers";
pub const MCP_PORT: u32 = 5001;
pub const CDP_PORT: u32 = 5002;
const ID_PREFIX: &str = "brw_";

/// The tools of the server, each with the arguments it takes; the rest of Playwright MCP's
/// (code, files, the network log) is never reachable.
pub const TOOLS: &[&str] = &[
    "navigate",
    "navigate_back",
    "snapshot",
    "take_screenshot",
    "click",
    "type",
    "press_key",
    "hover",
    "select_option",
    "wait_for",
    "tabs",
    "close",
];

/// A browser policy as the API resolved it for one Run.
#[derive(Debug, Clone, Deserialize)]
pub struct Snapshot {
    pub image: SandboxImage,
    pub runtime: RuntimeSpec,
    #[serde(default)]
    pub network: Option<Value>,
    pub limits: Limits,
}

#[derive(Debug, Clone, Copy, Deserialize)]
pub struct Limits {
    pub call_timeout_seconds: u64,
    pub snapshot_bytes: usize,
    pub screenshot_bytes: usize,
}

impl Snapshot {
    pub fn parse(document: &Value) -> Result<Self, AgentError> {
        let snapshot: Self = serde_json::from_value(document.clone())
            .map_err(|err| AgentError::Runtime(format!("invalid browser: {err}")))?;
        let limits = snapshot.limits;
        if !(1..=300).contains(&limits.call_timeout_seconds)
            || !(4096..=1 << 20).contains(&limits.snapshot_bytes)
            || !(16384..=2 << 20).contains(&limits.screenshot_bytes)
        {
            return Err(AgentError::Runtime(
                "invalid browser: a limit is out of bounds".into(),
            ));
        }
        Ok(snapshot)
    }

    /// What the image reads from fw_cfg: the role it boots in and the proxy it pipes to.
    pub fn session(&self, egress_port: u32) -> Value {
        json!({"role": "browser", "egress_port": egress_port})
    }
}

pub fn is_browser_id(value: &str) -> bool {
    value.strip_prefix(ID_PREFIX).is_some_and(|hex| {
        hex.len() == 16 && hex.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    })
}

fn new_id() -> Result<String, AgentError> {
    Ok(format!("{ID_PREFIX}{}", crate::libs::ids::random_hex(8)?))
}

/// Who holds the browser of each Run; while someone does, the agent's calls are refused.
static HOLDS: LazyLock<Mutex<HashMap<String, String>>> = LazyLock::new(Mutex::default);

pub fn hold(run_id: &str, user: &str) {
    HOLDS
        .lock()
        .expect("holds")
        .insert(run_id.to_owned(), user.to_owned());
}

pub fn release(run_id: &str) {
    HOLDS.lock().expect("holds").remove(run_id);
}

pub fn holder(run_id: &str) -> Option<String> {
    HOLDS.lock().expect("holds").get(run_id).cloned()
}

fn string(description: &str) -> Value {
    json!({"type": "string", "description": description})
}

fn target() -> Map<String, Value> {
    let mut properties = Map::new();
    properties.insert(
        "element".into(),
        string("What the element is, in words, for the audit of the call"),
    );
    properties.insert(
        "target".into(),
        string("The element's ref from the last browser__snapshot"),
    );
    properties
}

/// The arguments one tool takes, by name, as JSON schemas; `required` lists those it needs.
fn arguments(tool: &str) -> Option<(Map<String, Value>, &'static [&'static str])> {
    let mut properties = Map::new();
    let required: &'static [&'static str] = match tool {
        "navigate" => {
            properties.insert("url".into(), string("An http or https URL"));
            &["url"]
        }
        "navigate_back" | "close" => &[],
        "snapshot" => {
            properties.insert("target".into(), string("Only this element's subtree"));
            properties.insert("depth".into(), json!({"type": "number"}));
            properties.insert("boxes".into(), json!({"type": "boolean"}));
            &[]
        }
        "take_screenshot" => {
            properties = target();
            properties.insert(
                "type".into(),
                json!({"type": "string", "enum": ["png", "jpeg"]}),
            );
            properties.insert("fullPage".into(), json!({"type": "boolean"}));
            &[]
        }
        "click" => {
            properties = target();
            properties.insert("doubleClick".into(), json!({"type": "boolean"}));
            properties.insert(
                "button".into(),
                json!({"type": "string", "enum": ["left", "right", "middle"]}),
            );
            properties.insert(
                "modifiers".into(),
                json!({"type": "array", "items": {"type": "string", "enum": ["Alt", "Control", "ControlOrMeta", "Meta", "Shift"]}}),
            );
            &["target"]
        }
        "type" => {
            properties = target();
            properties.insert("text".into(), json!({"type": "string"}));
            properties.insert("submit".into(), json!({"type": "boolean"}));
            properties.insert("slowly".into(), json!({"type": "boolean"}));
            &["target", "text"]
        }
        "press_key" => {
            properties.insert(
                "key".into(),
                string("A key name such as Enter or a character"),
            );
            &["key"]
        }
        "hover" => {
            properties = target();
            &["target"]
        }
        "select_option" => {
            properties = target();
            properties.insert(
                "values".into(),
                json!({"type": "array", "items": {"type": "string"}}),
            );
            &["target", "values"]
        }
        "wait_for" => {
            properties.insert("time".into(), json!({"type": "number"}));
            properties.insert("text".into(), json!({"type": "string"}));
            properties.insert("textGone".into(), json!({"type": "string"}));
            &[]
        }
        "tabs" => {
            properties.insert(
                "action".into(),
                json!({"type": "string", "enum": ["list", "new", "close", "select"]}),
            );
            properties.insert("index".into(), json!({"type": "number"}));
            properties.insert("url".into(), string("For new: an http or https URL"));
            &["action"]
        }
        _ => return None,
    };
    Some((properties, required))
}

fn description(tool: &str) -> &'static str {
    match tool {
        "navigate" => "Open an http or https URL in the Run's browser. The browser reaches only the hosts of its network policy.",
        "navigate_back" => "Go back to the previous page.",
        "snapshot" => "The accessibility snapshot of the current page: its text and the refs of its elements. Better than a screenshot.",
        "take_screenshot" => "A screenshot of the current page, or of one element.",
        "click" => "Click an element by its ref from the last snapshot.",
        "type" => "Type text into an editable element.",
        "press_key" => "Press one key on the keyboard.",
        "hover" => "Move the mouse over an element.",
        "select_option" => "Select options in a dropdown.",
        "wait_for" => "Wait for text to appear or disappear, or for some seconds.",
        "tabs" => "List, open, close or select a tab.",
        _ => "Close the current page.",
    }
}

/// The tools/list entry of one tool.
pub fn schema(tool: &str) -> Option<Value> {
    let (properties, required) = arguments(tool)?;
    Some(json!({
        "name": format!("{SERVER}__{tool}"),
        "description": description(tool),
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": false,
        },
    }))
}

/// The arguments as Playwright MCP gets them: only those the tool lists, and a URL only over
/// http or https, so no file, script or browser page is ever opened.
pub fn checked(tool: &str, arguments: Value) -> Result<Value, String> {
    let (properties, required) = self::arguments(tool).ok_or("unknown tool")?;
    let Value::Object(given) = arguments else {
        return Err("invalid arguments: expected an object".into());
    };
    if let Some(name) = given.keys().find(|name| !properties.contains_key(*name)) {
        return Err(format!("invalid arguments: {tool} takes no {name}"));
    }
    if let Some(name) = required.iter().find(|name| !given.contains_key(**name)) {
        return Err(format!("invalid arguments: {name} is required"));
    }
    if let Some(url) = given.get("url") {
        let url = url.as_str().ok_or("invalid arguments: url is a string")?;
        let parsed = url::Url::parse(url).map_err(|_| "invalid arguments: url is not a URL")?;
        if !matches!(parsed.scheme(), "http" | "https") {
            return Err("only http and https URLs are opened".into());
        }
    }
    Ok(Value::Object(given))
}

#[cfg(test)]
mod tests;
