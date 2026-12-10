use std::fmt::Write;

/// Past this many cells the line table is not built and the diff says so.
const MAX_CELLS: usize = 4_000_000;
const SNIFF: usize = 8000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Op {
    Same(usize, usize),
    Gone(usize),
    Added(usize),
}

pub fn binary(data: &[u8]) -> bool {
    data[..data.len().min(SNIFF)].contains(&0) || std::str::from_utf8(data).is_err()
}

fn script(old: &[&str], new: &[&str]) -> Option<Vec<Op>> {
    let head = old.iter().zip(new).take_while(|(a, b)| a == b).count();
    let tail = old[head..]
        .iter()
        .rev()
        .zip(new[head..].iter().rev())
        .take_while(|(a, b)| a == b)
        .count();
    let (a, b) = (&old[head..old.len() - tail], &new[head..new.len() - tail]);
    if (a.len() + 1).saturating_mul(b.len() + 1) > MAX_CELLS {
        return None;
    }
    // lengths of the longest common tail from (i, j), row by row
    let width = b.len() + 1;
    let mut table = vec![0u32; (a.len() + 1) * width];
    for i in (0..a.len()).rev() {
        for j in (0..b.len()).rev() {
            table[i * width + j] = if a[i] == b[j] {
                table[(i + 1) * width + j + 1] + 1
            } else {
                table[(i + 1) * width + j].max(table[i * width + j + 1])
            };
        }
    }
    let mut ops: Vec<Op> = (0..head).map(|i| Op::Same(i, i)).collect();
    let (mut i, mut j) = (0, 0);
    while i < a.len() || j < b.len() {
        if i < a.len() && j < b.len() && a[i] == b[j] {
            ops.push(Op::Same(head + i, head + j));
            i += 1;
            j += 1;
        } else if i < a.len()
            && (j == b.len() || table[(i + 1) * width + j] >= table[i * width + j + 1])
        {
            ops.push(Op::Gone(head + i));
            i += 1;
        } else {
            ops.push(Op::Added(head + j));
            j += 1;
        }
    }
    let (old_end, new_end) = (old.len() - tail, new.len() - tail);
    ops.extend((0..tail).map(|k| Op::Same(old_end + k, new_end + k)));
    Some(ops)
}

/// A unified diff of two texts with `context` lines around each change.
pub fn unified(old: &str, new: &str, context: usize) -> Option<String> {
    let old: Vec<&str> = old.lines().collect();
    let new: Vec<&str> = new.lines().collect();
    let ops = script(&old, &new)?;
    let changed: Vec<usize> = ops
        .iter()
        .enumerate()
        .filter(|(_, op)| !matches!(op, Op::Same(..)))
        .map(|(at, _)| at)
        .collect();
    let mut out = String::new();
    let mut at = 0;
    while at < changed.len() {
        let start = changed[at].saturating_sub(context);
        let mut end = changed[at] + 1;
        while at < changed.len() && changed[at] <= end + 2 * context {
            end = changed[at] + 1;
            at += 1;
        }
        let end = (end + context).min(ops.len());
        let hunk = &ops[start..end];
        let (old_start, new_start) = hunk.iter().fold((None, None), |(o, n), op| match op {
            Op::Same(i, j) => (o.or(Some(*i)), n.or(Some(*j))),
            Op::Gone(i) => (o.or(Some(*i)), n),
            Op::Added(j) => (o, n.or(Some(*j))),
        });
        let old_count = hunk.iter().filter(|op| !matches!(op, Op::Added(_))).count();
        let new_count = hunk.iter().filter(|op| !matches!(op, Op::Gone(_))).count();
        let _ = writeln!(
            out,
            "@@ -{},{old_count} +{},{new_count} @@",
            old_start.map_or(0, |line| line + 1),
            new_start.map_or(0, |line| line + 1),
        );
        for op in hunk {
            let _ = match op {
                Op::Same(i, _) => writeln!(out, " {}", old[*i]),
                Op::Gone(i) => writeln!(out, "-{}", old[*i]),
                Op::Added(j) => writeln!(out, "+{}", new[*j]),
            };
        }
    }
    Some(out)
}

/// What an operator reads for one entry: the host side against the agent's.
pub fn render(host: Option<&[u8]>, agent: Option<&[u8]>, truncated: bool) -> String {
    let size = |side: Option<&[u8]>| side.map_or(0, <[u8]>::len);
    if host.is_some_and(binary) || agent.is_some_and(binary) {
        return format!(
            "binary content: {} bytes on the host, {} bytes from the agent\n",
            size(host),
            size(agent)
        );
    }
    let text = |side: Option<&[u8]>| String::from_utf8_lossy(side.unwrap_or_default()).into_owned();
    let mut out = String::from("--- host\n+++ agent\n");
    match unified(&text(host), &text(agent), 3) {
        Some(body) if body.is_empty() => out.push_str("(no change in the text)\n"),
        Some(body) => out.push_str(&body),
        None => out.push_str("too many lines to compare one by one\n"),
    }
    if truncated {
        out.push_str("(only the first MiB of each side was read)\n");
    }
    out
}

#[cfg(test)]
mod tests;
