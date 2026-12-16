# Instrument the selected application path

Run these commands inside the coding agent. The setup session supplies the executable paths. In a standalone plugin session, use an installed `neatlogs` executable or perform the equivalent source and dependency checks with the host's tools.

## Find the exact edit sites

Use the known entry point, SDK initialization, and immediate callers as the first files to inspect. For discovery when the user has no target, omit `--file` to get a bounded inventory. Use returned file and line references as leads, then read the source and follow the actual calls.

```sh
"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-instrument scan --path "$app" --file "$entry_file" "$startup_file"
"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-instrument check --path "$app" --file "$entry_file" --function "$entry_function"
```

Pass `--line` from the scan when a name occurs more than once. The check reports source evidence for local capture. Read framework registration and callers to decide whether the function is already covered, including capture configured elsewhere. A dependency declaration alone does not establish a runtime owner.

## Resolve integrations and dependencies

Call `setup-instrument plan --path "$app" --route sdk --language "$language" --manager "$manager"` through the same CLI. Add `--integrations <ids...>` for providers, frameworks, and vector stores actually used on this workflow. For the existing OpenTelemetry or direct HTTP route, pass `--route otlp` or `--route http` and use the returned ingest skill.

Read the returned base and integration skills. Use the install extras and SDK API for the app's actual versions. When a Python skill requires extras, pass `--python-extras <names...>` to the plan after confirming them. A Python instrumentor result is a candidate for an operation that needs it. A framework hook or wrapper already capturing that operation keeps ownership.

When the SDK plan returns `ready`, call `setup-instrument install-sdk` with the same app, language, manager and applicable integrations and extras as the plan. Reuse an `already_declared` dependency. When the result is `use_project_workflow`, use the app's existing dependency workflow and preserve its version constraint. Keep the manifest and lockfile consistent. Upgrade an existing SDK only when the chosen API requires it.

## Apply and review the edits

Use the host's edit tools and the selected SDK or ingest skill. Start with the real production workflow boundary. Reuse existing initialization, provider clients, framework callbacks, and exporter configuration where applicable. Add the selected wrapper, hook, processor, or exporter at the actual capture point. Use one app-owned root where necessary to group meaningful operations and bind the native identity there. Add spans only for uncovered operations.

Preserve the entry point's arguments, result, streaming, error behavior and call order. After edits, scan the touched startup and workflow files and check the selected functions again. Compare the results and focused diff with the original capture ownership. Run the app's normal build, syntax, or type check as appropriate, then hand the real start and exercise commands to `/neatlogs:verify`.

## Record the commit that runs

NeatLogs shows which commit of the application produced a trace, so a failure can be read in the exact code that ran. The SDK finds the commit on its own when the app starts from source files that Git tracks, and when Vercel, Render or Railway itself deploys the repository. It cannot when:

- the image has no `.git`, which is the usual Docker build
- a TypeScript app runs build output that Git ignores, such as `dist/`
- a Go binary was built without `.git`, or runs through `go run`
- CI deploys to one of those hosts with the host's CLI, so the host never sees the commit

For those, set `NEATLOGS_RELEASE` to the full 40-character commit SHA in the environment the app runs in. Use the variable, not an `init()` option: SDK versions that do not read it ignore it.

In a Dockerfile, add this to the final stage, after the dependency install so its cached layers stay valid:

```dockerfile
ARG GIT_SHA
ENV NEATLOGS_RELEASE=$GIT_SHA
```

Then pass the commit where the image is built, for example `--build-arg GIT_SHA="$(git rev-parse HEAD)"`, `GIT_SHA=${{ github.sha }}` under `build-args` in a GitHub Actions build step, or `args` under `build` in a Compose file. An empty value is ignored, so a local build without the argument still works. Without an image, set the variable in the step that builds and deploys the app.

- The value comes from the build. Never write a fixed SHA into code, a Dockerfile or an environment file: it overrides what the SDK finds and goes stale with the next commit. Leave it unset for local development.
- Keep a `NEATLOGS_RELEASE` or `release` the app already sets. If it holds a version label such as `v2.4.0`, leave it and add `vcs.ref.head.revision=$GIT_SHA` to the app's `OTEL_RESOURCE_ATTRIBUTES` instead, next to any values already there.
- It is not a secret, so it needs no secret store. When the build or deployment is configured outside the repository, do not guess: name the exact setting in the final report.
- A local run started from the repository reports its commit without this, so it does not show that production will. Say so in the final report when this step applied.
