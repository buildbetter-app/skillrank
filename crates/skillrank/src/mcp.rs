//! `skillrank mcp` — a Model Context Protocol stdio server. Once registered
//! (see `skillrank setup`), the agent gets first-class tools — skill_search,
//! skill_recommend, skill_show, skill_install, skill_list — so "find me a skill
//! for playwright" just works, in the agent's own tool vocabulary.
//!
//! Transport: newline-delimited JSON-RPC 2.0 over stdio. Protocol JSON goes to
//! stdout ONLY; everything else to stderr.

use crate::flags::Flags;
use serde_json::{json, Value};
use skillrank_core as core;
use std::io::{BufRead, Write};

/// How long an idle stdio server waits before exiting on its own.
///
/// MCP clients routinely abandon a stdio server without closing its stdin, so
/// the process blocks on read forever and leaks (observed in the wild: dozens
/// of orphaned `skillrank mcp` processes, one alive for 8+ hours). Any incoming
/// message — including `ping` — resets the timer, so genuinely live sessions
/// stay up. Tune with `SKILLRANK_MCP_IDLE_SECS`; `0` disables the timeout.
const DEFAULT_MCP_IDLE_SECS: u64 = 7200;

fn idle_timeout() -> Option<std::time::Duration> {
    let secs = std::env::var("SKILLRANK_MCP_IDLE_SECS")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .unwrap_or(DEFAULT_MCP_IDLE_SECS);
    (secs > 0).then(|| std::time::Duration::from_secs(secs))
}

pub fn run(args: &[String]) -> i32 {
    let f = Flags::parse(args);
    let override_url = f.value("api-base-url");
    let client = core::Client::new(if override_url.is_empty() {
        None
    } else {
        Some(override_url)
    });
    let server = McpServer { client };

    // Read stdin on its own thread so the main loop can apply an idle timeout.
    // Dropping the sender on EOF/read-error signals a clean shutdown.
    let (tx, rx) = std::sync::mpsc::channel::<String>();
    std::thread::spawn(move || {
        let stdin = std::io::stdin();
        for line in stdin.lock().lines() {
            let Ok(line) = line else { break };
            if tx.send(line).is_err() {
                break;
            }
        }
    });

    let idle = idle_timeout();
    let stdout = std::io::stdout();
    let mut out = stdout.lock();
    loop {
        let line = match idle {
            Some(d) => match rx.recv_timeout(d) {
                Ok(line) => line,
                Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                    eprintln!(
                        "skillrank mcp: no requests for {}s; exiting so the process does not leak",
                        d.as_secs()
                    );
                    return 0;
                }
                Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => return 0,
            },
            None => match rx.recv() {
                Ok(line) => line,
                Err(_) => return 0,
            },
        };
        if line.trim().is_empty() {
            continue;
        }
        server.handle_line(&line, &mut out);
    }
}

pub struct McpServer {
    pub client: core::Client,
}

impl McpServer {
    pub fn handle_line(&self, line: &str, out: &mut impl Write) {
        let Ok(req): Result<Value, _> = serde_json::from_str(line) else {
            return; // ignore unparseable input
        };
        let id = req.get("id").cloned();
        let is_notification = matches!(id, None | Some(Value::Null));
        let method = req.get("method").and_then(|m| m.as_str()).unwrap_or("");
        let params = req.get("params").cloned().unwrap_or(Value::Null);

        match method {
            "initialize" => self.reply(out, id, self.initialize_result(&params)),
            "notifications/initialized" | "initialized" => {}
            "ping" => self.reply(out, id, json!({})),
            "tools/list" => self.reply(out, id, json!({ "tools": tool_definitions() })),
            "tools/call" => self.reply(out, id, self.call_tool(&params)),
            _ => {
                if !is_notification {
                    self.reply_error(out, id, -32601, &format!("method not found: {method}"));
                }
            }
        }
    }

