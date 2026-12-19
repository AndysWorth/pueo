"""Tests for tool_registry.py Pydantic schemas and ToolRegistry."""

import pytest
from pydantic import ValidationError

from utils.agent.tool_registry import (
    FixEnrichment,
    build_chat_tool_registry,
    build_ha_tool_registry,
    build_netalertx_tool_registry,
)


class TestFixEnrichment:
    def test_valid_construction(self):
        e = FixEnrichment(
            relevant_config_section="http:\n  server_port: 8123",
            explanation="The http integration port is missing.",
            confidence="high",
            suggested_fix_summary="Add server_port: 8123 under http:",
        )
        assert e.confidence == "high"
        assert e.suggested_fix_summary == "Add server_port: 8123 under http:"

    def test_suggested_fix_summary_optional(self):
        e = FixEnrichment(
            relevant_config_section="homeassistant:",
            explanation="Minimal config detected.",
            confidence="low",
        )
        assert e.suggested_fix_summary is None

    def test_missing_required_field_raises(self):
        with pytest.raises(ValidationError):
            FixEnrichment(
                relevant_config_section="x:",
                confidence="medium",
                # explanation is missing
            )

    def test_invalid_confidence_raises(self):
        with pytest.raises(ValidationError):
            FixEnrichment(
                relevant_config_section="x:",
                explanation="ok",
                confidence="very_high",  # not in Literal
            )

    def test_json_round_trip(self):
        e = FixEnrichment(
            relevant_config_section="logger:\n  default: warning",
            explanation="Logger level is too verbose.",
            confidence="medium",
        )
        serialised = e.model_dump_json()
        restored = FixEnrichment.model_validate_json(serialised)
        assert restored == e


