# Security

The hosted Render demonstration uses synthetic data and requires an authorized
manager account. It is not intended for unrestricted public inputs. The health
endpoint is public. Keep access controlled and avoid submitting real contracts,
personal records, or secrets. LangSmith tracing and outbound email dispatch
are disabled for the hosted demo.

## Dependency advisories

These findings come from the snapshot's npm lockfile and the Python dependency
metadata in the reused verification environment. The Python transitive versions
installed on Render were not independently verified.

| Package | Applicability | Mitigation |
| --- | --- | --- |
| `orjson` 3.13.0 | Required transitive dependency through `langgraph-checkpoint-postgres`, `langgraph-sdk`, and LangSmith on CPython. Advisories cover JSON key substitution, two serializer buffer overflows, and a use-after-free involving released memory views. | Keep the demo access-controlled and synthetic, and keep tracing disabled. Verify the resolved Render version and runtime call paths. Before accepting untrusted inputs, validate a compatible patched release or a dependency change that removes the affected library. |
| `pip` 25.0.1 | Present in the reused environment as installer tooling. Its advisories apply to package installation and related build operations. The Render build uses pip, with its tool version unverified. | Use a trusted package index and a patched installer for future builds. Version 26.2 includes the newest fix among the six findings from the review. |
| `minimatch` 11.0.9 | Locked development dependency used by ESLint and TypeScript tooling. Untrusted matcher options can affect later matching decisions in the same process. Browser runtime dependencies exclude it. | Use trusted lint and build configuration. Update the lockfile to a compatible patched version, starting at 11.0.10, in a separately reviewed dependency change. |

- `orjson`: [PYSEC-2026-4403](https://osv.dev/vulnerability/PYSEC-2026-4403), [PYSEC-2026-4404](https://osv.dev/vulnerability/PYSEC-2026-4404), [PYSEC-2026-4405](https://osv.dev/vulnerability/PYSEC-2026-4405), [PYSEC-2026-4406](https://osv.dev/vulnerability/PYSEC-2026-4406). The reviewed advisories list no patched release.
- `pip`: [CVE-2025-8869](https://github.com/advisories/GHSA-4xh5-x5gv-qwph), [CVE-2026-1703](https://github.com/advisories/GHSA-6vgw-5pg2-w6jp), [CVE-2026-3219](https://github.com/advisories/GHSA-58qw-9mgm-455v), [CVE-2026-6357](https://github.com/advisories/GHSA-jp4c-xjxw-mgf9), [CVE-2026-8643](https://github.com/advisories/GHSA-wf93-45jw-7689), [CVE-2026-13346](https://github.com/advisories/GHSA-qwm4-qh6w-59xr).
- `minimatch`: [GHSA-3924-r96c-gp9w](https://github.com/advisories/GHSA-3924-r96c-gp9w).

## Runtime exposure

Source review found no direct application calls to `orjson` and no FastAPI route
configured to use it as the response serializer. The PostgreSQL checkpoint
adapter is used by diagnostic tooling. The workspace runs LangGraph locally,
and the hosted demo disables LangSmith tracing. These facts limit the exposure
identified in the review. Installed versions and indirect runtime paths on
Render remain unverified. Treat the `orjson` findings as unresolved for broader
hosted use.

## Report a security issue

Use a private maintainer channel, such as the repository's private vulnerability
reporting feature if available. Include the affected version or feature and a
sanitized description. Keep credentials, private identifiers, and production
records out of reports.