    fn initialize_result(&self, params: &Value) -> Value {
        let protocol_version = params
            .get("protocolVersion")
            .and_then(|v| v.as_str())
            .filter(|s| !s.trim().is_empty())
            .unwrap_or("2025-06-18");
        json!({
            "protocolVersion": protocol_version,
            "capabilities": { "tools": {} },
            "serverInfo": { "name": "skillrank", "version": env!("CARGO_PKG_VERSION") },
            // Says when to reach for skillrank, not just what it can do. A
            // capability blurb only matches a user who already asked for
            // skills; the situations below are ones the agent can observe
            // about itself, which is the only way this ever fires unprompted.
            "instructions": "skillrank finds, installs, and evaluates agent skills. Reach for it before starting work with a framework, library, or tool you have no established approach for, and after a second failed attempt at the same problem with no new information: skill_search with the specific problem, or skill_recommend for a repo whose stack is unfamiliar, checks whether an existing skill already encodes the approach before you keep improvising. Also use it whenever the user asks to find, choose, install, evaluate, or compare skills. Do NOT reach for it after a single failed command, when the next step is already clear, when the user has stated the approach, or more than once per session. skill_show inspects a candidate. skill_install writes third-party content into the user's repo, so if you got here on your own initiative rather than because the user asked, suggest the skill in one sentence and wait for an explicit yes before installing — whatever the scan tier says."
        })
    }

    fn reply(&self, out: &mut impl Write, id: Option<Value>, result: Value) {
        let Some(id) = id else { return }; // notification: no reply
        if id.is_null() {
            return;
        }
        let resp = json!({ "jsonrpc": "2.0", "id": id, "result": result });
        let _ = writeln!(out, "{resp}");
        let _ = out.flush();
    }

    fn reply_error(&self, out: &mut impl Write, id: Option<Value>, code: i64, message: &str) {
        let id = id.unwrap_or(Value::Null);
        let resp =
            json!({ "jsonrpc": "2.0", "id": id, "error": { "code": code, "message": message } });
        let _ = writeln!(out, "{resp}");
        let _ = out.flush();
    }

    fn call_tool(&self, params: &Value) -> Value {
        let name = params.get("name").and_then(|v| v.as_str()).unwrap_or("");
        let args = params.get("arguments").cloned().unwrap_or(Value::Null);
        match name {
            "skill_search" => self.tool_search(&args),
            "skill_show" => self.tool_show(&args),
            "skill_recommend" => self.tool_recommend(&args),
            "skill_install" => self.tool_install(&args),
            "skill_list" => self.tool_list(&args),
            other => tool_text(&format!("unknown tool: {other}"), true),
        }
    }

    fn tool_search(&self, args: &Value) -> Value {
        let query = str_arg(args, "query");
        let limit = clamp_limit(args.get("limit").and_then(|v| v.as_u64()), 15, 50);
        let resp = match self.client.search(&core::SearchOptions {
            query: query.clone(),
            stack: str_arg(args, "stack"),
            agent: str_arg(args, "agent"),
            category: str_arg(args, "category"),
            scan_tier: str_arg(args, "scan_tier"),
            sort: str_arg(args, "sort"),
            limit,
            ..Default::default()
        }) {
            Ok(r) => r,
            Err(e) => return tool_text(&format!("search failed: {e}"), true),
        };
        tool_text(&format_search_results(&query, &resp.items), false)
    }

    fn tool_show(&self, args: &Value) -> Value {
        let slug = str_arg(args, "slug");
        if slug.trim().is_empty() {
            return tool_text("slug is required", true);
        }
        let format = str_arg(args, "format");
        match self.client.show(&slug) {
            Ok(detail) if format.eq_ignore_ascii_case("summary") => {
                tool_text(&format_skill_summary(&detail), false)
            }
            Ok(detail) => tool_text(
                &serde_json::to_string_pretty(&detail).unwrap_or_default(),
                false,
            ),
            Err(e) => tool_text(&format!("show failed: {e}"), true),
        }
    }

    fn tool_recommend(&self, args: &Value) -> Value {
        let repo_root = core::repo_root(&str_arg(args, "cwd"));
        let detected = core::detect_stack(&repo_root);
        if detected.stacks.is_empty() {
            return tool_text(
                "Could not detect a stack in this repo. Use skill_search with a query instead.",
                false,
            );
        }
        let limit = clamp_limit(args.get("limit").and_then(|v| v.as_u64()), 5, 20);
        let mut items = Vec::new();
        let mut seen = std::collections::HashSet::new();
        for stack in &detected.stacks {
            // Keyword search matches skill names, descriptions, and tags; the
            // registry's `stack` tag filter alone is sparse.
            if let Ok(resp) = self.client.search(&core::SearchOptions {
                query: stack.clone(),
                sort: "signals".into(),
                limit,
                ..Default::default()
            }) {
                for item in resp.items {
                    if seen.insert(item.slug.clone()) {
                        items.push(item);
                    }
                }
            }
        }
        tool_text(&format_recommend_results(&detected.stacks, &items), false)
    }

