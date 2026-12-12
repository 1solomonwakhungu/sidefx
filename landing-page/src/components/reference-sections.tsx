import Link from "next/link";
import { ArrowUpRight } from "lucide-react";
import { SurfaceTile } from "@/components/tonal/surface-tile";
import { TonalChip } from "@/components/tonal/chip";
import { ChevronLink } from "@/components/tonal/chevron-link";
import {
  COMPARISON_ROWS,
  FAQ_ITEMS,
  HARLO_SIBLING_TOOLS,
  QUICKSTART_60S_STEPS,
  SITE_META,
  SPEC_TABLE_ROWS,
  WHEN_NOT_TO_USE,
} from "@/lib/sidefx-data";

function serializeJsonLd(data: unknown): string {
  return JSON.stringify(data).replace(/</g, "\\u003c");
}

export function JsonLdSchemas({ page = "home" }: { page?: "home" | "compare" }) {
  const softwareApp = {
    "@context": "https://schema.org",
    "@type": "SoftwareApplication",
    name: "sidefx",
    alternateName: [
      "sidefx MCP proxy",
      "sidefx CLI wrapper",
      "sidefx outbound effects journal",
    ],
    applicationCategory: "DeveloperApplication",
    applicationSubCategory: "AI Agent Infrastructure",
    operatingSystem: "macOS, Linux",
    softwareVersion: SITE_META.semver,
    dateModified: SITE_META.dateModified,
    url: SITE_META.siteUrl,
    downloadUrl: SITE_META.pypiUrl,
    installUrl: SITE_META.pypiUrl,
    codeRepository: SITE_META.repoUrl,
    license: "https://opensource.org/licenses/MIT",
    isAccessibleForFree: true,
    programmingLanguage: "Python",
    runtimePlatform: "Python >= 3.11 standard library (0 third-party runtime dependencies)",
    description:
      "Idempotent MCP proxy, CLI mutation wrapper, local SQLite WAL write-ahead journal, crash recovery for AI agents, and ground-truth session receipts. $0 / Free MIT open source, 0 LLM calls, Claude Code / Codex / Cursor compatible.",
    offers: {
      "@type": "Offer",
      price: "0",
      priceCurrency: "USD",
      availability: "https://schema.org/InStock",
    },
    author: {
      "@type": "Person",
      name: "Solomon Wakhungu",
      url: SITE_META.harloUrl,
    },
    publisher: {
      "@type": "Organization",
      name: "harlo.dev",
      url: SITE_META.harloUrl,
    },
    sameAs: [SITE_META.repoUrl, SITE_META.pypiUrl, SITE_META.harloUrl],
    featureList: [
      "Transparent stdio JSON-RPC 2.0 idempotent MCP proxy for Claude Code, Cursor, and Codex",
      "CLI mutation wrapper (sidefx wrap) to prevent duplicate git push, gh issue/pr create, curl POST webhooks, and deploy scripts",
      "Local SQLite WAL write-ahead journal (PRAGMA journal_mode=WAL, synchronous=FULL)",
      "0 LLM calls and 0 third-party runtime dependencies (pure Python 3.11+ stdlib)",
      "Fail-closed crash recovery for AI agents (OUTCOME UNKNOWN -32002 / exit 75, 124) with read-only git ls-remote and GitHub REST reconcilers",
      "Deterministic .sidefx.json preflight policy guardrails (-32001)",
      "Ground-truth Markdown, text, and JSON session receipts (sidefx report) plus Claude Code Stop hook",
    ],
  };

  const faqPage = {
    "@context": "https://schema.org",
    "@type": "FAQPage",
    mainEntity: FAQ_ITEMS.map((item) => ({
      "@type": "Question",
      name: item.question,
      acceptedAnswer: {
        "@type": "Answer",
        text: item.answer,
      },
    })),
  };

  const schemas: unknown[] = [softwareApp, faqPage];

  if (page === "compare") {
    schemas.push({
      "@context": "https://schema.org",
      "@type": "BreadcrumbList",
      itemListElement: [
        {
          "@type": "ListItem",
          position: 1,
          name: "sidefx",
          item: SITE_META.siteUrl,
        },
        {
          "@type": "ListItem",
          position: 2,
          name: "Compare Alternatives",
          item: `${SITE_META.siteUrl}/compare`,
        },
      ],
    });
  }

  return (
    <>
      {schemas.map((schema, index) => (
        <script
          key={index}
          type="application/ld+json"
          dangerouslySetInnerHTML={{ __html: serializeJsonLd(schema) }}
        />
      ))}
    </>
  );
}

