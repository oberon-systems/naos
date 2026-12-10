use std::fs::File;
use std::io::{self, Read};

use hmac::{Hmac, KeyInit, Mac};
use sha2::{Digest, Sha256};

const DIGITS: &[u8; 16] = b"0123456789abcdef";

pub fn hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        out.push(char::from(DIGITS[usize::from(byte >> 4)]));
        out.push(char::from(DIGITS[usize::from(byte & 0x0f)]));
    }
    out
}

pub fn random_hex(bytes: usize) -> io::Result<String> {
    let mut buffer = vec![0u8; bytes];
    File::open("/dev/urandom")?.read_exact(&mut buffer)?;
    Ok(hex(&buffer))
}

/// The api's operator signature: HMAC-SHA256 under the key's hex text, over the
/// method, the target as sent, the timestamp, the nonce and the body's sha256.
pub fn signature(
    key: &str,
    method: &str,
    target: &str,
    timestamp: &str,
    nonce: &str,
    body: &[u8],
) -> String {
    let body_hash = hex(&Sha256::digest(body));
    let method = method.to_ascii_uppercase();
    let message = [
        method.as_str(),
        target,
        timestamp,
        nonce,
        body_hash.as_str(),
    ]
    .join("\n");
    let mut mac = <Hmac<Sha256> as KeyInit>::new_from_slice(key.as_bytes())
        .expect("hmac takes a key of any length");
    mac.update(message.as_bytes());
    hex(&mac.finalize().into_bytes())
}

pub fn headers(
    credential: &str,
    key: &str,
    method: &str,
    target: &str,
    body: &[u8],
    now: i64,
) -> io::Result<Vec<(&'static str, String)>> {
    let timestamp = now.to_string();
    let nonce = random_hex(16)?;
    let signed = signature(key, method, target, &timestamp, &nonce, body);
    Ok(vec![
        ("x-credential", credential.to_string()),
        ("x-timestamp", timestamp),
        ("x-nonce", nonce),
        ("x-signature", signed),
    ])
}

#[cfg(test)]
mod tests;
