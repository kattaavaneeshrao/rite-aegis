# The decision gate (TRD 6.4): one policy returns exactly one outcome for a proposed action.
# The first matching check decides, and anything unknown or malformed holds (TRD P2).
# In Shadow the result also carries `would_be`: what checks 5-10 would have decided
# (decision D3), so the shadow log can tell "would have run" from "would have asked".
#
# The caller passes live state (kill switch, pauses, holds, counters) in the input, read from
# the database at decision time; only the logic lives here (decision D10).
package aegis.execution

import rego.v1

default decide := {"outcome": "HOLD", "check": 0, "reason": "invalid_input"}

decide := object.union(gate, {"policy_version": data.aegis.meta.version}) if valid_input

# --- Checks 1-4: safety first, then Shadow ---

gate := {"outcome": "HOLD", "check": 1, "reason": killswitch_reason} if {
	input.killswitch.on
} else := {"outcome": "HOLD", "check": 2, "reason": "agent_paused"} if {
	agent_paused
} else := {"outcome": "HOLD", "check": 3, "reason": "security_hold"} if {
	entity_held
} else := {"outcome": "SHADOW", "check": 4, "reason": "shadow", "would_be": tier_path} if {
	shadowed
} else := tier_path

killswitch_reason := "killswitch_unreadable" if {
	input.killswitch.unreadable
} else := "killswitch"

# --- Checks 5-10: what happens to an action that is allowed to be considered ---
#
# A person's approval releases checks 6, 7 and 8, the cases BRD 6.2 says wait for approval
# (decision E2). It never releases check 5: an action that is disabled or not on the agent's
# allow-list doesn't run, whoever approves it.

tier_path := {"outcome": "NEEDS_APPROVAL", "check": 5, "reason": "action_not_allowed"} if {
	not action_allowed
} else := {"outcome": "NEEDS_APPROVAL", "check": 6, "reason": "limit_or_window"} if {
	limit_reached
	not approved
} else := {"outcome": "NEEDS_APPROVAL", "check": 7, "reason": "supervised_auto_tier"} if {
	input.env_mode == "supervised"
	input.tier == "auto"
	not approved
} else := {"outcome": "NEEDS_APPROVAL", "check": 8, "reason": "approval_required"} if {
	input.tier == "approve"
	not approved
} else := {"outcome": "NO_ACTION", "check": 9, "reason": "manual_tier"} if {
	input.tier in {"human", "investigate"}
} else := {"outcome": "RUN", "check": 10, "reason": "all_checks_passed"}

# --- Helpers ---

# A pause or forced-shadow entry applies when it names this agent and its product and
# environment are either unset (meaning all) or this one.
matches_scope(entry) if {
	entry.agent == input.agent
	object.get(entry, "product", null) in {null, input.product}
	object.get(entry, "environment", null) in {null, input.environment}
}

agent_paused if {
	some entry in input.agent_pauses
	matches_scope(entry)
}

entity_held if {
	some hold in input.holds
	hold.entity == input.entity
}

shadowed if input.env_mode == "shadow"

shadowed if {
	some entry in input.forced_shadow
	matches_scope(entry)
}

action_allowed if {
	input.action.enabled == true
	input.action.id in input.allow_list
}

approved if input.approval.present == true

limit_reached if {
	input.limits.per_hour != null
	input.counters.actions_last_hour >= input.limits.per_hour
}

limit_reached if {
	input.limits.per_action_entities != null
	input.action.entity_count > input.limits.per_action_entities
}

limit_reached if {
	count(input.limits.windows) > 0
	not inside_any_window
}

limit_reached if {
	some freeze in input.limits.freezes
	now_ns >= time.parse_rfc3339_ns(freeze.start)
	now_ns < time.parse_rfc3339_ns(freeze.end)
}

now_ns := time.parse_rfc3339_ns(input.now)

iso_weekday := {
	"Monday": 1, "Tuesday": 2, "Wednesday": 3, "Thursday": 4,
	"Friday": 5, "Saturday": 6, "Sunday": 7,
}

# Windows are UTC, start inclusive and end exclusive, compared to the second.
inside_any_window if {
	some window in input.limits.windows
	iso_weekday[time.weekday(now_ns)] in window.days
	[hour, minute, second] := time.clock(now_ns)
	now_seconds := ((hour * 3600) + (minute * 60)) + second
	clock_seconds(window.start) <= now_seconds
	now_seconds < clock_seconds(window.end)
}

clock_seconds(hhmm) := (to_number(parts[0]) * 3600) + (to_number(parts[1]) * 60) if {
	is_string(hhmm)
	regex.match(`^([01][0-9]|2[0-3]):[0-5][0-9]$`, hhmm)
	parts := split(hhmm, ":")
}

# --- Input validation: anything not exactly as the input schema says holds ---

valid_input if {
	input.schema_version == 1
	is_rfc3339(input.now)
	non_empty_string(input.product)
	non_empty_string(input.environment)
	non_empty_string(input.entity)
	non_empty_string(input.rule)
	non_empty_string(input.agent)
	input.tier in {"auto", "approve", "human", "investigate"}
	input.env_mode in {"shadow", "supervised", "autonomous"}
	valid_action
	is_boolean(input.approval.present)
	is_boolean(input.killswitch.on)
	is_boolean(input.killswitch.unreadable)
	valid_scope_list(input.agent_pauses)
	valid_scope_list(input.forced_shadow)
	valid_holds
	valid_allow_list
	valid_limits
	whole_number_at_least(input.counters.actions_last_hour, 0)
}

valid_action if {
	non_empty_string(input.action.id)
	is_boolean(input.action.enabled)
	whole_number_at_least(input.action.entity_count, 1)
}

valid_scope_list(entries) if {
	is_array(entries)
	every entry in entries {
		is_object(entry)
		non_empty_string(entry.agent)
		null_or_string(object.get(entry, "product", null))
		null_or_string(object.get(entry, "environment", null))
	}
}

valid_holds if {
	is_array(input.holds)
	every hold in input.holds {
		is_object(hold)
		non_empty_string(hold.entity)
	}
}

valid_allow_list if {
	is_array(input.allow_list)
	every action_id in input.allow_list {
		is_string(action_id)
	}
}

valid_limits if {
	null_or_whole_number_at_least(input.limits.per_hour, 0)
	null_or_whole_number_at_least(input.limits.per_action_entities, 1)
	is_array(input.limits.windows)
	every window in input.limits.windows {
		valid_window(window)
	}
	is_array(input.limits.freezes)
	every freeze in input.limits.freezes {
		is_object(freeze)
		is_rfc3339(freeze.start)
		is_rfc3339(freeze.end)
	}
}

valid_window(window) if {
	is_object(window)
	is_array(window.days)
	count(window.days) > 0
	every day in window.days {
		whole_number_at_least(day, 1)
		day <= 7
	}
	clock_seconds(window.start) < clock_seconds(window.end)
}

non_empty_string(value) if {
	is_string(value)
	value != ""
}

null_or_string(value) if value == null

null_or_string(value) if is_string(value)

whole_number_at_least(value, minimum) if {
	is_number(value)
	value == floor(value)
	value >= minimum
}

null_or_whole_number_at_least(value, _) if value == null

null_or_whole_number_at_least(value, minimum) if whole_number_at_least(value, minimum)

is_rfc3339(value) if {
	is_string(value)
	_ := time.parse_rfc3339_ns(value)
}