export function SpecsPricingSection() {
  return (
    <section id="specs" className="flex flex-col gap-6">
      <div className="flex flex-col gap-2 max-w-3xl">
        <TonalChip tone="blue" className="self-start">
          Specifications & Pricing · Updated {SITE_META.updatedYear}
        </TonalChip>
        <h2 className="t-headline text-[28px] sm:text-[36px]">
          Technical specifications, constraints & pricing
        </h2>
        <p className="t-body text-[15.5px]">
          <strong className="font-medium text-[var(--t-ink)]">sidefx</strong> is
          a <strong className="font-medium text-[var(--t-ink)]">$0 / Free / MIT Open Source</strong>{" "}
          idempotent MCP proxy, CLI wrapper, and crash recovery layer for AI
          agents built on local SQLite WAL with{" "}
          <strong className="font-medium text-[var(--t-ink)]">0 LLM calls</strong>.
          Every figure below comes directly from{" "}
          <code className="font-mono text-[13.5px] text-[var(--t-ink)]">pyproject.toml</code>,{" "}
          <code className="font-mono text-[13.5px] text-[var(--t-ink)]">uvx sidefx eval</code>,
          and{" "}
          <code className="font-mono text-[13.5px] text-[var(--t-ink)]">evals/benchmark.py</code>.
        </p>
      </div>

      <SurfaceTile tone="white" bordered padding="none" className="overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full min-w-[700px] border-collapse text-left">
            <caption className="sr-only">
              sidefx technical specifications, constraints, compatibility, and pricing (Updated 2026)
            </caption>
            <thead>
              <tr className="border-b border-[var(--t-border-subtle)] bg-[var(--t-surface)]">
                <th
                  scope="col"
                  className="py-3.5 px-5 text-[12px] font-medium uppercase tracking-[0.04em] text-[var(--t-ink-muted)] w-[22%]"
                >
                  Attribute
                </th>
                <th
                  scope="col"
                  className="py-3.5 px-5 text-[12px] font-medium uppercase tracking-[0.04em] text-[var(--t-ink-muted)] w-[36%]"
                >
                  Specification
                </th>
                <th
                  scope="col"
                  className="py-3.5 px-5 text-[12px] font-medium uppercase tracking-[0.04em] text-[var(--t-ink-muted)] w-[42%]"
                >
                  Verified Details
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--t-border-subtle)]">
              {SPEC_TABLE_ROWS.map((row) => (
                <tr
                  key={row.attribute}
                  className="align-top hover:bg-[var(--t-surface)]/50 transition-colors"
                >
                  <th
                    scope="row"
                    className="py-3.5 px-5 text-[13.5px] font-medium text-[var(--t-ink)]"
                  >
                    {row.attribute}
                  </th>
                  <td className="py-3.5 px-5 text-[13.5px] font-medium text-[var(--t-ink)] leading-[1.5]">
                    {row.specification}
                  </td>
                  <td className="py-3.5 px-5 text-[13px] leading-[1.55] text-[var(--t-ink-secondary)]">
                    {row.details}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </SurfaceTile>
    </section>
  );
}

export function ComparisonSection({
  showComparePageLink = false,
}: {
  showComparePageLink?: boolean;
}) {
  return (
    <section id="compare" className="flex flex-col gap-6">
      <div className="flex flex-col sm:flex-row sm:items-end sm:justify-between gap-4">
        <div className="flex flex-col gap-2 max-w-3xl">
          <TonalChip tone="warm" className="self-start">
            Honest Comparison · {SITE_META.updatedYear}
          </TonalChip>
          <h2 className="t-headline text-[28px] sm:text-[36px]">
            How sidefx compares to hooks, Temporal, LangSmith & dry-run scripts
          </h2>
          <p className="t-body text-[15.5px]">
            Most teams start by reaching for raw harness hooks, workflow
            orchestrators, observability platforms, or shell{" "}
            <code className="font-mono text-[13.5px] text-[var(--t-ink)]">--dry-run</code>{" "}
            flags. Here is where{" "}
            <strong className="font-medium text-[var(--t-ink)]">sidefx</strong>{" "}
            fits — and where another tool is the better choice.
          </p>
        </div>

        {showComparePageLink && (
          <Link
            href="/compare"
            className="inline-flex items-center gap-1.5 self-start sm:self-auto rounded-full bg-[var(--t-surface)] hover:bg-[var(--t-surface-muted)] border border-[var(--t-border-subtle)] px-4 py-2 text-[13px] font-medium text-[var(--t-ink)] transition-colors shrink-0 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--t-ring)]"
          >
            <span>Full comparison page</span>
            <ArrowUpRight className="h-3.5 w-3.5 text-[var(--t-ink-muted)]" />
          </Link>
        )}
      </div>

      {/* Plain SSR HTML Comparison Table */}
      <SurfaceTile tone="white" bordered padding="none" className="overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full min-w-[920px] border-collapse text-left">
            <caption className="sr-only">
              Comparison of sidefx against raw Claude Code and Codex hooks, Temporal durable execution frameworks, LangSmith and Langfuse observability, and manual dry-run scripts
            </caption>
            <thead>
              <tr className="border-b border-[var(--t-border-subtle)] bg-[var(--t-surface)]">
                <th
                  scope="col"
                  className="py-3.5 px-4 text-[12px] font-medium uppercase tracking-[0.04em] text-[var(--t-ink-muted)] w-[16%]"
                >
                  Tool / Approach
                </th>
                <th
                  scope="col"
                  className="py-3.5 px-4 text-[12px] font-medium uppercase tracking-[0.04em] text-[var(--t-ink-muted)] w-[13%]"
                >
                  Cost
                </th>
                <th
                  scope="col"
                  className="py-3.5 px-4 text-[12px] font-medium uppercase tracking-[0.04em] text-[var(--t-ink-muted)] w-[16%]"
                >
                  Runtime Footprint
                </th>
                <th
                  scope="col"
                  className="py-3.5 px-4 text-[12px] font-medium uppercase tracking-[0.04em] text-[var(--t-ink-muted)] w-[12%]"
                >
                  Zero-LLM
                </th>
                <th
                  scope="col"
                  className="py-3.5 px-4 text-[12px] font-medium uppercase tracking-[0.04em] text-[var(--t-ink-muted)] w-[21%]"
                >
                  Write-Ahead Idempotency
                </th>
                <th
                  scope="col"
                  className="py-3.5 px-4 text-[12px] font-medium uppercase tracking-[0.04em] text-[var(--t-ink-muted)] w-[22%]"
                >
                  Crash Reconciliation & Receipts
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--t-border-subtle)]">
              {COMPARISON_ROWS.map((row) => (
                <tr
                  key={row.tool}
                  className={`align-top transition-colors ${
                    row.highlight
                      ? "bg-[var(--t-surface-cool)]/65 hover:bg-[var(--t-surface-cool)]"
                      : "hover:bg-[var(--t-surface)]/50"
                  }`}
                >
                  <th
                    scope="row"
                    className="py-4 px-4 text-[13.5px] font-medium text-[var(--t-ink)]"
                  >
                    <div className="flex flex-col gap-1">
                      <span>{row.tool}</span>
                      <span className="text-[11.5px] font-normal leading-[1.45] text-[var(--t-ink-muted)]">
                        Best fit: {row.bestFit}
                      </span>
                    </div>
                  </th>
                  <td className="py-4 px-4 text-[13px] leading-[1.5] text-[var(--t-ink-secondary)]">
                    {row.cost}
                  </td>
                  <td className="py-4 px-4 text-[13px] leading-[1.5] text-[var(--t-ink-secondary)]">
                    {row.footprint}
                  </td>
                  <td className="py-4 px-4 text-[13px] leading-[1.5] font-medium text-[var(--t-ink)]">
                    {row.zeroLlm}
                  </td>
                  <td className="py-4 px-4 text-[13px] leading-[1.5] text-[var(--t-ink-secondary)]">
                    {row.idempotency}
                  </td>
                  <td className="py-4 px-4 text-[13px] leading-[1.5] text-[var(--t-ink-secondary)]">
                    {row.reconciliation}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </SurfaceTile>

      {/* Honest Trade-offs: When NOT to use sidefx */}
      <SurfaceTile tone="warm" bordered padding="md" className="flex flex-col gap-5">
        <div className="flex flex-col gap-1.5 max-w-3xl">
          <TonalChip tone="warning" className="self-start">
            Honest Trade-Offs
          </TonalChip>
          <h3 className="t-headline text-[22px] sm:text-[26px]">
            When NOT to use sidefx
          </h3>
          <p className="t-body text-[14.5px]">
            <strong className="font-medium text-[var(--t-ink)]">sidefx</strong>{" "}
            stays small and deterministic by deliberately leaving distributed
            orchestration and LLM telemetry to dedicated tools. Skip or pair it
            in these cases:
          </p>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {WHEN_NOT_TO_USE.map((item) => (
            <div
              key={item.title}
              className="rounded-[var(--t-radius-sm)] bg-[var(--t-elevated)] border border-[var(--t-border-subtle)] p-4 flex flex-col gap-1.5"
            >
              <h4 className="text-[14.5px] font-medium text-[var(--t-ink)]">
                {item.title}
              </h4>
              <p className="text-[13.5px] leading-[1.55] text-[var(--t-ink-secondary)]">
                {item.description}
              </p>
            </div>
          ))}
        </div>
      </SurfaceTile>

      {/* 60-Second Quick-Start (Plain SSR HTML) */}
      <SurfaceTile tone="cool" bordered padding="md" className="flex flex-col gap-5">
        <div className="flex flex-col sm:flex-row sm:items-end sm:justify-between gap-3">
          <div className="flex flex-col gap-1.5 max-w-2xl">
            <TonalChip tone="mint" className="self-start">
              60-Second Quick-Start
            </TonalChip>
            <h3 className="t-headline text-[22px] sm:text-[26px]">
              From zero install to verified receipts in four commands
            </h3>
          </div>
          <ChevronLink
            href={`${SITE_META.repoUrl}#quick-start`}
            target="_blank"
            rel="noopener noreferrer"
            className="shrink-0"
          >
            Quick-start on GitHub
          </ChevronLink>
        </div>

        <ol className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {QUICKSTART_60S_STEPS.map((item) => (
            <li
              key={item.step}
              className="rounded-[var(--t-radius-sm)] bg-[var(--t-elevated)] border border-[var(--t-border-subtle)] p-4 flex flex-col gap-2.5"
            >
              <div className="flex items-center gap-2">
                <span className="inline-flex h-6 px-2 items-center justify-center rounded-full bg-[var(--t-blue-tint)] text-[11.5px] font-mono font-medium text-[var(--t-blue-hover)]">
                  {item.step}
                </span>
                <span className="text-[14px] font-medium text-[var(--t-ink)]">
                  {item.title}
                </span>
              </div>
              <pre className="rounded-[10px] bg-[var(--t-surface)] border border-[var(--t-border-subtle)] px-3 py-2 font-mono text-[12.5px] text-[var(--t-ink)] overflow-x-auto">
                <code>{item.command}</code>
              </pre>
              <p className="text-[12.5px] leading-[1.5] text-[var(--t-ink-secondary)]">
                {item.note}
              </p>
            </li>
          ))}
        </ol>
      </SurfaceTile>
    </section>
  );
}

export function HarloEcosystemStrip() {
  return (
    <section
      aria-label="Related deterministic AI agent tools on harlo.dev"
      className="flex flex-col gap-4"
    >
      <div className="flex flex-col sm:flex-row sm:items-end sm:justify-between gap-2">
        <div>
          <p className="text-[12px] font-medium uppercase tracking-[0.05em] text-[var(--t-ink-muted)] mb-1">
            harlo.dev Deterministic Agent Stack
          </p>
          <h2 className="t-headline text-[22px] sm:text-[26px]">
            Sibling zero-LLM tools that pair with sidefx
          </h2>
        </div>
        <ChevronLink href={SITE_META.harloUrl}>Explore harlo.dev</ChevronLink>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        {HARLO_SIBLING_TOOLS.map((tool) => (
          <a
            key={tool.name}
            href={tool.url}
            className="group rounded-[var(--t-radius-card)] bg-[var(--t-surface)] hover:bg-[var(--t-surface-muted)] border border-[var(--t-border-subtle)] p-5 flex flex-col justify-between gap-3 transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--t-ring)]"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="font-mono text-[14.5px] font-medium text-[var(--t-ink)] group-hover:text-[var(--t-blue)] transition-colors">
                {tool.name}
              </span>
              <ArrowUpRight className="h-4 w-4 text-[var(--t-ink-muted)] group-hover:text-[var(--t-blue)] transition-colors shrink-0" />
            </div>
            <p className="text-[13px] leading-[1.55] text-[var(--t-ink-secondary)]">
              {tool.tagline}
            </p>
          </a>
        ))}
      </div>
    </section>
  );
}