class TestRegistryMembership:
    def test_ha_registry_includes_read_source(self):
        reg = build_ha_tool_registry()
        assert "read_source" in reg

    def test_ha_registry_includes_fetch_ha_docs(self):
        reg = build_ha_tool_registry()
        assert "fetch_ha_docs" in reg

    def test_netalertx_registry_includes_read_source(self):
        reg = build_netalertx_tool_registry()
        assert "read_source" in reg

    def test_ha_registry_includes_investigate_device(self):
        reg = build_ha_tool_registry()
        assert "investigate_device" in reg

    def test_netalertx_registry_includes_investigate_device_and_query_knowledge(self):
        reg = build_netalertx_tool_registry()
        assert "investigate_device" in reg
        assert "query_knowledge" in reg

    def test_chat_registry_includes_fetch_ha_docs(self):
        reg = build_chat_tool_registry()
        assert "fetch_ha_docs" in reg

    def test_chat_registry_includes_nax_action_tools(self):
        reg = build_chat_tool_registry()
        assert "restart_netalertx" in reg
        assert "rewrite_netalertx_conf" in reg

    def test_chat_registry_includes_dashboard_health(self):
        reg = build_chat_tool_registry()
        assert "get_dashboard_entity_health" in reg

    def test_ha_registry_excludes_query_netalertx(self):
        # Sandbox engine executor has no NAX client; the tool would always error.
        reg = build_ha_tool_registry()
        assert "query_netalertx" not in reg

    def test_no_registry_includes_save_runbook(self):
        """save_runbook is removed — distillation is automated, not model-invoked."""
        from utils.agent.tool_registry import build_netalertx_tool_registry

        for reg in (
            build_ha_tool_registry(),
            build_netalertx_tool_registry(),
            build_chat_tool_registry(),
        ):
            assert "save_runbook" not in reg

    def test_all_registries_include_log_reading_tools(self):
        from utils.agent.tool_registry import build_netalertx_tool_registry

        for reg in (
            build_ha_tool_registry(),
            build_netalertx_tool_registry(),
            build_chat_tool_registry(),
        ):
            assert "read_pueo_log" in reg
            assert "search_log" in reg

    def test_config_analysis_registry_membership(self):
        from utils.agent.tool_registry import build_config_analysis_registry

        reg = build_config_analysis_registry()
        for name in (
            "read_file",
            "run_ha_command",
            "query_knowledge",
            "finish_diagnosis",
        ):
            assert name in reg, f"expected {name!r} in config_analysis registry"

    def test_update_analysis_registry_membership(self):
        from utils.agent.tool_registry import build_update_analysis_registry

        reg = build_update_analysis_registry()
        for name in (
            "get_update_release_notes",
            "get_pueo_command_catalog",
            "check_config_against_breaking_change",
            "query_knowledge",
            "finish_update_analysis",
        ):
            assert name in reg, f"expected {name!r} in update_analysis registry"

    def test_ha_registry_includes_get_ha_profile(self):
        reg = build_ha_tool_registry()
        assert "get_ha_profile" in reg

    def test_get_ha_profile_schema_has_field_param(self):
        from utils.agent.tool_registry import GET_HA_PROFILE

        props = GET_HA_PROFILE.parameters.get("properties", {})
        assert "field" in props
        assert props["field"].get("type") == "string"
        assert "enum" in props["field"]

    def test_search_integrations_in_all_registries(self):
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_code_proposal_registry,
            build_ha_tool_registry,
            build_netalertx_tool_registry,
        )

        for registry_fn in (
            build_ha_tool_registry,
            build_netalertx_tool_registry,
            build_chat_tool_registry,
            build_code_proposal_registry,
        ):
            reg = registry_fn()
            assert (
                "search_integrations" in reg
            ), f"search_integrations missing from {registry_fn.__name__}"

    def test_search_integrations_schema_has_query_param(self):
        from utils.agent.tool_registry import SEARCH_INTEGRATIONS

        props = SEARCH_INTEGRATIONS.parameters.get("properties", {})
        assert "query" in props
        assert props["query"].get("type") == "string"
        required = SEARCH_INTEGRATIONS.parameters.get("required", [])
        assert "query" in required

    def test_search_ha_docs_in_all_registries(self):
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_code_proposal_registry,
            build_ha_tool_registry,
            build_netalertx_tool_registry,
        )

        for registry_fn in (
            build_ha_tool_registry,
            build_netalertx_tool_registry,
            build_chat_tool_registry,
            build_code_proposal_registry,
        ):
            reg = registry_fn()
            assert (
                "search_ha_docs" in reg
            ), f"search_ha_docs missing from {registry_fn.__name__}"

    def test_search_ha_docs_schema_has_query_param(self):
        from utils.agent.tool_registry import SEARCH_HA_DOCS

        props = SEARCH_HA_DOCS.parameters.get("properties", {})
        assert "query" in props
        assert props["query"].get("type") == "string"
        required = SEARCH_HA_DOCS.parameters.get("required", [])
        assert "query" in required

    def test_history_logbook_template_in_ha_and_chat_registries(self):
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_ha_tool_registry,
        )

        for registry_fn, label in (
            (build_ha_tool_registry, "ha"),
            (build_chat_tool_registry, "chat"),
        ):
            reg = registry_fn()
            for tool_name in (
                "get_entity_history",
                "get_logbook",
                "render_ha_template",
            ):
                assert tool_name in reg, f"{tool_name!r} missing from {label} registry"

    def test_history_logbook_in_lovelace_registry(self):
        from utils.agent.tool_registry import build_lovelace_investigation_registry

        reg = build_lovelace_investigation_registry()
        assert "get_entity_history" in reg
        assert "get_logbook" in reg

    def test_render_ha_template_not_in_lovelace_registry(self):
        from utils.agent.tool_registry import build_lovelace_investigation_registry

        reg = build_lovelace_investigation_registry()
        assert "render_ha_template" not in reg

    def test_get_entity_history_schema(self):
        from utils.agent.tool_registry import GET_ENTITY_HISTORY

        props = GET_ENTITY_HISTORY.parameters.get("properties", {})
        assert "entity_id" in props
        assert "hours" in props
        required = GET_ENTITY_HISTORY.parameters.get("required", [])
        assert "entity_id" in required
        assert "hours" not in required  # optional

    def test_render_ha_template_schema(self):
        from utils.agent.tool_registry import RENDER_HA_TEMPLATE

        props = RENDER_HA_TEMPLATE.parameters.get("properties", {})
        assert "template" in props
        required = RENDER_HA_TEMPLATE.parameters.get("required", [])
        assert "template" in required

    def test_new_tools_in_mcp_names(self):
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        for tool_name in ("get_entity_history", "get_logbook", "render_ha_template"):
            assert (
                tool_name in _MCP_TOOL_NAMES
            ), f"{tool_name!r} missing from _MCP_TOOL_NAMES"

    def test_get_system_error_log_in_ha_chat_notification_registries(self):
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_ha_tool_registry,
            build_notification_investigation_registry,
        )

        for registry_fn, label in (
            (build_ha_tool_registry, "ha"),
            (build_chat_tool_registry, "chat"),
            (build_notification_investigation_registry, "notification_investigation"),
        ):
            reg = registry_fn()
            assert (
                "get_system_error_log" in reg
            ), f"get_system_error_log missing from {label} registry"

    def test_get_system_error_log_schema(self):
        from utils.agent.tool_registry import GET_SYSTEM_ERROR_LOG

        props = GET_SYSTEM_ERROR_LOG.parameters.get("properties", {})
        assert "level" in props
        assert "limit" in props
        assert "logger_filter" in props
        required = GET_SYSTEM_ERROR_LOG.parameters.get("required", [])
        assert required == []  # all params optional

    def test_get_system_error_log_in_mcp_names(self):
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "get_system_error_log" in _MCP_TOOL_NAMES

    def test_get_area_layout_in_ha_chat_lovelace_registries(self):
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_ha_tool_registry,
            build_lovelace_investigation_registry,
        )

        for registry_fn, label in (
            (build_ha_tool_registry, "ha"),
            (build_chat_tool_registry, "chat"),
            (build_lovelace_investigation_registry, "lovelace_investigation"),
        ):
            reg = registry_fn()
            assert (
                "get_area_layout" in reg
            ), f"get_area_layout missing from {label} registry"

    def test_get_area_layout_schema(self):
        from utils.agent.tool_registry import GET_AREA_LAYOUT

        props = GET_AREA_LAYOUT.parameters.get("properties", {})
        assert "area" in props
        required = GET_AREA_LAYOUT.parameters.get("required", [])
        assert required == []  # area is optional

    def test_get_area_layout_in_mcp_names(self):
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "get_area_layout" in _MCP_TOOL_NAMES

    def test_registry_schema_token_budget(self):
        """Token cost of chat + ha + update-analysis registry schemas must stay within ceilings."""
        import json

        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_ha_tool_registry,
            build_update_analysis_registry,
        )
        from utils.core.context import estimate_tokens

        chat_tokens = estimate_tokens(
            json.dumps(build_chat_tool_registry().get_ollama_tools())
        )
        ha_tokens = estimate_tokens(
            json.dumps(build_ha_tool_registry().get_ollama_tools())
        )
        update_tokens = estimate_tokens(
            json.dumps(build_update_analysis_registry().get_ollama_tools())
        )

        # Ceiling = observed value at test-write time + 25% headroom.
        # chat registry: ~9827 tokens; ha registry: ~8709 tokens; update: ~3686 tokens.
        # Bump these numbers (with the same +25% formula) when you intentionally
        # add new tools, not as a shortcut past a surprise regression.
        CHAT_CEILING = 12_300
        HA_CEILING = 10_900
        UPDATE_CEILING = 4_700
        assert chat_tokens <= CHAT_CEILING, (
            f"Chat registry schema is {chat_tokens} tokens (ceiling {CHAT_CEILING}). "
            "Either the registry grew unexpectedly or the ceiling needs bumping."
        )
        assert ha_tokens <= HA_CEILING, (
            f"HA registry schema is {ha_tokens} tokens (ceiling {HA_CEILING}). "
            "Either the registry grew unexpectedly or the ceiling needs bumping."
        )
        assert update_tokens <= UPDATE_CEILING, (
            f"Update analysis registry schema is {update_tokens} tokens "
            f"(ceiling {UPDATE_CEILING}). "
            "Either the registry grew unexpectedly or the ceiling needs bumping."
        )

    def test_slim_update_registry_has_no_bc_verdicts(self):
        """build_update_analysis_slim_registry omits bc_verdicts from finish_update_analysis."""
        from utils.agent.tool_registry import build_update_analysis_slim_registry

        reg = build_update_analysis_slim_registry()
        tools = reg.get_ollama_tools()
        finish_tool = next(
            t for t in tools if t["function"]["name"] == "finish_update_analysis"
        )
        props = finish_tool["function"]["parameters"]["properties"]
        assert "bc_verdicts" not in props, (
            "bc_verdicts must be absent from slim registry so the model does not "
            "re-derive verdicts that the assessment pass already computed"
        )
        # required fields must still be present
        assert "summary" in props
        assert "highlights" in props
        # Derived from the BC verdicts by code, so not asked of the model (#1223).
        assert "safe_to_update" not in props

    def test_slim_update_registry_token_budget(self):
        """Slim update-analysis registry schema must fit within budget."""
        import json

        from utils.agent.tool_registry import build_update_analysis_slim_registry
        from utils.core.context import estimate_tokens

        slim_tokens = estimate_tokens(
            json.dumps(build_update_analysis_slim_registry().get_ollama_tools())
        )
        SLIM_CEILING = 4_500
        assert slim_tokens <= SLIM_CEILING, (
            f"Slim update analysis registry schema is {slim_tokens} tokens "
            f"(ceiling {SLIM_CEILING})."
        )

    def test_finish_log_investigation_registered_in_ha_not_mcp(self):
        from utils.agent.tool_registry import (
            FINISH_LOG_INVESTIGATION,
            build_chat_tool_registry,
            build_ha_tool_registry,
        )
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "finish_log_investigation" in build_ha_tool_registry()
        assert "finish_log_investigation" not in build_chat_tool_registry()
        assert "finish_log_investigation" not in _MCP_TOOL_NAMES
        params = FINISH_LOG_INVESTIGATION.parameters
        assert params["required"] == [
            "human_explanation",
            "recommended_action",
            "requires_hitl",
        ]
        assert "deviated_from_runbook" in params["properties"]
        assert "prediction" not in params["properties"]

    def test_get_automation_traces_in_ha_chat_registries(self):
        from utils.agent.tool_registry import (
            build_ha_tool_registry,
            build_chat_tool_registry,
        )

        for label, reg in (
            ("ha", build_ha_tool_registry()),
            ("chat", build_chat_tool_registry()),
        ):
            assert (
                "get_automation_traces" in reg
            ), f"get_automation_traces missing from {label} registry"

    def test_get_automation_traces_schema(self):
        from utils.agent.tool_registry import GET_AUTOMATION_TRACES

        props = GET_AUTOMATION_TRACES.parameters.get("properties", {})
        assert "entity_id" in props
        assert "run_id" in props
        required = GET_AUTOMATION_TRACES.parameters.get("required", [])
        assert "entity_id" in required
        assert "run_id" not in required

    def test_get_automation_traces_in_mcp_names(self):
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "get_automation_traces" in _MCP_TOOL_NAMES

    def test_get_integration_diagnostics_in_ha_chat_registries(self):
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_ha_tool_registry,
        )

        for label, reg in (
            ("ha", build_ha_tool_registry()),
            ("chat", build_chat_tool_registry()),
        ):
            assert (
                "get_integration_diagnostics" in reg
            ), f"get_integration_diagnostics missing from {label} registry"

    def test_get_integration_diagnostics_in_mcp_names(self):
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "get_integration_diagnostics" in _MCP_TOOL_NAMES

    def test_get_integration_diagnostics_schema(self):
        from utils.agent.tool_registry import GET_INTEGRATION_DIAGNOSTICS

        props = GET_INTEGRATION_DIAGNOSTICS.parameters.get("properties", {})
        assert "domain_or_entry_id" in props
        required = GET_INTEGRATION_DIAGNOSTICS.parameters.get("required", [])
        assert "domain_or_entry_id" in required

    def test_reload_integration_in_ha_chat_registries(self):
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_ha_tool_registry,
        )

        for label, reg in (
            ("ha", build_ha_tool_registry()),
            ("chat", build_chat_tool_registry()),
        ):
            assert (
                "reload_integration" in reg
            ), f"reload_integration missing from {label} registry"

    def test_reload_integration_not_in_mcp_names(self):
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "reload_integration" not in _MCP_TOOL_NAMES

    def test_reload_integration_schema(self):
        from utils.agent.tool_registry import RELOAD_INTEGRATION

        props = RELOAD_INTEGRATION.parameters.get("properties", {})
        assert "domain_or_entry_id" in props
        assert "reason" in props
        required = RELOAD_INTEGRATION.parameters.get("required", [])
        assert "domain_or_entry_id" in required
        assert "reason" in required

    def test_call_service_in_ha_chat_registries(self):
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_ha_tool_registry,
        )

        for label, reg in (
            ("ha", build_ha_tool_registry()),
            ("chat", build_chat_tool_registry()),
        ):
            assert "call_service" in reg, f"call_service missing from {label} registry"

    def test_call_service_not_in_mcp_names(self):
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "call_service" not in _MCP_TOOL_NAMES

    def test_call_service_schema(self):
        from utils.agent.tool_registry import CALL_SERVICE

        props = CALL_SERVICE.parameters.get("properties", {})
        assert "domain" in props
        assert "service" in props
        assert "reason" in props
        required = CALL_SERVICE.parameters.get("required", [])
        assert "domain" in required
        assert "service" in required
        assert "reason" in required

    def test_get_recent_events_in_ha_and_chat_registries(self):
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_ha_tool_registry,
        )

        for label, reg in (
            ("ha", build_ha_tool_registry()),
            ("chat", build_chat_tool_registry()),
        ):
            assert (
                "get_recent_events" in reg
            ), f"get_recent_events missing from {label} registry"

    def test_get_recent_events_in_mcp_names(self):
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "get_recent_events" in _MCP_TOOL_NAMES

    def test_get_recent_events_schema(self):
        from utils.agent.tool_registry import GET_RECENT_EVENTS

        props = GET_RECENT_EVENTS.parameters.get("properties", {})
        assert "event_type" in props
        assert "entity_id" in props
        assert "limit" in props
        required = GET_RECENT_EVENTS.parameters.get("required", [])
        assert required == []  # all params optional

    def test_get_spook_issues_in_lovelace_registry(self):
        from utils.agent.tool_registry import build_lovelace_investigation_registry

        reg = build_lovelace_investigation_registry()
        assert "get_spook_issues" in reg

    def test_get_spook_issues_in_update_analysis_registry(self):
        from utils.agent.tool_registry import build_update_analysis_registry

        reg = build_update_analysis_registry()
        assert "get_spook_issues" in reg

    def test_get_spook_issues_in_mcp_names(self):
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "get_spook_issues" in _MCP_TOOL_NAMES

    def test_get_spook_issues_not_in_code_proposal_registry(self):
        from utils.agent.tool_registry import build_code_proposal_registry

        reg = build_code_proposal_registry()
        assert "get_spook_issues" not in reg

    def test_get_statistics_in_ha_and_chat_registries(self):
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_ha_tool_registry,
        )

        for registry_fn, label in (
            (build_ha_tool_registry, "ha"),
            (build_chat_tool_registry, "chat"),
        ):
            reg = registry_fn()
            assert (
                "get_statistics" in reg
            ), f"get_statistics missing from {label} registry"

    def test_get_statistics_in_mcp_names(self):
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "get_statistics" in _MCP_TOOL_NAMES

    def test_get_statistics_schema(self):
        from utils.agent.tool_registry import GET_STATISTICS

        props = GET_STATISTICS.parameters.get("properties", {})
        assert "statistic_ids" in props
        assert "start_time" in props
        assert "end_time" in props
        assert "period" in props
        assert "types" in props
        assert "units" in props
        required = GET_STATISTICS.parameters.get("required", [])
        assert "statistic_ids" in required
        assert "start_time" in required
        assert "period" in required
        assert "types" in required
        assert "end_time" not in required  # optional
        assert "units" not in required  # optional

    def test_get_statistics_not_in_code_proposal_registry(self):
        from utils.agent.tool_registry import build_code_proposal_registry

        reg = build_code_proposal_registry()
        assert "get_statistics" not in reg

    def test_propose_automation_in_chat_registry_only(self):
        """propose_automation is in chat registry but not in ha/netalertx/code-proposal."""
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_code_proposal_registry,
            build_ha_tool_registry,
            build_netalertx_tool_registry,
        )

        assert "propose_automation" in build_chat_tool_registry()
        assert "propose_automation" not in build_ha_tool_registry()
        assert "propose_automation" not in build_netalertx_tool_registry()
        assert "propose_automation" not in build_code_proposal_registry()

    def test_propose_automation_schema(self):
        """propose_automation has required alias/description/mode/trigger/action."""
        from utils.agent.tool_registry import PROPOSE_AUTOMATION

        props = PROPOSE_AUTOMATION.parameters.get("properties", {})
        assert "alias" in props
        assert "description" in props
        assert "mode" in props
        assert "trigger" in props
        assert "condition" in props
        assert "action" in props
        required = PROPOSE_AUTOMATION.parameters.get("required", [])
        assert "alias" in required
        assert "description" in required
        assert "mode" in required
        assert "trigger" in required
        assert "action" in required
        assert "condition" not in required

    def test_propose_automation_not_in_mcp(self):
        """propose_automation is never exposed via MCP."""
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "propose_automation" not in _MCP_TOOL_NAMES

    def test_propose_dashboard_edit_in_chat_and_lovelace_registries(self):
        """propose_dashboard_edit is in chat + lovelace registries, not HA/MCP."""
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_ha_tool_registry,
            build_lovelace_investigation_registry,
        )
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "propose_dashboard_edit" in build_chat_tool_registry()
        assert "propose_dashboard_edit" in build_lovelace_investigation_registry()
        assert "propose_dashboard_edit" not in build_ha_tool_registry()
        assert "propose_dashboard_edit" not in _MCP_TOOL_NAMES

    def test_propose_dashboard_edit_schema(self):
        """propose_dashboard_edit has old_entity_id and reason required."""
        from utils.agent.tool_registry import PROPOSE_DASHBOARD_EDIT

        props = PROPOSE_DASHBOARD_EDIT.parameters.get("properties", {})
        assert "old_entity_id" in props
        assert "new_entity_id" in props
        assert "dashboard" in props
        assert "reason" in props
        assert "was_switch_as_x" in props
        required = PROPOSE_DASHBOARD_EDIT.parameters.get("required", [])
        assert "old_entity_id" in required
        assert "reason" in required
        assert "new_entity_id" not in required
        assert "dashboard" not in required

    def test_finish_lovelace_investigation_replacement_entity_id_in_schema(self):
        """finish_lovelace_investigation findings accept optional replacement_entity_id."""
        from utils.agent.tool_registry import FINISH_LOVELACE_INVESTIGATION

        items = FINISH_LOVELACE_INVESTIGATION.parameters["properties"]["findings"][
            "items"
        ]
        assert "replacement_entity_id" in items["properties"]
        assert "replacement_entity_id" not in items["required"]

    def test_run_ha_command_description_covers_allowlist(self):
        """Every allowlisted command (or its base without --raw-json) and the prefix
        rules appear in the RUN_HA_COMMAND description so the model knows they exist."""
        from utils.agent.tool_executor import _HA_COMMAND_ALLOWLIST
        from utils.agent.tool_registry import RUN_HA_COMMAND

        desc = RUN_HA_COMMAND.description
        for cmd in _HA_COMMAND_ALLOWLIST:
            # --raw-json variants are documented as "cmd [--raw-json]" in the description
            base = cmd.replace(" --raw-json", "")
            assert (
                base in desc
            ), f"Allowlisted command {cmd!r} (base: {base!r}) missing from RUN_HA_COMMAND description"
        # Prefix rules: parameterized forms not in the frozenset
        assert "ha apps info" in desc, "Prefix rule 'ha apps info <slug>' missing"
        assert "ha apps stats" in desc, "Prefix rule 'ha apps stats <slug>' missing"
        assert "ha apps restart" in desc, "Prefix rule 'ha apps restart <slug>' missing"
        assert (
            "ha resolution suggestion apply" in desc
        ), "Prefix rule 'ha resolution suggestion apply <uuid>' missing"
        assert (
            "ha resolution issue dismiss" in desc
        ), "Prefix rule 'ha resolution issue dismiss <uuid>' missing"


