use serde_json::json;

use super::*;

fn rules(rules: Value) -> Rules {
    Rules::parse(rules.as_array().expect("array")).expect("rules")
}

fn allowed(rules: &Rules, arguments: Value) -> bool {
    matches!(
        rules.check("alpha", "search", &arguments),
        Verdict::Allow(_)
    )
}

fn constrained(constraint: Value) -> Rules {
    rules(json!([{
        "server": "alpha", "tool": "search", "effect": "allow",
        "arguments": {"query": constraint},
    }]))
}

#[test]
fn a_constraint_needs_its_argument() {
    let rules = constrained(json!({"equals": null}));

    assert!(allowed(&rules, json!({"query": null})));
    assert!(!allowed(&rules, json!({})));
    assert!(!allowed(&rules, json!("query")));
}

#[test]
fn equality_and_prefix_compare_the_whole_value() {
    let equal = constrained(json!({"equals": {"a": [1, "b"]}}));
    let prefix = constrained(json!({"prefix": "/workspace/"}));

    assert!(allowed(&equal, json!({"query": {"a": [1, "b"]}})));
    assert!(!allowed(&equal, json!({"query": {"a": [1]}})));
    assert!(allowed(&prefix, json!({"query": "/workspace/a"})));
    assert!(!allowed(&prefix, json!({"query": "/etc/workspace/"})));
    assert!(!allowed(&prefix, json!({"query": 7})));
}

#[test]
fn a_regex_matches_the_whole_string() {
    let rules = constrained(json!({"regex": "https://example\\.com/[a-z]+|ping"}));

    assert!(allowed(
        &rules,
        json!({"query": "https://example.com/docs"})
    ));
    assert!(allowed(&rules, json!({"query": "ping"})));
    assert!(!allowed(
        &rules,
        json!({"query": "https://example.com/docs/../x"})
    ));
    assert!(!allowed(&rules, json!({"query": "xping"})));
    assert!(!allowed(&rules, json!({"query": ["ping"]})));
}

#[test]
fn a_schema_fragment_is_checked() {
    let rules = constrained(json!({"schema": {
        "type": "object",
        "properties": {
            "method": {"enum": ["GET", "HEAD"]},
            "depth": {"type": "integer", "minimum": 1, "maximum": 3},
            "tags": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 4}},
            "name": {"type": ["string", "null"], "pattern": "^a"},
            "mode": {"const": "ro"},
        },
        "required": ["method"],
        "additionalProperties": false,
    }}));
    let passes = |query: Value| allowed(&rules, json!({ "query": query }));

    assert!(passes(json!({"method": "GET"})));
    assert!(passes(json!({
        "method": "HEAD", "depth": 3, "tags": ["a", "abcd"], "name": "alpha", "mode": "ro",
    })));
    assert!(passes(json!({"method": "GET", "name": null})));
    assert!(!passes(json!({})));
    assert!(!passes(json!({"method": "POST"})));
    assert!(!passes(json!({"method": "GET", "depth": 4})));
    assert!(!passes(json!({"method": "GET", "depth": 1.5})));
    assert!(!passes(json!({"method": "GET", "tags": ["abcde"]})));
    assert!(!passes(json!({"method": "GET", "tags": [""]})));
    assert!(!passes(json!({"method": "GET", "name": "beta"})));
    assert!(!passes(json!({"method": "GET", "mode": "rw"})));
    assert!(!passes(json!({"method": "GET", "other": 1})));
    assert!(!passes(json!("GET")));
}

#[test]
fn deny_wins_and_no_rule_denies() {
    let rules = rules(json!([
        {"server": "alpha", "tool": "*", "effect": "allow"},
        {"server": "alpha", "tool": "delete", "effect": "deny"},
        {"server": "beta", "resource": "docs://beta/", "effect": "allow"},
    ]));

    assert_eq!(
        rules.check("alpha", "search", &json!({})),
        Verdict::Allow(0)
    );
    assert_eq!(
        rules.check("alpha", "delete", &json!({})),
        Verdict::Deny {
            rule: Some(1),
            reason: "denied by rule 1".into()
        }
    );
    assert_eq!(
        rules.check("beta", "search", &json!({})),
        Verdict::Deny {
            rule: None,
            reason: NO_RULE.into()
        }
    );
    assert!(rules.could_allow("alpha", "search"));
    assert!(!rules.could_allow("alpha", "delete"));
    assert!(!rules.could_allow("beta", "search"));
    assert!(rules.lists_tools("alpha") && !rules.lists_tools("beta"));
    assert!(rules.lists_resources("beta") && !rules.lists_resources("alpha"));
}

#[test]
fn budgets_fall_through_to_the_next_allow_rule() {
    let rules = rules(json!([
        {"server": "alpha", "tool": "search", "effect": "allow", "max_calls": 2},
        {"server": "alpha", "tool": "*", "effect": "allow", "max_calls_per_minute": 1},
    ]));
    let verdicts: Vec<Verdict> = (0..4)
        .map(|_| rules.check("alpha", "search", &json!({})))
        .collect();

    assert_eq!(
        verdicts[..3],
        [Verdict::Allow(0), Verdict::Allow(0), Verdict::Allow(1)]
    );
    assert_eq!(
        verdicts[3],
        Verdict::Deny {
            rule: Some(0),
            reason: "budget of rule 0 is spent".into()
        }
    );
}

