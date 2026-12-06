# Research notes

Cited notes on the specifications, standards and literature this repository is built against: what an expert in each
area knows, the sources that show it, and what it means for the packages here. Read the relevant note before designing
against an external specification, protocol or SDK, and before changing a rule that follows from one. A note is the
project's memory of the outside world; the tests and changelogs are its memory of what it did.

The format every note follows is [STANDARD.md](standard/STANDARD.md).

## The notes

| Note | Covers |
| --- | --- |
| [mcp-auth.md](mcp-auth.md) | MCP authorization and elicitation after 2025-06-18: client registration (CIMD vs DCR), resource indicators and audience checks, protected resource metadata, issuer identification, form vs URL elicitation, multi round-trip requests, tasks; what `ahp-mcp` must or should change |
| [ahp-session-sharing.md](ahp-session-sharing.md) | Watch note: session ownership, sharing and view/drive grants in AHP upstream (none found), principal and read-only hooks, MCP and ACP prior art; compatibility constraints for ahp-py's local grants |
