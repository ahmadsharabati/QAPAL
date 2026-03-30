import os
import json
import re
import hashlib
from typing import List, Dict, Optional, Tuple, Any
from pathlib import Path
import subprocess
from datetime import datetime, timezone

from _log import get_logger

log = get_logger("reviewer")

class TokenBudgetManager:
    """
    Dynamically batches tests to fit within an LLM context window.
    Reserves capacity for the prompt overhead and output tokens.
    """
    def __init__(self, context_window: int = 120_000, prompt_overhead: int = 2000):
        self.context_window = context_window
        # Max output we allow the AI to generate (capped at 4096)
        self.output_budget = min(4096, int(context_window * 0.25))
        # Total tokens remaining for inputs
        self.input_budget = context_window - self.output_budget - prompt_overhead
        # Target fill to leave a 15% safety margin
        self.fill_target = int(self.input_budget * 0.85)

    def estimate_tokens(self, text: str) -> int:
        """Rough estimation: 1 token ~= 4 chars."""
        return len(text) // 4
        
    def batch_items(self, items: List[Any], item_to_text_func) -> List[List[Any]]:
        batches = []
        current_batch = []
        current_tokens = 0
        
        for item in items:
            text = item_to_text_func(item)
            tokens = self.estimate_tokens(text)
            
            if tokens > self.fill_target:
                # Hard truncation on massive individual test failure elements
                if isinstance(item, dict) and "error" in item:
                    item["error"] = str(item["error"])[:(self.fill_target * 2)]
                    text = item_to_text_func(item)
                    tokens = self.estimate_tokens(text)
            
            if current_tokens + tokens > self.fill_target and current_batch:
                batches.append(current_batch)
                current_batch = []
                current_tokens = 0
                
            current_batch.append(item)
            current_tokens += tokens
            
        if current_batch:
            batches.append(current_batch)
            
        return batches


class NavGraphValidator:
    """
    Validates staleness of nav graph data relative to a configurable threshold.
    """
    def __init__(self, stale_days_env: str = "QAPAL_NAV_STALE_DAYS"):
        self.stale_days = int(os.getenv(stale_days_env, "7"))
        
    def is_stale(self, last_crawled_iso: str) -> bool:
        if not last_crawled_iso:
            return True
        try:
            # Parse ISO8601 string handle zulu time
            last_crawled_iso = last_crawled_iso.replace("Z", "+00:00")
            last_crawled = datetime.fromisoformat(last_crawled_iso)
            now = datetime.now(timezone.utc)
            delta = now - last_crawled
            return delta.days > self.stale_days
        except Exception:
            return True

    def format_nav_graph(self, nav_graph_entries: List[dict]) -> str:
        # Example formatting incorporating stale markers
        lines = []
        for entry in nav_graph_entries:
            stale_marker = ""
            if self.is_stale(entry.get("last_seen")):
                stale_marker = " [STALE - validate manually]"
            transition = f"- {entry.get('from_url')} → {entry.get('trigger_label')} → {entry.get('to_url')}{stale_marker}"
            lines.append(transition)
        return "\n".join(lines)


class GitCorrelationEngine:
    """
    Optional plugin — cross-references failing test URLs with recent Git commits
    in the TESTED APPLICATION's repo (not QAPAL's own repo).

    Only useful when you own the app under test and have local git access to it.
    Pass --app-repo <path> on the CLI to enable. Off by default.
    Do NOT use with external/third-party sites — their git history is unavailable.
    """
    def __init__(self, app_repo_path: Optional[str] = None):
        self.app_repo_path = app_repo_path
        self.enabled = bool(app_repo_path) and os.path.isdir(app_repo_path)

    def get_recent_commits(self, limit: int = 10) -> List[dict]:
        if not self.enabled:
            return []
            
        try:
            # Get %h (hash), %s (subject), %an (author name)
            res = subprocess.run(
                ["git", "log", f"-{limit}", "--pretty=format:%h|%s|%an", "--name-status"],
                cwd=self.app_repo_path,
                capture_output=True,
                text=True,
                check=True
            )
            commits = []
            blocks = res.stdout.strip().split("\n\n")
            for block in blocks:
                lines = block.split("\n")
                if not lines: continue
                meta = lines[0].split("|")
                if len(meta) < 3: continue
                commit_hash, subject, author = meta[0], meta[1], meta[2]
                files_changed = lines[1:] if len(lines) > 1 else []
                commits.append({
                    "hash": commit_hash,
                    "subject": subject,
                    "author": author,
                    "files": files_changed
                })
            return commits
        except Exception as e:
            log.warning("GitCorrelationEngine failed to read history: %s", e)
            return []

    def format_for_prompt(self, commits: List[dict]) -> str:
        if not commits:
            return ""
        lines = ["\n## App Repository Recent Commits"]
        for c in commits:
            files_snippet = ", ".join(c.get("files", [])[:3])
            if len(c.get("files", [])) > 3:
                files_snippet += f" and {len(c.get('files')) - 3} more"
            lines.append(f"- {c.get('hash')} {c.get('subject')} [{c.get('author')}] (Files: {files_snippet})")
        return "\n".join(lines)