class TestGetSentinelIssues:
    def test_sentinel_in_ha_registry(self):
        reg = build_ha_tool_registry()
        assert "get_sentinel_issues" in reg

    def test_sentinel_in_chat_registry(self):
        reg = build_chat_tool_registry()
        assert "get_sentinel_issues" in reg

    def test_sentinel_in_lovelace_registry(self):
        from utils.agent.tool_registry import build_lovelace_investigation_registry

        reg = build_lovelace_investigation_registry()
        assert "get_sentinel_issues" in reg

    def test_sentinel_in_update_analysis_registry(self):
        from utils.agent.tool_registry import build_update_analysis_registry

        reg = build_update_analysis_registry()
        assert "get_sentinel_issues" in reg

    def test_sentinel_in_mcp_tool_names(self):
        from utils.mcp.pueo_mcp_server import _MCP_TOOL_NAMES

        assert "get_sentinel_issues" in _MCP_TOOL_NAMES

    def test_sentinel_not_in_netalertx_registry(self):
        reg = build_netalertx_tool_registry()
        assert "get_sentinel_issues" not in reg

    def test_sentinel_schema(self):
        from utils.agent.tool_registry import GET_SENTINEL_ISSUES

        assert GET_SENTINEL_ISSUES.name == "get_sentinel_issues"
        assert GET_SENTINEL_ISSUES.parameters == {
            "type": "object",
            "properties": {},
            "required": [],
        }


