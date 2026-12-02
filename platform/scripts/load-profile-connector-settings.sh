#!/usr/bin/env bash
# Shared by the CLI and source-pinned Gateway workflow before rendering.
load_profile_connector_settings() {
  local settings_reader="$1" settings_environment="$2" mode_name
  BG_PRODUCT_PROFILE_ENABLED=$("$settings_reader" "/adp/${settings_environment}/gateway/product-profile-enabled" "false")
  BG_PRODUCT_ONBOARDING_ENABLED=$("$settings_reader" "/adp/${settings_environment}/gateway/product-onboarding-enabled" "false")
  BG_CATALOG_ENABLED=$("$settings_reader" "/adp/${settings_environment}/gateway/catalog-enabled" "false")
  [[ "$BG_PRODUCT_PROFILE_ENABLED" == "true" ]] || BG_PRODUCT_PROFILE_ENABLED="false"
  [[ "$BG_PRODUCT_ONBOARDING_ENABLED" == "true" ]] || BG_PRODUCT_ONBOARDING_ENABLED="false"
  [[ "$BG_CATALOG_ENABLED" == "true" ]] || BG_CATALOG_ENABLED="false"
  FEATURE_DEVLAKE_CONNECTORS_ENABLED=$("$settings_reader" "/adp/${settings_environment}/gateway/feature-devlake-connectors" "false")
  DEVLAKE_COLLECTION_ENABLED=$("$settings_reader" "/adp/${settings_environment}/gateway/devlake-collection-enabled" "false")
  for mode_name in FEATURE_DEVLAKE_CONNECTORS_ENABLED DEVLAKE_COLLECTION_ENABLED; do
    [[ "${!mode_name}" == "true" || "${!mode_name}" == "false" ]] || { echo "Invalid DevLake Gateway mode" >&2; return 1; }
  done
  [[ "$FEATURE_DEVLAKE_CONNECTORS_ENABLED" == "true" || "$DEVLAKE_COLLECTION_ENABLED" == "false" ]] || { echo "Collection requires connectors" >&2; return 1; }
  CONNECTOR_PROFILE_DISCOVERY_URL=""
  CONNECTOR_PROFILE_DISCOVERY_CONSUMER=""
  if [[ "$FEATURE_DEVLAKE_CONNECTORS_ENABLED" == "true" ]]; then
    CONNECTOR_PROFILE_DISCOVERY_URL=$("$settings_reader" "/adp/${settings_environment}/gateway/connector-profile-discovery-url" "")
    CONNECTOR_PROFILE_DISCOVERY_CONSUMER=$("$settings_reader" "/adp/${settings_environment}/gateway/connector-profile-discovery-consumer" "")
    # Collection through registered native bindings does not need the optional
    # profile-discovery service. If selected, its URL and consumer remain a pair.
    [[ -z "$CONNECTOR_PROFILE_DISCOVERY_URL" && -z "$CONNECTOR_PROFILE_DISCOVERY_CONSUMER" ]] && return 0
    [[ "$CONNECTOR_PROFILE_DISCOVERY_URL" =~ ^http://connector-api\.[a-z0-9-]+\.svc\.cluster\.local:8080/v1/profile-discovery$ &&
       "$CONNECTOR_PROFILE_DISCOVERY_CONSUMER" =~ ^[A-Za-z0-9_-]{1,128}$ ]] || { echo "Invalid selected connector profile discovery binding" >&2; return 1; }
  fi
}
