Reject `settings_dir` values that leave their source artifact in composed OCI
workflows. `conductor validate` now catches literal paths that would cross the
source boundary, without changing the shared `working_dir` behavior.
