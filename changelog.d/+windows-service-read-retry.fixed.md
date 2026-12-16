**Windows service file reads**: retry transient `PermissionError` sharing
violations when reading `conductor service` control channel files, state, and
heartbeats on Windows, matching the existing retry on atomic writes, renames,
and unlinks.
