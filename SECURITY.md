# Security policy

Report suspected vulnerabilities privately through [GitHub private vulnerability reporting](https://github.com/atem32/TP-Link-Ontapo-WEB/security/advisories/new). If that form is unavailable, contact the repository owner privately on GitHub. Include the affected release, conditions, impact and a redacted description that helps reproduce the problem on an account and devices you own.

Keep passwords, bot tokens, TP-Link tokens, cookies, camera identifiers, addresses, recordings and database backups out of public issues and screenshots. If a credential was exposed, revoke or rotate it at the issuing service promptly. An edited issue or Git commit may still be accessible in previous revisions or copies.

Security fixes target the latest stable version from 0.5.0 onward. New installations listen on all IPv4 interfaces for trusted LAN use. Restrict the port to intended clients; plain HTTP transmits credentials and session cookies without encryption. For an untrusted network use an HTTPS reverse proxy or bind to loopback and use an SSH tunnel. Use separate system permissions and protected storage for backups.


The administrator password is required by default. Passwordless access is an explicit trusted-LAN option, not an Internet authentication mechanism. Every client able to reach the application or its reverse proxy can obtain an automatic session and use the cameras, media and ordinary settings. The current administrator password is still required for security changes. Keep password protection enabled on any publicly reachable installation, and use the local admin CLI to reset credentials and restore protection if needed. No passwordless mode bypasses Host/Origin or CSRF checks.

Bridge application updates are explicitly requested by an already-authorized browser session. In passwordless mode any reachable network client can therefore trigger an official update/rollback. The root-owned Unix socket broker only performs the fixed repository's verified releases (or an explicitly root-staged trusted archive) and existing installed rollback; it does not accept browser paths, hashes, URLs, uploaded executable files or commands. The web service account cannot write the staged release directory.
