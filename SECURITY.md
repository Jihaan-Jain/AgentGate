# Security policy

## Reporting a vulnerability
Please report vulnerabilities privately, through GitHub's "Report a vulnerability" button
(private security advisories) on this repository. Do not open a public issue. Include:
- the affected version or commit;
- steps to reproduce, or a proof of concept;
- the impact as you understand it.

You can expect an acknowledgement within 5 working days and a fix or mitigation plan within
30 days for confirmed issues. We will credit you in the advisory unless you prefer otherwise.

## Supported versions
Only the latest commit on `main` is supported until the first tagged release.

## Scope
In scope:
- bypassing redaction;
- reading traces without the admin key, or from outside `admin.allow_clients`;
- using one gateway key to act as another, or to read another key's runs;
- SSRF past the egress guard;
- budget or rate-limit bypass;
- XSS in the UI;
- leaking secrets into logs.

Out of scope:
- **Free-text PII.** Names and addresses are a documented limitation of regex-based redaction.
- **Deployments that ignore the deployment guide.** For example, demo keys left in place,
  `/admin` exposed to the internet, or several gateway processes sharing one database.
- **Denial of service by a holder of a valid gateway key**, beyond the configured rate limits.

## Hardening checklist
See [docs/DEPLOYING_AT_A_CUSTOMER.md](docs/DEPLOYING_AT_A_CUSTOMER.md), section 2, and the
threat model in [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md).