#[test]
fn a_denied_call_spends_no_budget() {
    let rules = rules(json!([
        {"server": "alpha", "tool": "search", "effect": "allow", "max_calls": 1},
        {"server": "alpha", "tool": "search", "effect": "deny",
         "arguments": {"scope": {"equals": "admin"}}},
    ]));

    assert!(!allowed(&rules, json!({"scope": "admin"})));
    assert!(allowed(&rules, json!({"scope": "user"})));
}

#[test]
fn a_prefix_ending_in_a_name_ends_at_a_separator() {
    let rules = rules(json!([
        {"server": "alpha", "resource": "file:///docs", "effect": "allow"},
        {"server": "alpha", "resource": "docs:", "effect": "allow"},
        {"server": "alpha", "resource": "https://www.", "effect": "allow"},
        {"server": "alpha", "resource": "https://example.com", "effect": "allow"},
    ]));

    for uri in [
        "file:///docs",
        "file:///docs/a",
        "file:///docs?x",
        "docs:a",
        "https://www.example.com/",
        "https://example.com:443/a",
    ] {
        assert!(rules.resource("alpha", uri).is_ok(), "{uri}");
    }
    for uri in [
        "file:///docs-private/x",
        "file:///docsx",
        "file:///doc%73/x",
        "https://example.com.evil.example/",
    ] {
        assert_eq!(rules.resource("alpha", uri), Err(None), "{uri}");
    }
}

#[test]
fn resources_follow_allow_and_deny_prefixes() {
    let rules = rules(json!([
        {"server": "alpha", "resource": "docs://", "effect": "allow"},
        {"server": "alpha", "resource": "docs://private/", "effect": "deny"},
    ]));

    assert_eq!(rules.resource("alpha", "docs://guide"), Ok(("docs://", 0)));
    assert_eq!(rules.resource("alpha", "docs://private/key"), Err(Some(1)));
    assert_eq!(rules.resource("alpha", "file://guide"), Err(None));
    assert_eq!(rules.resource("beta", "docs://guide"), Err(None));
}

#[test]
fn a_rule_the_broker_cannot_enforce_fails_the_gate() {
    for rule in [
        json!({"server": "alpha", "effect": "allow"}),
        json!({"server": "alpha", "tool": "a", "resource": "docs://", "effect": "allow"}),
        json!({"server": "alpha", "tool": "a", "effect": "audit"}),
        json!({"server": "alpha", "tool": "a", "effect": "allow", "max_calls": 0}),
        json!({"server": "alpha", "tool": "a", "effect": "allow", "extra": 1}),
        json!({"server": "alpha", "tool": "a", "effect": "allow", "arguments": {"q": {}}}),
        json!({"server": "alpha", "tool": "a", "effect": "allow",
               "arguments": {"q": {"contains": "x"}}}),
        json!({"server": "alpha", "tool": "a", "effect": "allow",
               "arguments": {"q": {"regex": "(?=a)b"}}}),
        json!({"server": "alpha", "tool": "a", "effect": "allow",
               "arguments": {"q": {"schema": {"format": "uri"}}}}),
        json!({"server": "alpha", "tool": "a", "effect": "allow",
               "arguments": {"q": {"schema": {"pattern": "(a"}}}}),
    ] {
        assert!(Rules::parse(std::slice::from_ref(&rule)).is_err(), "{rule}");
    }
}

#[test]
fn a_rule_that_stays_keeps_what_it_spent() {
    let kept = json!({"server": "alpha", "tool": "search", "effect": "allow", "max_calls": 1});
    let fresh = json!({"server": "alpha", "tool": "fetch", "effect": "allow", "max_calls": 1});
    let held = Rules::parse(std::slice::from_ref(&kept)).expect("rules");
    assert_eq!(held.check("alpha", "search", &json!({})), Verdict::Allow(0));

    let next = held.succeed(&[fresh, kept]).expect("rules");

    assert_eq!(next.check("alpha", "fetch", &json!({})), Verdict::Allow(0));
    assert_eq!(
        next.check("alpha", "search", &json!({})),
        Verdict::Deny {
            rule: Some(1),
            reason: "budget of rule 1 is spent".into()
        }
    );
}

#[test]
fn a_dot_segment_after_an_allowed_prefix_never_matches() {
    let prefix = constrained(json!({"prefix": "/workspace/"}));
    let resources = rules(json!([
        {"server": "alpha", "resource": "docs://alpha/", "effect": "allow"},
    ]));

    assert!(!allowed(
        &prefix,
        json!({"query": "/workspace/../etc/passwd"})
    ));
    assert!(!allowed(&prefix, json!({"query": "/workspace/./a"})));
    assert!(!allowed(&prefix, json!({"query": "/workspace/%2e%2E/etc"})));
    assert!(!allowed(
        &prefix,
        json!({"query": "/workspace/%2e%2e%2fetc"})
    ));
    assert!(!allowed(&prefix, json!({"query": "/workspace/..%5cetc"})));
    assert!(!allowed(
        &prefix,
        json!({"query": "/workspace/%252e%252e/etc"})
    ));
    assert!(allowed(&prefix, json!({"query": "/workspace/a?q=%2f"})));
    assert!(allowed(&prefix, json!({"query": "/workspace/a..b/c"})));
    assert_eq!(
        resources.resource("alpha", "docs://alpha/../beta/key"),
        Err(None)
    );
    assert_eq!(
        resources.resource("alpha", "docs://alpha/guide"),
        Ok(("docs://alpha/", 0))
    );
}

