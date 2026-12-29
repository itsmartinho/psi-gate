# Security Policy

## Reporting a Vulnerability

Please open a GitHub Security Advisory on this repository or report privately via GitHub rather than posting unpatched exploits in public issues.

`psi-gate` executes the command explicitly passed after `--` by the caller; it never runs shell evaluation (`shell=False`) and opens its event log with `O_NOFOLLOW` and `0600` permissions.
