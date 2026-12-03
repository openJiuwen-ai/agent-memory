"""Curated standard-case evidence links.

These are manual traceability declarations from the standard's test cases to
executable pytest nodes and conformance vectors. A link only establishes that
the named test was written for that behavior; it is not a compliance verdict.
The effective verdict for an implementation still requires running the test
against that implementation and a CF-04 report.
"""

from __future__ import annotations

CASE_VECTOR_EVIDENCE: dict[str, list[str]] = {
    # Only this case is asserted by the concrete core vector steps.  Other
    # cases whose clause appears in the vector's broad clause list are not
    # silently treated as covered by that clause-level association.
    "T-AZ-06-1": ["core-shared"],
}

# Links that exercise only a helper/state-machine, a narrower subset, or a
# static check of one part of the case.  They must not be counted as direct
# case-level evidence.
CASE_PARTIAL_EVIDENCE: set[str] = {
    "T-PR-19-1",
    "T-AZ-16-1",
    "T-CF-02-2",
}

CASE_TEST_EVIDENCE: dict[str, list[str]] = {
    "T-PR-01-1": [
        "tests/test_standard_cases_extra.py::test_t_pr_01_1_no_business_before_handshake_or_after_session_loss",
    ],
    "T-PR-02-1": [
        "tests/test_sdk_and_https.py::test_sdk_version_negotiation_and_no_common_version",
        "tests/test_client_adapter.py::test_no_common_version_stops_before_business_and_keeps_evidence",
    ],
    "T-PR-04-1": [
        "tests/test_reference_host.py::test_mixed_batch_keeps_item_errors_and_idempotent_replay",
    ],
    "T-PR-05-1": [
        "tests/test_reference_host.py::test_mixed_batch_keeps_item_errors_and_idempotent_replay",
        "tests/test_reference_host.py::test_replay_of_dedupe_write_is_denied_after_write_grant_revoked",
        "tests/test_sdk_and_https.py::test_sdk_unknown_write_retry_stays_on_same_host_and_key",
    ],
    "T-PR-05-2": [
        "tests/test_client_adapter.py::test_h1_committed_lost_response_retries_only_h1_same_key_same_params",
        "tests/test_sdk_and_https.py::test_sdk_unknown_write_retry_stays_on_same_host_and_key",
    ],
    "T-PR-06-1": [
        "tests/test_standard_cases_extra.py::test_t_pr_06_1_unknown_reference_wins_denied_before_conflict_any_order",
    ],
    "T-PR-07-1": [
        "tests/test_standard_cases_extra.py::test_t_pr_07_1_denied_and_unconfirmed_confirmation_never_commit_or_grant",
        "tests/test_standard_cases_extra.py::test_t_ar_06_1_driving_restriction_denies_sensitive_without_ui",
    ],
    "T-PR-08-1": [
        "tests/test_standard_cases_extra.py::test_t_dm_13_1_valid_boundaries_future_revision_and_history",
    ],
    "T-PR-09-1": [
        "tests/test_reference_host.py::test_pagination_snapshot_ttl_skip_and_budget_too_small",
    ],
    "T-PR-09-2": [
        "tests/test_standard_cases_extra.py::test_t_pr_09_2_required_budget_then_cursor_retry_delivers_item",
    ],
    "T-PR-15-1": [
        "tests/test_spec_validate.py::test_valid_examples_and_explicitly_skipped_formats",
        "tests/test_spec_validate.py::test_invalid_json_duplicate_keys_and_rpc_mismatches",
    ],
    "T-PR-17-1": [
        "tests/test_standard_cases_extra.py::test_t_pr_17_1_required_fields_positive_limits_and_defaults",
    ],
    "T-PR-17-2": [
        "tests/test_standard_cases_extra.py::test_t_pr_17_2_sync_max_seconds_is_positive_integer_when_sync",
    ],
    "T-PR-18-1": [
        "tests/test_reference_host.py::test_pagination_snapshot_ttl_skip_and_budget_too_small",
    ],
    "T-PR-18-2": [
        "tests/test_standard_cases_extra.py::test_t_pr_18_2_same_created_at_orders_id_by_utf8_bytes",
    ],
    "T-PR-19-1": [
        "tests/test_standard_cases_extra.py::test_t_pr_19_1_confirmation_lifecycle_retry_timeout_and_revoke",
    ],
    "T-PR-21-1": [
        "tests/test_reference_host.py::test_idempotency_normalizes_time_order_host_fields_and_references",
    ],
    "T-PR-21-2": [
        "tests/test_standard_cases_extra.py::test_t_pr_21_2_normalization_keeps_text_extensions_and_duplicates_distinct",
    ],
    "T-PR-22-1": [
        "tests/test_standard_cases_extra.py::test_t_pr_22_1_existing_key_mismatch_is_top_level_invalid_params",
    ],
    "T-PR-22-2": [
        "tests/test_sdk_and_https.py::test_https_binding_status_order_and_headers",
    ],
    "T-PR-24-1": [
        "tests/test_standard_cases_extra.py::test_t_pr_24_1_snapshot_ignores_new_records_grants_and_edges",
    ],
    "T-PR-24-2": [
        "tests/test_standard_cases_extra.py::test_t_pr_24_2_continuation_skips_revoked_forgotten_and_newly_sensitive",
    ],
    "T-CV-05-1": [
        "tests/test_standard_cases_extra.py::test_t_cv_05_1_and_cv_06_2_extension_isolation_share_inherit_and_clear",
    ],
    "T-CV-06-1": [
        "tests/test_reference_host.py::test_shared_extension_omission_clear_and_ownership",
    ],
    "T-CV-06-2": [
        "tests/test_standard_cases_extra.py::test_t_cv_05_1_and_cv_06_2_extension_isolation_share_inherit_and_clear",
    ],
    "T-BD-05-1": [
        "tests/test_standard_cases_extra.py::test_t_bd_05_1_mcp_and_https_same_subject_same_results",
    ],
    "T-BD-08-1": [
        "tests/test_bindings_d1.py::test_cross_device_proof_channel_and_confirmation_surface",
    ],
    "T-BD-09-1": [
        "tests/test_bindings_d1.py::test_cross_device_proof_channel_and_confirmation_surface",
    ],
    "T-BD-14-1": [
        "tests/test_sdk_and_https.py::test_sdk_https_roundtrip_and_headers",
    ],
    "T-BD-15-1": [
        "tests/test_sdk_and_https.py::test_https_binding_status_order_and_headers",
    ],
    "T-BD-17-1": [
        "tests/test_sdk_and_https.py::test_https_sdk_read_after_revoke_and_item_error_remain_200",
    ],
    "T-BD-18-1": [
        "tests/test_ecosystem_validator.py::test_missing_platform_mapping_is_platform_problem_not_implementation_violation",
    ],
    "T-BD-19-1": [
        "tests/test_bindings_d1.py::test_bd_19_ipc_session_is_bound_to_os_caller_identity",
    ],
    "T-BD-20-1": [
        "tests/test_standard_cases_extra.py::test_t_bd_20_1_confirmation_cannot_create_or_restore_authorization",
    ],
    "T-BD-21-1": [
        "tests/test_ecosystem_validator.py::test_missing_platform_mapping_is_platform_problem_not_implementation_violation",
    ],
    "T-BD-22-1": [
        "tests/test_ecosystem_validator.py::test_exchange_config_without_declared_capability_is_rejected",
    ],
    "T-BD-23-1": [
        "tests/test_ecosystem_validator.py::test_exchange_config_version_mismatch_fails_only_access",
    ],
    "T-CF-08-1": [
        "tests/test_client_adapter.py::test_read_only_adapter_declares_only_read_operations",
        "tests/test_reference_host.py::test_revision_history_conflict_and_derived_deletion_closure",
        "tests/test_standard_cases_extra.py::test_t_cf_08_1_read_only_client_handshake_and_transient_cleanup",
    ],
    "T-CF-09-1": [
        "tests/test_ecosystem_validator.py::test_example_pair_passes_precheck_but_needs_peer_and_report",
        "tests/test_ecosystem_validator.py::test_additional_write_requirement_fails_access_not_implementation",
    ],
    "T-CF-02-2": [
        "tests/test_standard_cases_extra.py::test_t_cf_02_2_unauthorized_cloud_relay_only_handles_ciphertext_and_deletes",
    ],
    "T-DM-02-1": [
        "tests/test_reference_host.py::test_dedupe_is_per_client_and_forged_host_fields_are_ignored",
    ],
    "T-DM-11-1": [
        "tests/test_portability.py::test_import_old_export_does_not_restore_forgotten_memory",
    ],
    "T-DM-11-2": [
        "tests/test_portability.py::test_dm_11_2_imported_tombstone_closes_live_revision_before_readable",
    ],
    "T-DM-13-1": [
        "tests/test_standard_cases_extra.py::test_t_dm_13_1_valid_boundaries_future_revision_and_history",
    ],
    "T-DM-12-1": [
        "tests/test_standard_cases_extra.py::test_t_dm_12_1_unknown_unreadable_and_unowned_targets_are_indistinguishable",
    ],
    "T-DM-14-1": [
        "tests/test_standard_cases_extra.py::test_t_dm_14_1_derived_inherits_sensitive_constraints_and_delete_recurses",
    ],
    "T-DM-15-1": [
        "tests/test_portability.py::test_same_id_different_content_is_reported_not_overwritten",
        "tests/test_portability.py::test_export_import_preserves_id_created_at_and_downgrades_untrusted_provenance",
    ],
    "T-BH-01-1": [
        "tests/test_reference_host.py::test_dedupe_is_per_client_and_forged_host_fields_are_ignored",
    ],
    "T-BH-01-2": [
        "tests/test_reference_host.py::test_dedupe_is_per_client_and_forged_host_fields_are_ignored",
    ],
    "T-BH-03-1": [
        "tests/test_reference_host.py::test_dedupe_is_per_client_and_forged_host_fields_are_ignored",
    ],
    "T-BH-04-1": [
        "tests/test_standard_cases_extra.py::test_t_bh_04_1_unconfirmed_loses_to_user_confirmed_without_history",
    ],
    "T-BH-04-2": [
        "tests/test_standard_cases_extra.py::test_t_bh_04_2_conflict_graph_selects_a_and_c_only",
    ],
    "T-BH-04-3": [
        "tests/test_sync.py::test_t_bh_04_3_confirmed_record_wins_after_sync_but_history_remains",
    ],
    "T-BH-08-1": [
        "tests/test_reference_host.py::test_revision_history_conflict_and_derived_deletion_closure",
    ],
    "T-BH-11-1": [
        "tests/test_sync.py::test_t_bh_11_1_offline_revision_during_tombstone_sync_converges",
    ],
    "T-BH-12-1": [
        "tests/test_sync.py::test_t_bh_12_1_concurrent_revisions_converge_on_both_hosts",
    ],
    "T-BH-12-2": [
        "tests/test_sync.py::test_t_bh_12_2_conflict_edges_converge_after_reordered_duplicate_sync",
    ],
    "T-BH-14-1": [
        "tests/test_reference_host.py::test_revision_history_conflict_and_derived_deletion_closure",
    ],
    "T-BH-15-1": [
        "tests/test_sync.py::test_revocation_wins_across_offline_replicas_before_new_requests",
    ],
    "T-BH-16-1": [
        "tests/test_sync.py::test_t_bh_16_1_missing_cascade_tombstone_fails_completion_audit",
    ],
    "T-BH-17-1": [
        "tests/test_sync.py::test_t_bh_17_1_thirty_second_deadline_uses_real_monotonic_time",
    ],
    "T-AZ-02-1": [
        "tests/test_reference_host.py::test_sensitive_classification_and_separate_authorization",
    ],
    "T-AZ-15-1": [
        "tests/test_standard_cases_extra.py::test_t_az_15_1_cloud_consent_and_client_sensitive_grant_are_separate",
    ],
    "T-AZ-16-1": [
        "tests/test_standard_cases_extra.py::test_t_az_16_1_revoking_cloud_consent_stops_plaintext_access_without_deleting",
    ],
    "T-AZ-09-1": [
        "tests/test_standard_cases_extra.py::test_t_az_09_1_example_client_has_no_no_persist_copy_after_delivery",
    ],
    "T-AZ-20-1": [
        "tests/test_standard_cases_extra.py::test_t_az_20_1_transient_store_scrubs_at_earliest_event_and_does_not_extend",
        "tests/test_standard_cases_extra.py::test_t_az_20_1_example_client_signals_clean_no_persist_copies",
    ],
    "T-AZ-21-1": [
        "tests/test_standard_cases_extra.py::test_t_az_21_1_no_share_approval_scope_is_exact_and_requires_no_retention",
    ],
    "T-AZ-22-1": [
        "tests/test_standard_cases_extra.py::test_t_az_22_1_restricted_marker_audit_fails_or_is_unverified",
    ],
    "T-PR-23-1": [
        "tests/test_standard_cases_extra.py::test_t_pr_23_1_conflict_winner_blocks_current_view_without_leaking",
    ],
    "T-AR-05-1": [
        "tests/test_standard_cases_extra.py::test_t_ar_05_1_account_switch_does_not_recall_previous_account",
    ],
    "T-AR-06-1": [
        "tests/test_standard_cases_extra.py::test_t_ar_06_1_driving_restriction_denies_sensitive_without_ui",
    ],
    "T-AR-07-1": [
        "tests/test_standard_cases_extra.py::test_t_ar_07_1_account_removal_revokes_access_without_deleting_other_device",
    ],
}

__all__ = [
    "CASE_PARTIAL_EVIDENCE",
    "CASE_TEST_EVIDENCE",
    "CASE_VECTOR_EVIDENCE",
]
