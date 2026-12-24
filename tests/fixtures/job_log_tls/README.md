# Public test fixture, not a credential

`server.pem` contains a deliberately public private key for the loopback server in
`tests/test_job_log.py`. Only `ca.pem` signs it, no real trust store contains that CA,
and the CA private key was discarded after signing. Never add this CA to a trust store.

Generated with OpenSSL: a P-256 CA, and a leaf valid for `api.github.com`,
`results-receiver.actions.githubusercontent.com` and `*.blob.core.windows.net`.
To replace them, create a new CA and leaf with the same names, then discard the CA key.
