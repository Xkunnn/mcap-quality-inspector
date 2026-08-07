# Security Policy

## Supported versions

The latest `1.x` release receives security fixes. Older development snapshots are unsupported.

## Reporting a vulnerability

Do not disclose a suspected vulnerability in a public issue. Use GitHub's private vulnerability reporting feature on this repository when it is available. If that feature is unavailable, contact the repository owner through a private channel shown on the owner's GitHub profile and include the affected version, reproduction steps, impact, and any suggested mitigation.

Do not include real credentials, private MCAP recordings, personal data, or destructive proof-of-concept payloads. Maintainers will acknowledge a usable report when it is received and coordinate disclosure after a fix is available.

## Security boundary

The Web application is not a storage service. MCAP data is processed by the Agent on the user's computer. The Agent must remain bound to `127.0.0.1`; exposing it on a public interface is unsupported.