from dataclasses import dataclass

@dataclass
class ConfidenceSignals:
    error_determinism: float = 0.0
    nav_graph: float = 0.0
    semantic_db: float = 0.0
    console_errors: float = 0.0
    cross_test: float = 0.0

    @property
    def total_score(self) -> float:
        return self.error_determinism + self.nav_graph + self.semantic_db + self.console_errors + self.cross_test

class ConfidenceEngine:
    def __init__(self, db):
        self.db = db

    def compute_confidence(self, test_failure: dict, all_failures: List[dict], route: str) -> float:
        signals = ConfidenceSignals()
        error_msg = str(test_failure.get("error", "")).lower()

        # S1: Error Determinism (0.25 max)
        # Hard, specific errors score high; flaky/transient errors score low.
        FLAKY = ("net::err_connection", "target closed", "page crashed", "context was destroyed")
        DETERMINISTIC = ("expected url", "expected.*contain", "got 0", "got empty string",
                         "401", "403", "404", "timeouterror", "element not found",
                         "expected element count", "assertion.*failed")
        if any(p in error_msg for p in FLAKY):
            signals.error_determinism = 0.05
        elif any(re.search(p, error_msg) for p in DETERMINISTIC):
            signals.error_determinism = 0.25
        else:
            signals.error_determinism = 0.12

        # S2: Nav Graph Confirmation (0.20 max)
        # Check if the expected URL in a failing url_contains assertion actually appears
        # in the nav graph with ≥3 observed transitions — confirms the route is real.
        failed_assertions = [a for a in test_failure.get("assertions", []) if a.get("status") == "fail"]
        url_assertion = next(
            (a for a in failed_assertions if a.get("type") in ("url_contains", "url_equals", "url_matches")),
            None
        )
        if url_assertion:
            expected_path = str(url_assertion.get("expected") or url_assertion.get("value") or "")
            if expected_path and self.db:
                try:
                    transitions = self.db.get_nav_graph()
                    confirmed = any(
                        expected_path in str(t.get("to_url", ""))
                        and int(t.get("count", 0)) >= 3
                        for t in transitions
                    )
                    signals.nav_graph = 0.20 if confirmed else 0.05
                except Exception:
                    signals.nav_graph = 0.10
            else:
                signals.nav_graph = 0.10
        else:
            signals.nav_graph = 0.10  # no URL assertion — neutral

        # S3: Semantic DB Match (0.25 max)
        # Cross-reference the failing selector value against _static_elements and
        # _dynamic_elements stored in the semantic context for visited URLs.
        visited_urls = test_failure.get("visited_urls") or ([route] if route != "global" else [])
        if visited_urls and self.db:
            try:
                all_states = self.db.all_states()
                static_els: set = set()
                dynamic_els: set = set()
                for state in all_states:
                    state_url = state.get("url", "")
                    if not any(vu in state_url or state_url in vu for vu in visited_urls):
                        continue
                    ctx = state.get("semantic_context") or {}
                    for s in ctx.get("_static_elements", []):
                        static_els.add(str(s).strip())
                    dyn = ctx.get("_dynamic_elements", {})
                    if isinstance(dyn, dict):
                        dynamic_els.update(str(k).strip() for k in dyn)
                    elif isinstance(dyn, list):
                        dynamic_els.update(str(k).strip() for k in dyn)

                # Find the selector value from the first failing assertion
                failing_sel_value = ""
                for a in failed_assertions:
                    sel = a.get("selector") or {}
                    if isinstance(sel, dict):
                        failing_sel_value = str(sel.get("value", ""))
                    if failing_sel_value:
                        break

                if failing_sel_value and failing_sel_value in static_els:
                    # Asserting a static element — test was definitely wrong to assert it
                    signals.semantic_db = 0.25
                elif failing_sel_value and failing_sel_value in dynamic_els:
                    # Dynamic element missing — app probably broke it
                    signals.semantic_db = 0.20
                elif static_els or dynamic_els:
                    signals.semantic_db = 0.12  # DB has data but no match — partial
                else:
                    signals.semantic_db = 0.08  # No semantic data for these URLs
            except Exception:
                signals.semantic_db = 0.08
        else:
            signals.semantic_db = 0.08

        # S4: Console Error Presence (0.15 max)
        # API errors during the test strongly suggest an app bug.
        passive = test_failure.get("passive_errors", {})
        console_errs = passive.get("console_errors", []) or []
        net_failures = passive.get("network_failures", []) or []
        api_error_patterns = ("401", "403", "404", "500", "502", "503")
        has_api_error = any(
            any(p in str(e) for p in api_error_patterns)
            for e in (console_errs + net_failures)
        )
        if has_api_error:
            signals.console_errors = 0.15
        elif passive.get("js_exceptions"):
            signals.console_errors = 0.08
        else:
            signals.console_errors = 0.10  # no console errors — neutral

        # S5: Cross-Test Correlation (0.15 max)
        # ≥2 tests failing on the same base route = systematic issue, higher confidence.
        from urllib.parse import urlparse as _urlparse
        try:
            base_path = _urlparse(route).path.rstrip("/").split("/")[1] if route != "global" else ""
        except Exception:
            base_path = ""
        if base_path:
            correlated = sum(
                1 for f in all_failures
                if base_path in str(f.get("route", ""))
            )
            signals.cross_test = 0.15 if correlated >= 2 else 0.05
        else:
            signals.cross_test = 0.05

        return signals.total_score

