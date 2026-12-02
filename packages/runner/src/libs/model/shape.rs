//! What a request may ask of the provider. An allowlist: a feature unknown here could make the
//! provider reach a host, a stored object or a model the Run's policies never named.
use serde::Deserialize;
use serde_json::Value;

use super::{google_call, model_name, MESSAGES, RESPONSES};

const MESSAGES_FIELDS: &[&str] = &[
    "cache_control",
    "context_management",
    "inference_geo",
    "max_tokens",
    "messages",
    "metadata",
    "model",
    "output_config",
    "service_tier",
    "speed",
    "stop_sequences",
    "stream",
    "system",
    "temperature",
    "thinking",
    "tool_choice",
    "tools",
    "top_k",
    "top_p",
];
const CHAT_FIELDS: &[&str] = &[
    "frequency_penalty",
    "function_call",
    "functions",
    "logit_bias",
    "logprobs",
    "max_completion_tokens",
    "max_tokens",
    "messages",
    "metadata",
    "model",
    "n",
    "parallel_tool_calls",
    "prediction",
    "presence_penalty",
    "prompt_cache_key",
    "prompt_cache_options",
    "prompt_cache_retention",
    "reasoning_effort",
    "response_format",
    "safety_identifier",
    "seed",
    "service_tier",
    "stop",
    "store",
    "stream",
    "stream_options",
    "temperature",
    "tool_choice",
    "tools",
    "top_logprobs",
    "top_p",
    "user",
    "verbosity",
];
const RESPONSES_FIELDS: &[&str] = &[
    "client_metadata",
    "include",
    "input",
    "instructions",
    "max_output_tokens",
    "max_tool_calls",
    "metadata",
    "model",
    "parallel_tool_calls",
    "prompt_cache_key",
    "prompt_cache_options",
    "prompt_cache_retention",
    "reasoning",
    "safety_identifier",
    "service_tier",
    "store",
    "stream",
    "stream_options",
    "temperature",
    "text",
    "tool_choice",
    "tools",
    "top_logprobs",
    "top_p",
    "truncation",
    "user",
];
// The limit fields of the other APIs pass here: `reserve` refuses them with its own message.
const LIMIT_FIELDS: &[&str] = super::LIMITS;
const MESSAGE_FIELDS: &[&str] = &["clear_at", "content", "output_config", "role"];
const NAMESPACE_FIELDS: &[&str] = &["description", "name", "tools", "type"];
const CHOICES: &[&str] = &["any", "auto", "custom", "function", "none", "tool"];
const GOOGLE_FIELDS: &[&str] = &[
    "contents",
    "generationConfig",
    "safetySettings",
    "systemInstruction",
    "toolConfig",
    "tools",
];
const GENERATION_FIELDS: &[&str] = &[
    "candidateCount",
    "frequencyPenalty",
    "logprobs",
    "maxOutputTokens",
    "mediaResolution",
    "presencePenalty",
    "responseJsonSchema",
    "responseLogprobs",
    "responseMimeType",
    "responseSchema",
    "seed",
    "stopSequences",
    "temperature",
    "thinkingConfig",
    "topK",
    "topP",
];
const PART_FIELDS: &[&str] = &[
    "functionCall",
    "functionResponse",
    "inlineData",
    "text",
    "thought",
    "thoughtSignature",
];

/// A tool the provider runs itself, which a model policy can grant to one of its providers.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProviderTool {
    WebFetch,
    WebSearch,
}

impl ProviderTool {
    fn covers(self, path: &str, kind: &str) -> bool {
        let dated = |prefix: &str| {
            kind.strip_prefix(prefix)
                .is_some_and(|date| date.len() == 8 && date.bytes().all(|b| b.is_ascii_digit()))
        };
        match (self, path) {
            (Self::WebFetch, MESSAGES) => dated("web_fetch_"),
            (Self::WebSearch, MESSAGES) => dated("web_search_"),
            (Self::WebSearch, RESPONSES) => matches!(kind, "web_search" | "web_search_preview"),
            _ => false,
        }
    }
}

type Checked = Result<(), String>;