    fn tool_install(&self, args: &Value) -> Value {
        let reference = str_arg(args, "ref");
        if reference.trim().is_empty() {
            return tool_text("ref (skill slug) is required", true);
        }
        let repo_root = core::repo_root(&str_arg(args, "cwd"));
        let resolved = match self.client.resolve(&reference) {
            Ok(r) => r,
            Err(e) => return tool_text(&format!("resolve failed: {e}"), true),
        };
        let yes = args.get("yes").and_then(|v| v.as_bool()).unwrap_or(false);
        if !core::safe_scan_tier(resolved.scan_tier) && !yes {
            return tool_text(
                &format!(
                    "{} has scan tier {:?} (not verified safe). Ask the user to confirm, then call skill_install again with yes=true.",
                    resolved.slug, resolved.scan_tier
                ),
                true,
            );
        }
        match self.client.install(&core::InstallOptions {
            reference,
            repo_root,
            surface_override: str_arg(args, "surface"),
            prefix: true,
            now_rfc3339: None,
        }) {
            Ok(result) if result.already_exact => tool_text(
                &format!(
                    "{} is already installed at {} (up to date).",
                    result.slug, result.skill_path
                ),
                false,
            ),
            Ok(result) => tool_text(
                &format!(
                    "Installed {} → {} (scan: {}). It is now available to the agent in this repo automatically.",
                    result.slug, result.skill_path, result.scan_tier
                ),
                false,
            ),
            Err(e) => tool_text(&format!("install failed: {e}"), true),
        }
    }

    fn tool_list(&self, args: &Value) -> Value {
        let repo_root = core::repo_root(&str_arg(args, "cwd"));
        match core::list_installed(&repo_root) {
            Ok(rows) if rows.is_empty() => {
                tool_text("No registry-installed skills in this repo.", false)
            }
            Ok(rows) => tool_text(&format_installed_list(&rows), false),
            Err(e) => tool_text(&format!("list failed: {e}"), true),
        }
    }
}

fn str_arg(args: &Value, key: &str) -> String {
    args.get(key)
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string()
}

fn clamp_limit(raw: Option<u64>, default: u32, max: u32) -> u32 {
    raw.map(|v| (v as u32).clamp(1, max)).unwrap_or(default)
}

fn format_skill_line(item: &core::SkillSummary) -> String {
    let mut line = format!("- {} (scan: {}", item.slug, item.scan_tier);
    if let Some(avg) = item.rating_average {
        line.push_str(&format!(", {avg:.1}★/{}", item.rating_count));
    }
    if !item.license_spdx.is_empty() {
        line.push_str(&format!(", {}", item.license_spdx));
    }
    line.push(')');
    if !item.stacks.is_empty() {
        line.push_str(&format!(" [{}]", item.stacks.join(",")));
    }
    if !item.summary.is_empty() {
        line.push_str(&format!(" — {}", item.summary));
    }
    line
}

fn format_search_results(query: &str, items: &[core::SkillSummary]) -> String {
    if items.is_empty() {
        return format!("No skills matched \"{query}\".");
    }
    let mut b = format!("{} skill(s) for \"{query}\":\n", items.len());
    for item in items {
        b.push_str(&format_skill_line(item));
        b.push('\n');
    }
    b.push_str(
        "\nInspect evals with skill_show (slug, format=\"summary\") or install with skill_install (ref = the slug).",
    );
    b
}

fn format_recommend_results(stacks: &[String], items: &[core::SkillSummary]) -> String {
    let mut b = format!("Detected stack: {}\n", stacks.join(", "));
    if items.is_empty() {
        b.push_str("No matching skills in the registry yet.\n");
        return b;
    }
    for item in items {
        b.push_str(&format_skill_line(item));
        b.push('\n');
    }
    b.push_str(
        "\nInspect evals with skill_show (slug, format=\"summary\") or install with skill_install (ref = the slug).",
    );
    b
}

