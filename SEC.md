security:
  risk_level: high
  data_access:
    - user_input
    - local_file
    - external_api
  sensitive_data: true
  permission_scope:
    - read
    - write
    - execute
  external_dependency: true
notes:
  - Handles contracts and signer PII such as names and mobile numbers.
  - Live mode can create signing flows and must require explicit confirmation.
  - Secrets must come from environment variables or user-provided runtime arguments and must never be hardcoded.
