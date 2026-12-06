---
kind: research-note
topic: mcp-auth
title: MCP authorization and elicitation after 2025-06-18, and what ahp-mcp must or should change
reviewed: 2026-12-06
covers-through: 2026-12-06
refs: refs/mcp-auth.yml
---

# MCP authorization and elicitation after 2025-06-18

Scope: every MCP specification revision after 2025-06-18 (2025-11-25 and 2026-07-28, plus the unreleased draft), as it
bears on `ahp-mcp`, a remote MCP server that is its own OAuth 2.1 authorization server and asks its user through MCP
elicitation. The package pins the `mcp` SDK `>=2.2,<3` and its README cites authorization 2025-06-18 and elicitation
2025-11-25. All spec claims below were read from the published pages on 2026-12-06; page titles are as published.

## Summary

- The current revision is 2026-07-28; revisions follow `YYYY-MM-DD`, and clients and servers MAY support several at once. [@mcp2026versioning]
- Client registration changed order: Client ID Metadata Documents (CIMD) are now the recommended mechanism, and Dynamic Client Registration (DCR) is Deprecated but still allowed (a MAY). [@mcp2026changelog; @mcp2026registration]
- Token audience binding is unchanged and mandatory: a server MUST accept only tokens issued for it, and clients MUST send the RFC 8707 `resource` parameter. [@mcp2026security; @campbell2020resource]
- Servers MUST publish RFC 9728 protected resource metadata; the `WWW-Authenticate` `resource_metadata` pointer is one of two allowed discovery routes, not mandatory. [@mcp2026discovery; @jones2025protected; @mcp2025changelog]
- Authorization servers SHOULD now return the RFC 9207 `iss` parameter in authorization responses, and a later revision is expected to make that a MUST. [@mcp2026authorization; @meyer2022issuer]
- Elicitation has two modes. Form mode must not carry secrets; URL mode is the route for sensitive input and third-party authorization, and is not a way to authorize the client to the MCP server. [@mcp2026elicitation]
- 2026-07-28 removes the server-to-client request channel: elicitation now rides in an `input_required` result that the client retries (multi round-trip requests), with `requestState` treated as attacker-controlled. [@mcp2026mrtr; @mcp2026changelog]
- Tasks left the core and became the `io.modelcontextprotocol/tasks` extension, polled with `tasks/get` and fed input with `tasks/update`. [@mcp2026tasks; @mcp2026changelog]
- The draft after 2026-07-28 only moves the CIMD reference to draft-03 so far. [@mcpdraftchangelog]

## Key results

### Revision timeline since 2025-06-18 {#revision-timeline}

2025-11-25 added OIDC Discovery for authorization server discovery, incremental scope consent via `WWW-Authenticate`
(SEP-835), URL mode elicitation (SEP-1036), CIMD as a recommended registration mechanism (SEP-991), enum and default
handling in elicitation schemas, optional `WWW-Authenticate` with a `.well-known` fallback for resource metadata
(SEP-985), and experimental tasks (SEP-1686). [@mcp2025changelog]
2026-07-28 removes protocol sessions and the `initialize` handshake (each request carries version and capabilities in
`_meta`), adds `server/discover`, introduces multi round-trip requests (SEP-2322), moves tasks to an extension
(SEP-2663), and deprecates DCR, Roots, Sampling and Logging. [@mcp2026changelog] The 2025-06-18 baseline made DCR a
SHOULD and required `WWW-Authenticate` on 401. [@mcp2025authorization]

### Client registration: CIMD preferred, DCR deprecated {#client-registration}

Clients choose in order: pre-registered credentials, CIMD if the authorization server sets
`client_id_metadata_document_supported`, DCR if `registration_endpoint` exists, else prompt the user. Authorization
servers and clients SHOULD support CIMD; DCR is a MAY, "deprecated and retained for backwards compatibility", and
stays at least twelve months after 2026-07-28. An authorization server that fetches a URL-shaped `client_id` MUST check
the document's `client_id` equals the URL, MUST validate presented redirect URIs against the document, SHOULD cache per
HTTP headers and SHOULD guard against SSRF; for localhost-only redirects it SHOULD warn and MUST show the redirect host.
[@mcp2026registration; @mcp2026security] The draft pins CIMD to draft-03 (from draft-00). [@mcpdraftchangelog; @ietf2026cimd]
DCR (RFC 7591) clients MUST send an `application_type`, and persisted credentials are keyed by issuer. [@mcp2026changelog; @richer2015dynamic]

### Audience binding and resource indicators {#audience-binding}

