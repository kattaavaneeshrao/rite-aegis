"""What the database tests start from. Migrations no longer set anything up (0039: an Admin
registers each application and creates its environments), so the suite registers RiteSync itself,
as the proof of concept had it: its three environments, the planning agent's control for it,
its feature flags, and the stand-in AI model linked to the Detect and Diagnose agents (a
kind only the suite knows: conftest adds it). Each statement adds only what is missing, so it is
safe on every run; RESET_SEEDED_STATE in conftest puts the values back before each test.
"""

STAND_IN_ID = "0f6a3c1e-5b7d-4e2a-9c41-8d2f7a6b0e01"
RITESYNC = "(SELECT id FROM products WHERE key = 'RITESYNC')"
EMPTY_LIMITS = '{"per_hour": null, "per_action_entities": null, "windows": [], "freezes": []}'

SEED_STATEMENTS = (
    "INSERT INTO products (id, key, name) "
    "SELECT gen_random_uuid(), 'RITESYNC', 'RiteSync' "
    "WHERE NOT EXISTS (SELECT 1 FROM products WHERE key = 'RITESYNC')",
    *(
        "INSERT INTO environments (id, product_id, key, display_order, mode) "
        f"SELECT gen_random_uuid(), {RITESYNC}, '{key}', {order}, 'shadow' "
        f"WHERE NOT EXISTS (SELECT 1 FROM environments WHERE product_id = {RITESYNC} "
        f"AND key = '{key}')"
        for key, order in (("STALLION_PROD", 1), ("SUMMIT_PROD", 2), ("LOCAL_STACK", 3))
    ),
    "INSERT INTO agent_controls "
    "(id, agent_id, product_id, environment_id, paused, forced_shadow, allow_list, limits, "
    "updated_by) "
    f"SELECT gen_random_uuid(), a.id, {RITESYNC}, NULL, false, false, "
    "ARRAY['A01','A02','A03','A04','A05','A06','A08']::varchar(16)[], "
    f"CAST('{EMPTY_LIMITS}' AS jsonb), 'system:tests' FROM agents a WHERE a.key = 'planning' "
    "AND NOT EXISTS (SELECT 1 FROM agent_controls c WHERE c.agent_id = a.id "
    f"AND c.product_id = {RITESYNC} AND c.environment_id IS NULL)",
    *(
        "INSERT INTO feature_flags (id, flag, product_id, environment_id, enabled, updated_by) "
        f"SELECT gen_random_uuid(), '{flag}', e.product_id, e.id, e.key = 'LOCAL_STACK', "
        f"'system:tests' FROM environments e WHERE e.product_id = {RITESYNC} "
        "AND NOT EXISTS (SELECT 1 FROM feature_flags f WHERE f.environment_id = e.id "
        f"AND f.flag = '{flag}')"
        for flag in ("planning.propose", "planning.execute")
    ),
    "INSERT INTO ai_models (id, name, kind, base_url, model, timeout_seconds, "
    "answer_timeout_seconds, max_input_chars, structured_output, updated_by) "
    f"SELECT CAST('{STAND_IN_ID}' AS uuid), 'Stand-in (stub)', 'Stand-in (stub)', '', 'stub', "
    "20, 40, 24000, 'json_schema', 'system:tests' "
    f"WHERE NOT EXISTS (SELECT 1 FROM ai_models WHERE id = CAST('{STAND_IN_ID}' AS uuid))",
)