/// Refuses whatever is not known to stay between the guest and the model.
pub fn check(path: &str, body: &Value, granted: &[ProviderTool]) -> Checked {
    if google_call(path).is_some() {
        return google(body);
    }
    let fields = match path {
        MESSAGES => MESSAGES_FIELDS,
        RESPONSES => RESPONSES_FIELDS,
        _ => CHAT_FIELDS,
    };
    only(body, &[fields, LIMIT_FIELDS])?;
    let tools = Tools { path, granted };
    tools.each(body)?;
    choice(path, body.get("tool_choice"), granted)?;
    match path {
        MESSAGES => {
            content(body.get("system"), |block| tools.block(block))?;
            each(body.get("messages"), "messages", |message| {
                only(message, &[MESSAGE_FIELDS])?;
                content(message.get("content"), |block| tools.block(block))
            })
        }
        RESPONSES => content(body.get("input"), |item| tools.item(item)),
        _ => each(body.get("messages"), "messages", |message| {
            content(message.get("content"), part)
        }),
    }
}

/// The names come from the guest, so they are cut to what a model name may hold.
fn refused(what: &str, name: &str) -> String {
    format!("{what} {} is not allowed", model_name(name))
}

fn kind(value: &Value) -> &str {
    value
        .get("type")
        .and_then(Value::as_str)
        .unwrap_or("missing")
}

fn absent(value: Option<&Value>) -> bool {
    value.is_none_or(Value::is_null)
}

fn only(value: &Value, allowed: &[&[&str]]) -> Checked {
    let fields = value.as_object().ok_or("an object was expected")?;
    let unknown = fields.iter().find(|(name, value)| {
        !value.is_null() && !allowed.iter().any(|names| names.contains(&name.as_str()))
    });
    unknown.map_or(Ok(()), |(name, _)| Err(refused("field", name)))
}

fn each(value: Option<&Value>, what: &str, check: impl Fn(&Value) -> Checked) -> Checked {
    match value {
        None | Some(Value::Null) => Ok(()),
        Some(Value::Array(items)) => items.iter().try_for_each(check),
        Some(_) => Err(format!("{what} must be a list")),
    }
}

/// Text, or a list whose every entry passes `check`.
fn content(value: Option<&Value>, check: impl Fn(&Value) -> Checked) -> Checked {
    match value {
        Some(Value::String(_)) => Ok(()),
        other => each(other, "content", check),
    }
}

fn choice(path: &str, value: Option<&Value>, granted: &[ProviderTool]) -> Checked {
    match value {
        None | Some(Value::Null | Value::String(_)) => Ok(()),
        Some(choice) => {
            let kind = kind(choice);
            if CHOICES.contains(&kind) || granted.iter().any(|tool| tool.covers(path, kind)) {
                return Ok(());
            }
            Err(refused("tool_choice", kind))
        }
    }
}

struct Tools<'a> {
    path: &'a str,
    granted: &'a [ProviderTool],
}

impl Tools<'_> {
    fn allow(&self, tool: &Value) -> Checked {
        if !tool.is_object() {
            return Err("a tool must be an object".into());
        }
        let kind = kind(tool);
        let client = match self.path {
            MESSAGES => kind == "custom" || absent(tool.get("type")),
            RESPONSES if kind == "namespace" => {
                only(tool, &[NAMESPACE_FIELDS])?;
                return self.each(tool);
            }
            RESPONSES if kind == "tool_search" => return in_guest(tool),
            _ => matches!(kind, "function" | "custom"),
        };
        if client || self.granted.iter().any(|tool| tool.covers(self.path, kind)) {
            return Ok(());
        }
        Err(refused("tool", kind))
    }

    fn each(&self, value: &Value) -> Checked {
        each(value.get("tools"), "tools", |tool| self.allow(tool))
    }

    /// One Anthropic content block. Blocks can nest, add tools and name sources to download.
    fn block(&self, block: &Value) -> Checked {
        match kind(block) {
            "text"
            | "thinking"
            | "redacted_thinking"
            | "tool_use"
            | "tool_reference"
            | "tool_removal"
            | "search_result"
            | "server_tool_use"
            | "web_search_tool_result" => Ok(()),
            "image" | "document" => {
                let source = block.get("source").unwrap_or(&Value::Null);
                match kind(source) {
                    "base64" | "text" => Ok(()),
                    "content" => content(source.get("content"), |inner| self.block(inner)),
                    other => Err(refused("source", other)),
                }
            }
            "tool_result" => content(block.get("content"), |inner| self.block(inner)),
            "web_fetch_tool_result" => match block.pointer("/content/content") {
                Some(document) => self.block(document),
                None => Ok(()),
            },
            "compaction" => each(block.get("tool_changes"), "tool_changes", |change| {
                self.block(change)
            }),
            "tool_addition" => {
                let tool = block.get("tool").unwrap_or(&Value::Null);
                match kind(tool) {
                    "tool_reference" => Ok(()),
                    "tool_definition" => self.allow(tool.get("definition").unwrap_or(&Value::Null)),
                    other => Err(refused("tool_addition", other)),
                }
            }
            other => Err(refused("content", other)),
        }
    }

    /// One item of a responses input. Without a type it is a message if it has a role, and
    /// otherwise a reference to something the provider stored. Some items add tools.
    fn item(&self, item: &Value) -> Checked {
        match kind(item) {
            "message" => content(item.get("content"), part),
            "missing"
                if absent(item.get("type")) && item.get("role").is_some_and(Value::is_string) =>
            {
                content(item.get("content"), part)
            }
            "function_call" | "custom_tool_call" | "reasoning" | "web_search_call" => Ok(()),
            "function_call_output" | "custom_tool_call_output" => content(item.get("output"), part),
            "additional_tools" => self.each(item),
            "tool_search_call" => in_guest(item),
            "tool_search_output" => {
                in_guest(item)?;
                self.each(item)
            }
            "agent_message" => content(item.get("content"), |inner| match kind(inner) {
                "encrypted_content" => Ok(()),
                _ => part(inner),
            }),
            other => Err(refused("input", other)),
        }
    }
}