class TestSetupRegistry:
    def test_setup_registry_has_finish_setup_plan(self):
        from utils.agent.tool_registry import build_setup_tool_registry

        reg = build_setup_tool_registry()
        assert "finish_setup_plan" in reg

    def test_setup_registry_has_probe_tools(self):
        from utils.agent.tool_registry import build_setup_tool_registry

        reg = build_setup_tool_registry()
        assert "inspect_custom_integration" in reg
        assert "probe_config_flow" in reg
        assert "get_config_entries_all" in reg
        assert "get_ha_profile" in reg
        assert "fetch_url" in reg

    def test_finish_setup_plan_schema(self):
        from utils.agent.tool_registry import FINISH_SETUP_PLAN

        props = FINISH_SETUP_PLAN.parameters.get("properties", {})
        required = FINISH_SETUP_PLAN.parameters.get("required", [])
        assert "domain" in props
        assert "prerequisites_met" in props
        assert "steps" in props
        assert "outcome" in props
        assert "summary" in props
        assert "create_hitl_card" in props
        assert "domain" in required
        assert "prerequisites_met" in required
        assert "steps" in required
        assert "outcome" in required

    def test_finish_setup_plan_outcome_enum(self):
        from utils.agent.tool_registry import FINISH_SETUP_PLAN

        props = FINISH_SETUP_PLAN.parameters["properties"]
        outcome_enum = props["outcome"]["enum"]
        assert "plan_ready" in outcome_enum
        assert "advise_only" in outcome_enum
        assert "blocked" in outcome_enum

    def test_setup_registry_token_budget(self):
        """finish_setup_plan schema must stay under a reasonable per-registry ceiling."""
        import json

        from utils.agent.tool_registry import build_setup_tool_registry
        from utils.core.context import estimate_tokens

        tokens = estimate_tokens(
            json.dumps(build_setup_tool_registry().get_ollama_tools())
        )
        CEILING = 6_000
        assert (
            tokens <= CEILING
        ), f"Setup registry schema is {tokens} tokens (ceiling {CEILING})."

    def test_setup_task_in_valid_tasks(self):
        from utils.core.prompts import _VALID_TASKS

        assert "setup" in _VALID_TASKS

    def test_setup_in_scoped_families(self):
        from utils.agent.tool_executor import ToolExecutor

        assert "setup" in ToolExecutor._SCOPED_FAMILIES

    def test_card_type_integration_setup_defined(self):
        from utils.hitl.card_types import CARD_TYPE_INTEGRATION_SETUP

        assert CARD_TYPE_INTEGRATION_SETUP == "integration_setup"

    def test_load_agent_prompt_setup(self):
        from utils.core.prompts import load_agent_prompt

        prompt = load_agent_prompt("setup", "finish_setup_plan")
        assert "finish_setup_plan" in prompt
        assert "probe_config_flow" in prompt


