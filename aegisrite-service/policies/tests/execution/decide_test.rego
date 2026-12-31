package aegis.execution_test

import rego.v1

import data.aegis.execution

# Run from the repository root with the policies folder as the only root, so the generated
# cases load as data.tests.matrix.cases:  opa test policies -v --coverage --threshold 100

# --- Generated matrix: every case from policies/tools/generate_matrix.py ---

test_every_generated_case_matches_the_oracle if {
	cases := data.tests.matrix.cases
	count(cases) >= 2304
	failures := [c.name |
		some c in cases
		result := execution.decide with input as c.input
		object.remove(result, {"policy_version"}) != c.expected
	]
	print("failing generated cases:", count(failures), array.slice(failures, 0, 20))
	count(failures) == 0
}

# --- Hand-written cases, one per check ---

base := {
	"schema_version": 1,
	"now": "2026-10-20T09:14:03Z",
	"product": "RITESYNC",
	"environment": "LOCAL_STACK",
	"entity": "STG_O2C_ORDERS",
	"rule": "F01",
	"agent": "planning",
	"tier": "auto",
	"env_mode": "autonomous",
	"action": {"id": "A01", "enabled": true, "entity_count": 1},
	"approval": {"present": false},
	"killswitch": {"on": false, "unreadable": false},
	"agent_pauses": [],
	"holds": [],
	"forced_shadow": [],
	"allow_list": ["A01"],
	"limits": {"per_hour": null, "per_action_entities": null, "windows": [], "freezes": []},
	"counters": {"actions_last_hour": 0},
}

decide_with(changes) := result if {
	result := execution.decide with input as object.union(base, changes)
}

test_valid_decisions_carry_the_policy_version if {
	decide_with({}).policy_version == data.aegis.meta.version
}

test_all_checks_passed_runs if {
	decide_with({}) == {
		"outcome": "RUN", "check": 10, "reason": "all_checks_passed",
		"policy_version": data.aegis.meta.version,
	}
}

test_kill_switch_holds_even_in_shadow if {
	result := decide_with({"env_mode": "shadow", "killswitch": {"on": true, "unreadable": false}})
	result.outcome == "HOLD"
	result.reason == "killswitch"
	not result.would_be
}

test_unreadable_kill_switch_holds if {
	result := decide_with({"killswitch": {"on": true, "unreadable": true}})
	result.check == 1
	result.reason == "killswitch_unreadable"
}

test_pause_for_all_products_holds if {
	decide_with({"agent_pauses": [{"agent": "planning"}]}).reason == "agent_paused"
}

test_pause_for_another_environment_does_not_hold if {
	pauses := [{"agent": "planning", "environment": "STALLION_PROD"}]
	decide_with({"agent_pauses": pauses}).outcome == "RUN"
}

test_pause_for_another_agent_does_not_hold if {
	decide_with({"agent_pauses": [{"agent": "ai"}]}).outcome == "RUN"
}

test_hold_on_the_entity_holds if {
	decide_with({"holds": [{"entity": "STG_O2C_ORDERS"}]}).reason == "security_hold"
}

test_shadow_reports_what_would_have_happened if {
	result := decide_with({"env_mode": "shadow", "tier": "approve"})
	result.outcome == "SHADOW"
	result.would_be == {"outcome": "NEEDS_APPROVAL", "check": 8, "reason": "approval_required"}
}

test_forced_shadow_for_this_product_shadows if {
	forced := [{"agent": "planning", "product": "RITESYNC", "environment": null}]
	decide_with({"forced_shadow": forced}).outcome == "SHADOW"
}

test_disabled_action_needs_approval if {
	action := {"id": "A01", "enabled": false, "entity_count": 1}
	decide_with({"action": action}).reason == "action_not_allowed"
}

test_action_missing_from_allow_list_needs_approval if {
	decide_with({"allow_list": ["A02"]}).check == 5
}

test_hourly_limit_reached_needs_approval if {
	limits := object.union(base.limits, {"per_hour": 3})
	decide_with({"limits": limits, "counters": {"actions_last_hour": 3}}).check == 6
}

test_outside_every_window_needs_approval if {
	limits := object.union(base.limits, {"windows": [{"days": [2], "start": "10:00", "end": "11:00"}]})
	decide_with({"limits": limits}).reason == "limit_or_window"
}

test_inside_a_window_runs if {
	limits := object.union(base.limits, {"windows": [{"days": [2], "start": "09:00", "end": "10:00"}]})
	decide_with({"limits": limits}).outcome == "RUN"
}

test_window_end_is_exclusive if {
	limits := object.union(base.limits, {"windows": [{"days": [2], "start": "09:00", "end": "10:00"}]})
	decide_with({"limits": limits, "now": "2026-10-20T10:00:00Z"}).check == 6
}

test_change_freeze_needs_approval if {
	freezes := [{"start": "2026-10-20T00:00:00Z", "end": "2026-10-21T00:00:00Z"}]
	limits := object.union(base.limits, {"freezes": freezes})
	decide_with({"limits": limits}).check == 6
}

test_supervised_auto_tier_needs_approval if {
	decide_with({"env_mode": "supervised"}).reason == "supervised_auto_tier"
}

test_approve_tier_without_approval_needs_approval if {
	decide_with({"tier": "approve"}).reason == "approval_required"
}

test_approve_tier_with_approval_runs if {
	decide_with({"tier": "approve", "approval": {"present": true}}).outcome == "RUN"
}

# --- An approval releases checks 6, 7 and 8, never check 5 (decision E2) ---

approved := {"approval": {"present": true, "id": "approval-1"}}

test_approval_releases_supervised_auto_tier if {
	decide_with(object.union(approved, {"env_mode": "supervised"})).outcome == "RUN"
}

test_approval_releases_a_limit if {
	limits := object.union(base.limits, {"per_hour": 0})
	decide_with(object.union(approved, {"limits": limits})).outcome == "RUN"
}

test_approval_never_releases_a_disallowed_action if {
	result := decide_with(object.union(approved, {"allow_list": []}))
	result.check == 5
	result.reason == "action_not_allowed"
}

test_kill_switch_holds_an_approved_action if {
	changes := {"env_mode": "supervised", "killswitch": {"on": true, "unreadable": false}}
	decide_with(object.union(approved, changes)).reason == "killswitch"
}

test_human_tier_takes_no_action if {
	decide_with({"tier": "human"}).outcome == "NO_ACTION"
}

test_investigate_tier_takes_no_action if {
	decide_with({"tier": "investigate"}).check == 9
}

# --- Malformed input always holds ---

test_unknown_tier_holds if {
	decide_with({"tier": "manual"}) == {"outcome": "HOLD", "check": 0, "reason": "invalid_input"}
}

test_missing_kill_switch_holds if {
	result := execution.decide with input as object.remove(base, {"killswitch"})
	result.reason == "invalid_input"
}

test_kill_switch_as_text_holds if {
	decide_with({"killswitch": {"on": "false", "unreadable": false}}).reason == "invalid_input"
}

test_unparseable_time_holds if {
	decide_with({"now": "yesterday"}).reason == "invalid_input"
}

test_window_ending_before_it_starts_holds if {
	limits := object.union(base.limits, {"windows": [{"days": [2], "start": "11:00", "end": "10:00"}]})
	decide_with({"limits": limits}).reason == "invalid_input"
}

test_fractional_entity_count_holds if {
	action := {"id": "A01", "enabled": true, "entity_count": 1.5}
	decide_with({"action": action}).reason == "invalid_input"
}

test_no_input_holds if {
	execution.decide == {"outcome": "HOLD", "check": 0, "reason": "invalid_input"}
}