fn format_skill_summary(detail: &core::SkillDetail) -> String {
    let s = &detail.summary;
    let mut b = format!("{}\n", s.slug);
    if !s.summary.is_empty() {
        b.push_str(&format!("  {}\n", s.summary));
    }
    b.push_str(&format!("  scan: {}\n", s.scan_tier));
    if !s.license_spdx.is_empty() {
        b.push_str(&format!("  license: {}\n", s.license_spdx));
    }
    if !s.stacks.is_empty() {
        b.push_str(&format!("  stacks: {}\n", s.stacks.join(", ")));
    }
    if !s.source_url.is_empty() {
        b.push_str(&format!("  source: {}\n", s.source_url));
    }
    if detail.eval_cells.is_empty() {
        b.push_str(&format!(
            "  evals: none yet — run `skillrank eval {} --suite debug-basics --trials 3` to measure before/after impact.\n",
            s.slug
        ));
    } else {
        b.push_str("  evals (before/after deltas):\n");
        for cell in &detail.eval_cells {
            let lift = cell
                .success_lift_pct
                .map(|v| format!("{v:+.1}%"))
                .unwrap_or_else(|| "—".into());
            let tokens = cell
                .net_token_delta_pct
                .map(|v| format!("{v:+.1}%"))
                .unwrap_or_else(|| "—".into());
            b.push_str(&format!(
                "    - [{:?}] {}/{} on {}: lift {lift}, tokens {tokens} (n={} accts, {} trials)\n",
                cell.tier, cell.agent, cell.model, cell.suite, cell.n_accounts, cell.n_trials
            ));
        }
    }
    b
}

fn format_installed_list(rows: &[core::InstalledSkill]) -> String {
    let mut b = String::new();
    let mut drifted = 0usize;
    for r in rows {
        if r.state != "ok" {
            drifted += 1;
        }
        b.push_str(&format!("- {} [{}] {}\n", r.slug, r.state, r.skill_path));
    }
    if drifted > 0 {
        b.push_str(&format!(
            "\n{drifted} skill(s) show drift; run `skillrank outdated` or `skillrank upgrade` to inspect or update."
        ));
    }
    b
}

fn tool_text(text: &str, is_error: bool) -> Value {
    json!({
        "content": [{ "type": "text", "text": text }],
        "isError": is_error,
    })
}