class PlanReviewer:
    """
    Main entry point for post-run failure review.
    """
    def __init__(self, db, ai_client, app_repo: Optional[str] = None):
        self.db = db
        self.ai_client = ai_client
        
        # Load constraints
        self.max_review_passes = int(os.getenv("QAPAL_MAX_REVIEW_PASSES", "3"))
        self.max_backups = int(os.getenv("QAPAL_MAX_BACKUPS", "5"))
        
        self.token_manager = TokenBudgetManager()
        self.nav_validator = NavGraphValidator()
        self.git_engine = GitCorrelationEngine(app_repo_path=app_repo)

    def _resolve_plan_path(self, failure: dict, plan_dir: Optional[str]) -> Optional[Path]:
        """
        Resolve the on-disk path of the plan for a given failure result.
        Priority: (1) plan_path from result, (2) plan_dir + test_id, (3) legacy plans/ dir.
        """
        # Executor embeds plan_path directly in the result since our fix
        if failure.get("plan_path"):
            p = Path(failure["plan_path"])
            if p.exists():
                return p

        test_id = failure.get("test_id", "")
        candidates = []

        if plan_dir:
            candidates += [
                Path(plan_dir) / f"{test_id}.json",
                Path(plan_dir) / f"{test_id}_plan.json",
            ]

        # Legacy fallback
        candidates += [
            Path("plans") / f"{test_id}_plan.json",
            Path("plans") / f"{test_id}.json",
        ]

        for c in candidates:
            if c.exists():
                return c

        return None

    def review_run(self, run_report_path: str, dry_run: bool = False, plan_dir: Optional[str] = None):
        p = Path(run_report_path)
        if not p.exists():
            log.error("Run report not found: %s", run_report_path)
            return

        with open(p, "r") as f:
            report = json.load(f)

        results = report.get("results", [])
        failures = [r for r in results if r.get("status") == "fail"]

        if not failures:
            log.info("No failures to review in %s.", run_report_path)
            return

        if dry_run:
            log.info("[dry-run] Reviewing %d failures — no files will be modified.", len(failures))
        else:
            log.info("Reviewing %d failures from run...", len(failures))

        # Load the original plan JSON for each failure so the AI sees the
        # plan steps/assertions, not the execution result steps/assertions.
        enriched_failures = []
        for f in failures:
            plan_path = self._resolve_plan_path(f, plan_dir)
            enriched = dict(f)
            enriched["_plan_path_resolved"] = str(plan_path) if plan_path else None
            if plan_path:
                try:
                    enriched["_original_plan"] = json.loads(plan_path.read_text())
                except Exception as e:
                    log.warning("Could not load plan for %s: %s", f.get("test_id"), e)
                    enriched["_original_plan"] = None
            else:
                log.warning("Could not find plan file for %s — will use result steps as fallback", f.get("test_id"))
                enriched["_original_plan"] = None
            enriched_failures.append(enriched)

        batches = self.token_manager.batch_items(enriched_failures, lambda x: json.dumps(x))
        conf_engine = ConfidenceEngine(self.db)

        nav_data = self.db.get_nav_graph()
        nav_context = self.nav_validator.format_nav_graph(nav_data)
        commits = self.git_engine.get_recent_commits(limit=10)
        commit_context = self.git_engine.format_for_prompt(commits)

        for batch_i, batch in enumerate(batches):
            log.info("Processing failure batch %d/%d (%d tests)", batch_i + 1, len(batches), len(batch))

            prompt = self._build_reviewer_prompt(batch, nav_context, commit_context)
            system = "You are an expert strict QA AI. Return only the JSON array as requested."

            captured_prompt = prompt  # capture for retry closure

            def retry_func(bad_out: str):
                log.info("Retrying AI call with stripped prompt...")
                stripped = "\nReturn purely the JSON array of decisions for the failures provided. Output nothing else."
                raw2 = self.ai_client.complete(captured_prompt + stripped, system, 4096, 0)
                try:
                    return json.loads(raw2)
                except Exception:
                    match = re.search(r'\[\s*\{.*\}\s*\]', raw2, re.DOTALL)
                    if match:
                        try:
                            return json.loads(match.group(0))
                        except Exception:
                            pass
                return []

            try:
                raw_output = self.ai_client.complete(prompt, system, 4096, 0)
            except Exception as e:
                log.error("AI call failed during review: %s", e)
                continue

            decisions = self._parse_decisions(raw_output, retry_func=retry_func)

            for f in batch:
                test_id = f.get("test_id")
                resolved_path = f.get("_plan_path_resolved")
                dec = next((d for d in decisions if d.get("test_id") == test_id), None)

                if not dec:
                    log.warning("No AI decision returned for test %s", test_id)
                    continue

                route = f.get("route", "global")
                conf_score = conf_engine.compute_confidence(f, failures, route)
                dtype = dec.get("type", "unknown")

                if conf_score < 0.60:
                    log.warning(
                        "  %-30s  score=%.2f  decision=%-15s  → SKIP (confidence too low, human review required)",
                        test_id, conf_score, dtype
                    )
                    continue

                flag = " [FLAG: verify manually]" if 0.60 <= conf_score <= 0.78 else ""
                log.info(
                    "  %-30s  score=%.2f  decision=%-15s%s",
                    test_id, conf_score, dtype, flag
                )

                if dry_run:
                    log.info("    [dry-run] would patch %s → %s", resolved_path or "?", dtype)
                    continue

                if not resolved_path:
                    log.error("    Cannot apply patch — plan file not found for %s", test_id)
                    continue

                self._backup_plan(resolved_path)
                self._apply_patch(resolved_path, dec)
                    # We can load the plan and mark it flagged here if needed
                    # (Implementation in apply_patch can be expanded to write flag)


    def _backup_plan(self, plan_path: str):
        import shutil
        p = Path(plan_path)
        if not p.exists():
            return
            
        backup_dir = p.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        # Use microsecond to avoid collisions in fast tests
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        backup_file = backup_dir / f"{p.stem}_{ts}.json"
        
        # Write backup
        shutil.copy2(p, backup_file)
        
        # Enforce max backups
        backups = sorted(backup_dir.glob(f"{p.stem}_*.json"), key=os.path.getmtime)
        while len(backups) > self.max_backups:
            oldest = backups.pop(0)
            try:
                oldest.unlink()
            except Exception:
                pass

    def _apply_patch(self, plan_path: str, decision: dict):
        p = Path(plan_path)
        if not p.exists():
            log.warning("Plan %s not found for patching", plan_path)
            return
            
        try:
            with open(p, "r") as f:
                plan = json.load(f)
        except Exception as e:
            log.error("Failed to read plan %s: %s", plan_path, e)
            return

        review_count = plan.get("_review_count", 0)
        review_count += 1
        plan["_review_count"] = review_count

        if review_count >= self.max_review_passes:
            log.error("Plan %s reached max review passes (%d), escalating to human review", plan_path, review_count)
            plan["_needs_human_review"] = True
            self._write_atomically(p, plan)
            return

        dtype = decision.get("type")
        
        if dtype == "report_bug":
            plan["_known_bug"] = True
            plan["_bug_severity"] = decision.get("bug_severity", "unknown")
            plan["_bug_title"]    = decision.get("bug_title", decision.get("reason", ""))

            # Write a bug report artifact to plans/bugs/<test_id>_bug.json
            bug_dir = p.parent / "bugs"
            bug_dir.mkdir(parents=True, exist_ok=True)
            bug_artifact = {
                "test_id":            decision.get("test_id"),
                "detected_at":        datetime.now(timezone.utc).isoformat(),
                "plan_path":          str(p),
                "title":              decision.get("bug_title", ""),
                "severity":           decision.get("bug_severity", "unknown"),
                "category":           decision.get("bug_category", "unknown"),
                "description":        decision.get("bug_description", decision.get("reason", "")),
                "reason":             decision.get("reason", ""),
            }
            self._write_atomically(bug_dir / f"{p.stem}_bug.json", bug_artifact)
            log.info("    Bug report → %s", bug_dir / f"{p.stem}_bug.json")

        elif dtype == "skip_run":
            plan["_skip"] = True
            
        elif dtype == "drop":
            # Move out of active plans
            dropped_dir = p.parent / "dropped"
            dropped_dir.mkdir(parents=True, exist_ok=True)
            new_p = dropped_dir / p.name
            os.replace(p, new_p)
            return
            
        elif dtype == "fix_assertion":
            # Replace target assertion
            tgt = decision.get("target_index")
            if tgt is not None and "assertions" in plan and tgt < len(plan["assertions"]):
                plan["assertions"][tgt] = decision.get("new_assertion", {})
                
        elif dtype in ("fix_step", "fix_value", "add_wait"):
            # Target by _step_id instead of array index to prevent cascade mismatches
            tgt_id = decision.get("target_step_id")
            if not tgt_id:
                log.warning("Patch %s is missing target_step_id", dtype)
                return
                
            steps = plan.get("steps", [])
            idx = next((i for i, s in enumerate(steps) if s.get("_step_id") == tgt_id), -1)
            
            if idx == -1:
                log.warning("Step ID %s not found in plan %s", tgt_id, plan_path)
                return
                
            if dtype == "add_wait":
                # Insert a wait pseudo-step after the target
                steps.insert(idx + 1, {"action": "wait", "duration": decision.get("duration", 2000), "reason": "AI injected wait"})
            elif dtype == "fix_step":
                steps[idx] = decision.get("new_step", steps[idx])
                steps[idx]["_step_id"] = tgt_id  # retain original ID to keep it somewhat diffable, or allow new hash
            elif dtype == "fix_value":
                steps[idx]["value"] = decision.get("new_value", steps[idx].get("value"))
                if "new_text" in decision:
                    steps[idx]["text"] = decision["new_text"]

        elif dtype in ("fix_test_data", "fix_data"):
            # Set requires_recrawl or fix the top-level inputs/data if localized
            plan["_requires_recrawl"] = True
            if "new_data" in decision:
                plan["_fixed_data"] = decision["new_data"]
            if dtype == "fix_data":
                plan["_env_sensitive"] = True

        else:
            log.warning("Unknown decision type: %s", dtype)
            return

        # Lock the plan so that standard generator passes don't blindly overwrite AI patches
        plan["_locked"] = True
        self._write_atomically(p, plan)

    def _write_atomically(self, path: Any, data: dict):
        import tempfile
        p = Path(path)
        with tempfile.NamedTemporaryFile(mode='w', dir=p.parent, delete=False) as tmp:
            json.dump(data, tmp, indent=2)
            tmp_name = tmp.name
        os.replace(tmp_name, p)

    def _build_reviewer_prompt(self, test_failures: List[dict], nav_context: str, commits: str) -> str:
        lines = [
            "## QAPAL AI Reviewer",
            "Analyze the following test failures and decide on ONE patch operation per test case.",
            "",
            "### Decision Types",
            "1. fix_assertion   — assertion logic wrong. Provide: target_index, new_assertion.",
            "2. fix_step        — step selector/action wrong. Provide: target_step_id, new_step.",
            "3. fix_value       — fill/select value wrong. Provide: target_step_id, new_value.",
            "4. fix_test_data   — hardcoded test data stale (app is fine). Provide: new_data or set _requires_recrawl=true.",
            "5. add_wait        — async race condition. Provide: target_step_id (step BEFORE failure), duration (ms).",
            "6. drop            — structurally unfix­able (non-idempotent, 404 route). No extra fields.",
            "7. skip_run        — flaky/environmental, try again later. No extra fields.",
            "8. report_bug      — app has a bug, test is CORRECT. Provide: bug_title, bug_severity (critical/major/minor/cosmetic), bug_category, bug_description.",
            "",
            "### Rules",
            "- Output ONE decision per test_id. If uncertain prefer report_bug over drop.",
            "- Never invent selector values not present in the plan's steps.",
            "- For fix_assertion on url_contains: verify the target path appears in the Nav Graph before using it.",
            "- Use add_wait when an element exists but loads asynchronously (SPA re-render).",
            "- Use drop only when the test cannot be made idempotent (e.g. hardcoded registration email).",
        ]

        if nav_context:
            lines += ["", "### Nav Graph", nav_context]
        if commits:
            lines += ["", "### Recent App Commits", commits]

        lines += ["", "### Failing Tests"]

        for f in test_failures:
            test_id = f.get("test_id", "?")
            error = f.get("error", "unknown error")
            console_errs = (f.get("passive_errors") or {}).get("console_errors", [])

            # Use original plan JSON for steps/assertions — not the execution result
            original_plan = f.get("_original_plan") or {}
            plan_steps = original_plan.get("steps") or f.get("steps", [])
            plan_assertions = original_plan.get("assertions") or f.get("assertions", [])

            # Which assertion/step actually failed
            failed_assertion_idx = next(
                (i for i, a in enumerate(f.get("assertions", [])) if a.get("status") == "fail"),
                None
            )
            failed_step_id = next(
                (s.get("_step_id") for s in f.get("steps", []) if s.get("status") == "fail"),
                None
            )

            lines += [
                f"",
                f"--- Test `{test_id}` ---",
                f"Error: {error}",
            ]
            if console_errs:
                lines.append(f"Console errors: {json.dumps(console_errs[:5])}")
            if failed_assertion_idx is not None:
                lines.append(f"Failed assertion index: {failed_assertion_idx}")
            if failed_step_id:
                lines.append(f"Failed step _step_id: {failed_step_id}")
            lines.append("Plan steps (use _step_id for targeting):")
            lines.append(json.dumps(plan_steps, indent=2))
            lines.append("Plan assertions (use index for targeting):")
            lines.append(json.dumps(plan_assertions, indent=2))

        lines += [
            "",
            "### Output Format",
            "Output ONLY a valid JSON array — no prose, no markdown fences.",
            'Example: [{"test_id":"TC1","type":"drop","reason":"Non-idempotent — email already registered"}, '
            '{"test_id":"TC2","type":"add_wait","target_step_id":"a1b2c3d4e5f6","duration":3000,"reason":"Angular async re-render"}]',
        ]

        return "\n".join(lines)

    def _parse_decisions(self, raw_output: str, retry_func=None) -> List[dict]:
        # Mode 1: Clean JSON parse
        try:
            return json.loads(raw_output)
        except json.JSONDecodeError:
            pass
            
        # Mode 2: Regex extraction
        import re
        match = re.search(r'\[\s*\{.*\}\s*\]', raw_output, re.DOTALL)
        if match:
            try:
                # Strip markdown
                clean = re.sub(r'```json\s*', '', match.group(0))
                clean = re.sub(r'```\s*', '', clean)
                return json.loads(clean)
            except json.JSONDecodeError:
                pass
                
        # Mode 3: Retry via LLM if provided
        if retry_func:
            log.warning("AI output was malformed. Entering Mode 3 (Retry).")
            return retry_func(raw_output)
            
        log.error("Failed to parse AI decisions: %s", raw_output[:100])
        return []
