# Security policy

Report suspected vulnerabilities privately through [GitHub private vulnerability reporting](https://github.com/atem32/TP-Link-Ontapo-WEB/security/advisories/new). If that form is unavailable, contact the repository owner privately on GitHub. Include the affected release, conditions, impact and a redacted description that helps reproduce the problem on an account and devices you own.

Keep passwords, bot tokens, TP-Link tokens, cookies, camera identifiers, addresses, recordings and database backups out of public issues and screenshots. If a credential was exposed, revoke or rotate it at the issuing service promptly. An edited issue or Git commit may still be accessible in previous revisions or copies.

Security fixes target the latest stable version from 0.5.0 onward. New installations listen on all IPv4 interfaces for trusted LAN use. Restrict the port to intended clients; plain HTTP transmits credentials and session cookies without encryption. For an untrusted network use an HTTPS reverse proxy or bind to loopback and use an SSH tunnel. Use separate system permissions and protected storage for backups.