/// The tools/list payload: the agent's new vocabulary.
pub fn tool_definitions() -> Value {
    json!([
        {
            "name": "skill_search",
            "description": "Search the public skill registry for agent skills. Use before starting work with a framework, library, or tool you have no established approach for, and after the second failed attempt at the same problem with no new information — search the specific problem, once, before continuing to improvise. Also use when the user asks to find a skill for something (e.g. 'find me a skill for playwright'). Do NOT use after a single failed command, when the next step is already clear, or more than once per session.",
            "inputSchema": {
                "type": "object",
                "required": ["query"],
                "properties": {
                    "query": { "type": "string", "description": "What to search for, e.g. 'playwright' or 'react performance'." },
                    "stack": { "type": "string", "description": "Optional stack filter, e.g. nextjs, fastapi, go, playwright." },
                    "agent": { "type": "string", "description": "Optional agent filter, e.g. claude, codex." },
                    "category": { "type": "string", "description": "Optional category filter." },
                    "scan_tier": { "type": "string", "description": "Optional security scan tier filter, e.g. safe." },
                    "sort": { "type": "string", "enum": ["relevance", "signals", "name"], "description": "Sort order (default: relevance)." },
                    "limit": { "type": "integer", "minimum": 1, "maximum": 50, "description": "Max results (default 15, max 50)." }
                }
            }
        },
        {
            "name": "skill_recommend",
            "description": "Recommend skills for the current repository by detecting its stack. Use before starting work in a repo whose stack you have no established approach for, to check whether an existing skill already encodes it. Also use when the user asks 'what skills should I use here'. It runs one registry query per detected stack, so when you already know the specific problem, prefer skill_search with that problem as the query. Do NOT use more than once per session.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cwd": { "type": "string", "description": "Repo directory to inspect (default: current working directory)." },
                    "limit": { "type": "integer", "minimum": 1, "maximum": 20, "description": "Max skills to fetch per detected stack (default 5, max 20)." }
                }
            }
        },
        {
            "name": "skill_show",
            "description": "Show a skill's details, security scan tier, and before/after eval results by trust tier. Use to evaluate whether a skill is worth installing or to get a ready-to-run eval command when unmeasured.",
            "inputSchema": {
                "type": "object",
                "required": ["slug"],
                "properties": {
                    "slug": { "type": "string", "description": "The skill slug, e.g. owner/skill." },
                    "format": { "type": "string", "enum": ["json", "summary"], "description": "Output format: 'json' (default, full payload) or 'summary' (compact card with eval deltas and eval command hint)." }
                }
            }
        },
        {
            "name": "skill_install",
            "description": "Install a skill into this repository (hash-verified). It becomes available to the agent automatically. This writes third-party content into the user's repo: if you reached this tool on your own initiative rather than because the user asked for a skill, do NOT call it until the user has said yes explicitly in the conversation — that holds whatever the scan tier is. If the scan tier is unsafe the tool refuses as well; re-call with yes=true only after the user agrees.",
            "inputSchema": {
                "type": "object",
                "required": ["ref"],
                "properties": {
                    "ref": { "type": "string", "description": "Skill slug (optionally slug@version)." },
                    "surface": { "type": "string", "description": "Optional skill surface dir, e.g. .claude/skills or .agents/skills." },
                    "cwd": { "type": "string", "description": "Repo directory (default: current working directory)." },
                    "yes": { "type": "boolean", "description": "Confirm install despite an unsafe scan tier." }
                }
            }
        },
        {
            "name": "skill_list",
            "description": "List skills installed in this repo via skillrank, including drift (modified/removed).",
            "inputSchema": {
                "type": "object",
                "properties": { "cwd": { "type": "string", "description": "Repo directory (default: current working directory)." } }
            }
        }
    ])
}

#[cfg(test)]
mod tests {
    use super::*;

    fn server() -> McpServer {
        McpServer {
            client: skillrank_core::Client::new(Some("http://127.0.0.1:1")),
        }
    }

    #[test]
    fn tool_definitions_expose_five_tools() {
        let defs = tool_definitions();
        let names: Vec<&str> = defs
            .as_array()
            .unwrap()
            .iter()
            .map(|t| t["name"].as_str().unwrap())
            .collect();
        for want in [
            "skill_search",
            "skill_recommend",
            "skill_show",
            "skill_install",
            "skill_list",
        ] {
            assert!(names.contains(&want), "missing {want}");
        }
    }

    #[test]
    fn initialize_echoes_protocol_version() {
        let s = server();
        let mut out: Vec<u8> = Vec::new();
        s.handle_line(r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}"#, &mut out);
        let resp: serde_json::Value = serde_json::from_slice(&out).unwrap();
        assert_eq!(resp["result"]["protocolVersion"], "2025-11-25");
        assert_eq!(resp["result"]["serverInfo"]["name"], "skillrank");
    }

    fn description_of(name: &str) -> String {
        tool_definitions()
            .as_array()
            .unwrap()
            .iter()
            .find(|t| t["name"] == name)
            .unwrap_or_else(|| panic!("missing {name}"))["description"]
            .as_str()
            .unwrap()
            .to_string()
    }

    #[test]
    fn discovery_tools_trigger_on_the_agents_own_situation() {
        // The whole reason these tools never fired: "use when the user asks"
        // can only match a user who already knows skillrank exists.
        for name in ["skill_search", "skill_recommend"] {
            let description = description_of(name);
            assert!(
                description.contains("no established approach for"),
                "{name} still has no agent-initiated trigger"
            );
            assert!(
                description.contains("Do NOT"),
                "{name} has no eagerness gate"
            );
            assert!(
                description.contains("once per session"),
                "{name} is missing the per-session gate"
            );
        }
        assert!(description_of("skill_search").contains("second failed attempt"));
        // Retained, because the user-initiated triggers were insufficient, not
        // wrong.
        assert!(description_of("skill_search").contains("the user asks"));
        assert!(description_of("skill_recommend").contains("the user asks"));
    }

