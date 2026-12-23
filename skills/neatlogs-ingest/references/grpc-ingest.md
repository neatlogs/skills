# OTLP/gRPC ingest

Use the app's existing OTLP exporter or Collector when the selected workflow already emits OpenTelemetry. Keep its protocol when supported. For a workflow with no SDK coverage or OpenTelemetry setup, use the direct HTTP API at `POST /v1/trace`.

For other managed projects, configure a standard OTLP trace exporter with:

```text
Endpoint: ingest.neatlogs.com:443
TLS: enabled
Metadata: x-api-key=<Neatlogs project key>
Service: opentelemetry.proto.collector.trace.v1.TraceService/Export
```

For EU projects, use `eu.ingest.neatlogs.com:443` with TLS and `x-api-key` gRPC metadata.

Send the selected project key or managed project ingest key (`nli_…`) in `x-api-key` metadata for gRPC. For OTLP/HTTP, send the same credential in the `x-api-key` header.

OpenTelemetry environment variables for other managed projects:

```bash
export OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=grpc
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=https://ingest.neatlogs.com
export OTEL_EXPORTER_OTLP_TRACES_HEADERS=x-api-key=$NEATLOGS_API_KEY
```

For EU projects, use this complete configuration instead:

```bash
export OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=grpc
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=https://eu.ingest.neatlogs.com
export OTEL_EXPORTER_OTLP_TRACES_HEADERS=x-api-key=$NEATLOGS_API_KEY
```

Register a batch span processor and flush or shut down the tracer provider before a short-lived process exits.

OpenTelemetry GenAI retrieval attributes are normalized as follows:

| OpenTelemetry | Neatlogs |
|---|---|
| `gen_ai.retrieval.query.text` | `neatlogs.retriever.query` |
| `gen_ai.retrieval.top_k` | `neatlogs.retriever.top_k` |
| `gen_ai.retrieval.documents` | `neatlogs.retriever.documents` |

`POST /v1/traces` is the separate OTLP/HTTP protobuf endpoint. It is not the nested-JSON HTTP ingest API.