/// A tool search the agent runs; by default the provider runs it.
fn in_guest(search: &Value) -> Checked {
    match search.get("execution").and_then(Value::as_str) {
        Some("client") => Ok(()),
        _ => Err("only a tool search with execution client is allowed".into()),
    }
}

/// Bytes the request carries itself; any other url is one the provider would download.
fn inline(url: Option<&Value>) -> Checked {
    match url.and_then(Value::as_str) {
        Some(url) if url.starts_with("data:") => Ok(()),
        _ => Err("only data: urls are allowed".into()),
    }
}

/// One content part of a chat message or of a responses item.
fn part(part: &Value) -> Checked {
    match kind(part) {
        "text" | "refusal" | "thinking" | "redacted_thinking" | "input_text" | "output_text"
        | "input_audio" => Ok(()),
        "image_url" => {
            let image = part.get("image_url");
            inline(image.and_then(|image| image.get("url")).or(image))
        }
        "input_image" if absent(part.get("file_id")) => inline(part.get("image_url")),
        "input_file" if absent(part.get("file_id")) && absent(part.get("file_url")) => Ok(()),
        "file" => {
            let file = part.get("file").unwrap_or(&Value::Null);
            only(file, &[&["file_data", "filename"]])
        }
        other => Err(refused("content", other)),
    }
}

/// A request of Google's own API. Its tools other than function declarations, file URIs and
/// cached content all make the provider act or read what the request does not carry.
fn google(body: &Value) -> Checked {
    only(body, &[GOOGLE_FIELDS])?;
    each(body.get("tools"), "tools", |tool| {
        let fields = tool.as_object().ok_or("a tool must be an object")?;
        let other = fields
            .iter()
            .find(|(name, value)| *name != "functionDeclarations" && !value.is_null());
        other.map_or(Ok(()), |(name, _)| Err(refused("tool", name)))
    })?;
    present(body.get("toolConfig"), |config| {
        only(config, &[&["functionCallingConfig"]])
    })?;
    present(body.get("generationConfig"), |config| {
        only(config, &[GENERATION_FIELDS])
    })?;
    each(body.get("safetySettings"), "safetySettings", |setting| {
        only(setting, &[&["category", "threshold"]])
    })?;
    present(body.get("systemInstruction"), google_content)?;
    each(body.get("contents"), "contents", google_content)
}

fn present(value: Option<&Value>, check: impl Fn(&Value) -> Checked) -> Checked {
    value.filter(|value| !value.is_null()).map_or(Ok(()), check)
}

fn google_content(content: &Value) -> Checked {
    only(content, &[&["parts", "role"]])?;
    each(content.get("parts"), "parts", |part| {
        only(part, &[PART_FIELDS])?;
        present(part.get("inlineData"), inline_data)?;
        present(part.get("functionResponse"), |response| {
            each(response.get("parts"), "parts", |inner| {
                only(inner, &[&["inlineData"]])?;
                present(inner.get("inlineData"), inline_data)
            })
        })
    })
}

fn inline_data(data: &Value) -> Checked {
    only(data, &[&["data", "mimeType"]])
}