Clients MUST send `resource` (the MCP server's canonical URI) on authorization and token requests; the server MUST
validate that a token was issued for it, MUST reject tokens without it in the audience, and MUST NOT pass the client's
token to upstream APIs. Unchanged since 2025-06-18. [@mcp2026authorization; @mcp2026security; @mcp2025authorization; @campbell2020resource]
Invalid or expired tokens MUST get HTTP 401; insufficient scope SHOULD get 403 with `error="insufficient_scope"`, the
needed `scope`, and `resource_metadata`, listing all scopes for the operation in one challenge. [@mcp2026authorization]

### Discovery: RFC 9728 and RFC 8414 {#discovery}

Servers MUST serve protected resource metadata with at least one entry in `authorization_servers`, via either the
`WWW-Authenticate` `resource_metadata` parameter or a well-known URI (path-inserted, e.g.
`/.well-known/oauth-protected-resource/mcp`, or root). The authorization server MUST offer RFC 8414 metadata or OIDC
Discovery; clients try path-inserted forms in a fixed order and reject a document whose `issuer` differs from the URL
used. PKCE support is detected only through `code_challenge_methods_supported`; absent means clients MUST refuse.
[@mcp2026discovery; @mcp2026security; @jones2025protected; @jones2018metadata]

### Issuer identification (RFC 9207) {#issuer-identification}

Authorization servers SHOULD include `iss` in authorization responses, error responses included, and advertise
`authorization_response_iss_parameter_supported: true`; clients MUST compare a present `iss` to the recorded issuer by
exact string match before redeeming the code. The spec says a future revision is expected to raise the server side from
SHOULD to MUST. [@mcp2026authorization; @meyer2022issuer]

### Elicitation: form mode versus URL mode {#elicitation-modes}

Form mode takes a flat schema (string, number, boolean, enums; arrays only as multi-select enums) and servers MUST NOT
use it for passwords, API keys, tokens or payment credentials. URL mode (introduced in 2025-11-25) sends the user to a
URL out of band; servers MUST NOT put user-sensitive data or a pre-authenticated URL in it, SHOULD use HTTPS, and MUST
verify that the user who opens the URL is the user the elicitation was issued for. A bare `elicitation: {}` capability
means form only; servers MUST NOT send a mode the client did not declare. Responses are `accept`, `decline` or `cancel`.
URL mode is for third-party authorization and secrets, "not for authorizing the MCP client's access to the MCP server".
[@mcp2026elicitation]

### Multi round-trip requests replace server-initiated elicitation {#mrtr}

In 2026-07-28 a server answers `tools/call`, `prompts/get` or `resources/read` with `resultType: "input_required"`
carrying `inputRequests` and an optional opaque `requestState`; the client retries with `inputResponses` and echoes the
state. Servers MUST treat `requestState` as attacker-controlled and protect its integrity (HMAC or AEAD) whenever it
affects authorization or logic, SHOULD bind it to principal, short expiry and originating request, and MUST enforce
single use server-side where needed. Servers MUST NOT send requests the client did not declare capability for, and MUST
NOT assume the client will retry. The completion notification and `elicitationId` of URL mode were removed.
[@mcp2026mrtr; @mcp2026changelog]

### Tasks are now an extension {#tasks-extension}

Servers return a `CreateTaskResult` (`resultType: "task"`) only to clients that declared `io.modelcontextprotocol/tasks`;
clients poll `tasks/get`, answer mid-flight input with `tasks/update`, and may `tasks/cancel`; statuses are `working`,
`input_required`, `completed`, `failed`, `cancelled`. `tasks/list` and the blocking `tasks/result` are gone; the
server decides per request whether to create a task. The extension's own repository holds the full specification; this
note read only its overview page. [@mcp2026tasks; @mcp2026changelog]

## Practice

- A single-owner server that is its own authorization server is a supported shape: the spec leaves the authorization
  server's implementation open and only requires OAuth 2.1 behaviour and metadata. [@mcp2026authorization]
- Mature clients try CIMD first when `client_id_metadata_document_supported` is set, so an authorization server that
  offers only DCR still works but is the legacy path. [@mcp2026registration]
- Servers keep interactive questions out of form mode when they involve secrets and use URL mode to a page on the
  server's own origin that re-checks the signed-in user. [@mcp2026elicitation]

## Open questions

- Whether the `mcp` Python SDK (2.2.0 installed) will expose a server-side CIMD hook (fetching and validating a
  URL-shaped `client_id`); its server authorization metadata, read in the installed source, has no
  `client_id_metadata_document_supported` field set and its authorize handler emits no `iss`. Test: upgrade the SDK and
  inspect the metadata and redirect.
- When the spec upgrades `iss` to MUST (only "expected" in 2026-07-28; no date found) and when DCR leaves the spec
  (earliest twelve months after 2026-07-28). (uncited: no published schedule found)
- Which production chat clients already send a CIMD `client_id` and a per-request `resource` that differs from the
  server's `/mcp` URL. (uncited: no client matrix was checked)
- Whether task-based waiting suits `wait_for_session`; the extension's full spec was not read, only its overview.

## Project evidence

- `packages/ahp-mcp/tests/test_auth.py` runs the OAuth flow end to end and asserts the path-inserted resource metadata
  URL and the 401 `WWW-Authenticate` pointer: bears on [#discovery](#discovery).
- `packages/ahp-mcp/tests/test_ask.py` drives elicitation under both the legacy request channel and 2026-07-28 result
  retry: bears on [#mrtr](#mrtr).
- Installed `mcp` 2.2.0 seals `requestState` with AES-GCM bound to the principal (`mcp/server/request_state.py`): bears
  on [#mrtr](#mrtr).
- Commit `0bdd57c` (2026-12-06) brings ahp-mcp in line: a foreign `resource` is refused with `invalid_target`, `iss`
  is on every authorization response and matches the AS metadata `issuer` and `authorization_servers` exactly, and
  CIMD client IDs are accepted alongside DCR. `packages/ahp-mcp/tests/test_auth_spec.py` covers each: bears on
  [#audience-binding](#audience-binding), [#issuer-identification](#issuer-identification),
  [#client-registration](#client-registration).

## Implications

- **Keep: resource binding.** `auth.py` stamps `resource=self.resource` on every code and token and `server.py` sets
  `validate_token_resource=True` for the built-in server, which meets [#audience-binding](#audience-binding). One gap:
  `_login` ignores the `resource` the client sent; a mismatching value should be refused with `invalid_target` (RFC 8707)
  rather than silently replaced. [@campbell2020resource]
- **Add: `iss` in authorization responses.** `_login` builds its redirect with `construct_redirect_uri(redirect, code=...,
  state=...)` only; add `iss=self.issuer_url` and `authorization_response_iss_parameter_supported: true` in the metadata
  (this needs an SDK route or a metadata override in `server.py`), per [#issuer-identification](#issuer-identification).
  A SHOULD today, a MUST later.
- **Add: CIMD.** Only DCR exists (`register_client`, `ClientRegistrationOptions(enabled=True)` in `server.py`), which is
  now Deprecated; implement a CIMD path in `OwnerAuthorizationServer.get_client` (fetch a URL `client_id`, check
  `client_id` equality, apply `--allow-redirect`, SSRF guards, cache) and advertise `client_id_metadata_document_supported`.
  Keep DCR for older clients. See [#client-registration](#client-registration). The consent page in `_form` should
  keep showing the redirect host (already does), which the spec requires for localhost redirects.
- **Keep: form-only elicitation.** `ask.py` `can_ask` declines clients that declare only URL mode and asks permissions
  and questions as form fields with no secrets, matching [#elicitation-modes](#elicitation-modes). The README line
  "A tool's sign-in, and a question that is only a link, are always left to an AHP client" is consistent with the
  rule that URL mode is not for client authorization; if URL mode is ever added, route through a signed-in connect page
  on the server's own origin that checks the owner session.
- **Keep: result-retry elicitation.** `can_ask` already treats protocol 2026-07-28 as always able to ask, and the SDK
  seals `requestState`. Do not hand-roll `requestState` in `ask.py` or `server.py`; if it is ever used, rely on the SDK
  boundary ([#mrtr](#mrtr)). Update the README, which cites authorization 2025-06-18 and elicitation 2025-11-25, to
  name 2026-07-28 and link this note.
- **Consider: tasks.** `wait_for_session` blocks up to 300 seconds; stateless HTTP and intermediaries make long holds
  fragile. A task handle with `input_required` would fit, but only after the SDK offers the extension and the full
  extension spec is read ([#tasks-extension](#tasks-extension)). No change now.
- **Keep: refresh rotation and short access tokens.** `exchange_refresh_token` rotates and `access_token_ttl` is one
  hour, in line with the security page's short-lived-token and refresh-rotation requirements. [@mcp2026security]

## Changelog

- 2026-12-06: first pass (covers through 2026-12-06; searched the modelcontextprotocol.io specification changelogs for
  2025-11-25, 2026-07-28 and draft, the 2025-06-18 and 2026-07-28 authorization, registration, discovery and security
  pages, the 2026-07-28 elicitation and multi round-trip pages, the tasks extension overview, RFC 8707, 9728, 8414, 9207
  and 7591; compared with `ahp-mcp` sources and installed `mcp` 2.2.0; did not read individual SEP texts or the tasks
  extension repository).
- 2026-12-06: Project evidence records ahp-mcp now complying with #audience-binding, #issuer-identification and
  #client-registration (no new search).