class TestExportRegisteredTools:
    """Tests for export_registered_tools() — A5 CI artifact."""

    def test_export_produces_valid_json(self, tmp_path):
        import json

        from utils.agent.tool_registry import export_registered_tools

        out = tmp_path / "registered_tools.json"
        export_registered_tools(str(out))
        assert out.exists()
        payload = json.loads(out.read_text())
        assert "registries" in payload
        assert "all_tools" in payload
        assert isinstance(payload["all_tools"], list)
        assert len(payload["all_tools"]) > 0

    def test_export_contains_all_ha_tools(self, tmp_path):
        import json

        from utils.agent.tool_registry import (
            build_ha_tool_registry,
            export_registered_tools,
        )

        out = tmp_path / "registered_tools.json"
        export_registered_tools(str(out))
        payload = json.loads(out.read_text())
        ha_expected = set(build_ha_tool_registry().names())
        all_tools = set(payload["all_tools"])
        missing = ha_expected - all_tools
        assert not missing, f"ha tools missing from all_tools: {missing}"

    def test_export_all_tools_is_sorted_union(self, tmp_path):
        import json

        from utils.agent.tool_registry import export_registered_tools

        out = tmp_path / "registered_tools.json"
        export_registered_tools(str(out))
        payload = json.loads(out.read_text())
        all_in_registries = sorted(
            {t for names in payload["registries"].values() for t in names}
        )
        assert payload["all_tools"] == all_in_registries