#[test]
fn a_standing_grant_needs_an_allow_without_a_budget_and_no_deny() {
    let get = |effect: &str, extra: Value| {
        let mut rule = json!({
            "server": "secrets", "tool": "get", "effect": effect,
            "arguments": {"name": {"equals": "agent-key"}},
        });
        for (key, value) in extra.as_object().expect("object") {
            rule[key] = value.clone();
        }
        rule
    };
    let allow = get("allow", json!({}));
    let any = json!({"server": "secrets", "tool": "*", "effect": "deny"});
    let cases = [
        (json!([allow]), true),
        (json!([]), false),
        (json!([get("deny", json!({}))]), false),
        (json!([allow, get("deny", json!({}))]), false),
        (json!([any, allow]), false),
        (json!([get("allow", json!({"max_calls": 1}))]), false),
        (
            json!([get("allow", json!({"max_calls_per_minute": 9}))]),
            false,
        ),
        (json!([get("allow", json!({"max_calls": 1})), allow]), true),
    ];

    for (document, expected) in cases {
        let rules = rules(document.clone());
        let always = |name: &str| rules.always_allows("secrets", "get", &json!({"name": name}));
        assert_eq!(always("agent-key"), expected, "{document}");
        assert!(!always("other-key"), "{document}");
        assert!(!rules.always_allows("alpha", "get", &json!({"name": "agent-key"})));
    }
}

#[test]
fn a_standing_grant_is_checked_without_charging_a_budget() {
    let rules = rules(json!([{
        "server": "alpha", "tool": "search", "effect": "allow", "max_calls": 1,
    }]));

    for _ in 0..3 {
        assert!(!rules.always_allows("alpha", "search", &json!({})));
    }
    assert!(allowed(&rules, json!({})));
    assert!(!allowed(&rules, json!({})));
}

#[test]
fn a_tool_ending_in_a_star_names_every_tool_it_starts() {
    let rules = rules(json!([
        {"server": "alpha", "tool": "*", "effect": "allow"},
        {"server": "alpha", "tool": "drop_*", "effect": "deny"},
    ]));

    for dropped in ["drop_plan", "drop_"] {
        assert!(matches!(
            rules.check("alpha", dropped, &json!({})),
            Verdict::Deny { .. }
        ));
        assert!(!rules.could_allow("alpha", dropped));
    }
    assert!(matches!(
        rules.check("alpha", "save_plan", &json!({})),
        Verdict::Allow(_)
    ));
    assert!(matches!(
        rules.check("alpha", "drop", &json!({})),
        Verdict::Allow(_)
    ));
}

#[test]
fn a_rule_allowed_once_names_its_grant_and_a_lapsed_one_matches_nothing() {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("clock")
        .as_secs();
    let rules = Rules::parse(&[
        json!({"server": "shell", "tool": "grep", "effect": "allow", "max_calls": 1, "grant": "grant_a"}),
        json!({"server": "shell", "tool": "read_file", "effect": "allow", "grant": "grant_b", "until": now + 600}),
        json!({"server": "shell", "tool": "list_dir", "effect": "allow", "grant": "grant_c", "until": now - 1}),
    ])
    .expect("rules");

    assert_eq!(rules.check("shell", "grep", &json!({})), Verdict::Allow(0));
    assert_eq!(rules.used_grant(0), Some("grant_a"));
    assert!(matches!(
        rules.check("shell", "grep", &json!({})),
        Verdict::Deny { .. }
    ));
    assert_eq!(
        rules.check("shell", "read_file", &json!({})),
        Verdict::Allow(1)
    );
    assert_eq!(rules.used_grant(1), None);
    assert!(!rules.could_allow("shell", "list_dir"));
    assert!(matches!(
        rules.check("shell", "list_dir", &json!({})),
        Verdict::Deny { rule: None, .. }
    ));
}

#[test]
fn a_grant_allowed_once_is_charged_before_the_policys_own_rule() {
    let rules = Rules::parse(&[
        json!({"server": "network", "tool": "http_request", "effect": "allow"}),
        json!({"server": "network", "tool": "http_request", "effect": "allow", "max_calls": 1,
               "grant": "grant_a", "arguments": {"url": {"prefix": "https://example.com"}}}),
    ])
    .expect("rules");
    let call = json!({"url": "https://example.com/", "method": "GET"});

    assert_eq!(
        rules.check("network", "http_request", &call),
        Verdict::Allow(1)
    );
    assert_eq!(
        rules.check("network", "http_request", &call),
        Verdict::Allow(0)
    );
}