    #[test]
    fn install_requires_a_yes_on_an_agent_initiated_path() {
        let description = description_of("skill_install");
        assert!(description.contains("on your own initiative"));
        assert!(description.contains("until the user has said yes"));
        // Stricter than the pre-existing scan-tier rule, and says so.
        assert!(description.contains("whatever the scan tier is"));
    }

    #[test]
    fn initialize_instructions_say_when_to_reach_for_skillrank() {
        let s = server();
        let mut out: Vec<u8> = Vec::new();
        s.handle_line(
            r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}"#,
            &mut out,
        );
        let resp: serde_json::Value = serde_json::from_slice(&out).unwrap();
        let instructions = resp["result"]["instructions"].as_str().unwrap();
        assert!(instructions.contains("no established approach for"));
        assert!(instructions.contains("second failed attempt"));
        assert!(instructions.contains("Do NOT"));
        assert!(instructions.contains("explicit yes before installing"));
    }

    #[test]
    fn notification_produces_no_response() {
        let s = server();
        let mut out: Vec<u8> = Vec::new();
        s.handle_line(
            r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#,
            &mut out,
        );
        assert!(out.is_empty(), "notification must not reply");
    }

    #[test]
    fn tool_schemas_expose_ergonomic_search_recommend_and_show_options() {
        let defs = tool_definitions();
        let find = |name: &str| {
            defs.as_array()
                .unwrap()
                .iter()
                .find(|t| t["name"] == name)
                .unwrap()
                .clone()
        };
        let search = find("skill_search");
        assert_eq!(
            search["inputSchema"]["properties"]["sort"]["enum"][1],
            "signals"
        );
        assert_eq!(search["inputSchema"]["properties"]["limit"]["maximum"], 50);
        assert!(search["inputSchema"]["properties"]
            .get("scan_tier")
            .is_some());

        let recommend = find("skill_recommend");
        assert_eq!(
            recommend["inputSchema"]["properties"]["limit"]["maximum"],
            20
        );

        let show = find("skill_show");
        assert_eq!(
            show["inputSchema"]["properties"]["format"]["enum"][1],
            "summary"
        );
    }

    #[test]
    fn formatters_surface_eval_deltas_hints_and_drift() {
        let item = core::SkillSummary {
            slug: "acme/playwright".into(),
            scan_tier: core::ScanTier::Safe,
            stacks: vec!["playwright".into()],
            rating_average: Some(4.8),
            rating_count: 12,
            license_spdx: "MIT".into(),
            summary: "E2E testing helpers".into(),
            ..Default::default()
        };
        let search_out = format_search_results("playwright", std::slice::from_ref(&item));
        assert!(search_out.contains("4.8★/12"));
        assert!(search_out.contains("MIT"));
        assert!(search_out.contains("skill_show"));

        let rec_out = format_recommend_results(&["playwright".into()], std::slice::from_ref(&item));
        assert!(rec_out.contains("Detected stack: playwright"));
        assert!(rec_out.contains("acme/playwright"));

        let unevaluated = core::SkillDetail {
            summary: item.clone(),
            eval_cells: vec![],
            ..Default::default()
        };
        let uneval_out = format_skill_summary(&unevaluated);
        assert!(uneval_out.contains("skillrank eval acme/playwright --suite debug-basics"));

        let evaluated = core::SkillDetail {
            summary: item,
            eval_cells: vec![core::EvalSummaryCell {
                tier: core::TrustTier::SelfReported,
                agent: "claude".into(),
                agent_version_band: String::new(),
                model: "claude-sonnet-5".into(),
                suite: "debug-basics".into(),
                suite_version: "1".into(),
                n_accounts: 2,
                n_trials: 10,
                success_lift_pct: Some(15.0),
                net_token_delta_pct: Some(-12.5),
                gated: false,
            }],
            ..Default::default()
        };
        let eval_out = format_skill_summary(&evaluated);
        assert!(eval_out.contains("lift +15.0%, tokens -12.5%"));

        let drifted = format_installed_list(&[core::InstalledSkill {
            slug: "acme/playwright".into(),
            skill_path: ".claude/skills/acme__playwright/SKILL.md".into(),
            version: "main".into(),
            state: "modified".into(),
            surface: ".claude/skills".into(),
        }]);
        assert!(drifted.contains("1 skill(s) show drift"));
    }
}
