# API fixture provenance

`server-openapi.json` is a reduced Hindsight 1.3.2 OpenAPI schema fixture containing the public retain/recall request definitions and their referenced component schemas. It contains no endpoint, credentials, bank data or deployment configuration. The Hindsight API specification identifies its licence as Apache 2.0; see the [upstream API reference](https://hindsight.ai/oss/api-reference) and [Apache 2.0 licence](https://www.apache.org/licenses/LICENSE-2.0).

The remaining source is covered by the included LICENSE.md, aligned with the first-party sidecar components reused below.

`src/http_boundary.py` and the logging/redaction pattern in `src/security.py` are adapted from Streaming-Tech Linear MCP at revision `1445a993b5eb1c515397413840935a378f5af1f1`. The HTTP response middleware is kept unchanged to share fixes between sidecars. The new transport also follows Linear's low-level tool-dispatch boundary to avoid leaking validation inputs and Grafana's FastMCP HTTP lifecycle pattern. These shared first-party components are covered by the included `LICENSE.md` (FSL-1.1-Apache-2.0).
