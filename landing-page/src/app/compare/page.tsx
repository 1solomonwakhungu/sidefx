import type { Metadata } from "next";
import Link from "next/link";
import { ArrowLeft, ArrowUpRight } from "lucide-react";
import { BrandMark } from "@/components/brand-mark";
import { SurfaceTile } from "@/components/tonal/surface-tile";
import { TonalChip } from "@/components/tonal/chip";
import {
  ComparisonSection,
  HarloEcosystemStrip,
  JsonLdSchemas,
  SpecsPricingSection,
} from "@/components/reference-sections";
import { FAQ_ITEMS, SITE_META } from "@/lib/sidefx-data";

export const metadata: Metadata = {
  title:
    "Compare sidefx vs Claude Code Hooks, Temporal, LangSmith & Dry-Run Scripts (2026)",
  description:
    "Honest side-by-side comparison of sidefx ($0 MIT open source, 0 LLM calls, local SQLite WAL idempotent MCP proxy & CLI wrapper) against raw Claude Code/Codex hooks, Temporal, LangSmith/Langfuse, and manual dry-run flags — including when NOT to use sidefx.",
  alternates: {
    canonical: "/compare",
  },
  openGraph: {
    type: "website",
    url: `${SITE_META.siteUrl}/compare`,
    siteName: "sidefx",
    title:
      "Compare sidefx vs Claude Code Hooks, Temporal, LangSmith & Dry-Run Scripts (2026)",
    description:
      "Structured comparison table, honest trade-offs (when NOT to use sidefx), literal spec & pricing table, and 60-second uvx sidefx quick-start.",
  },
  twitter: {
    card: "summary_large_image",
    title:
      "Compare sidefx vs Claude Code Hooks, Temporal, LangSmith & Dry-Run Scripts (2026)",
    description:
      "Structured comparison table, honest trade-offs, literal spec table, and 60-second uvx sidefx quick-start.",
  },
};

export default function ComparePage() {
  return (
    <div className="min-h-screen bg-[var(--t-bg)] text-[var(--t-ink)] flex flex-col transition-colors duration-200">
      <JsonLdSchemas page="compare" />

      {/* Header */}
      <header className="sticky top-0 z-40 bg-[var(--t-bg)]/90 backdrop-blur-md border-b border-[var(--t-border-subtle)]">
        <div className="mx-auto max-w-6xl px-5 sm:px-8 h-16 flex items-center justify-between gap-3">
          <div className="flex items-center gap-3 min-w-0">
            <Link
              href="/"
              className="flex items-center gap-2.5 text-[17px] font-medium tracking-[-0.02em] text-[var(--t-ink)] shrink-0 rounded-[8px] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--t-ring)]"
            >
              <BrandMark className="h-6 w-6 shrink-0" />
              <span>sidefx</span>
            </Link>

            <span
              aria-hidden="true"
              className="hidden sm:inline-block h-4 w-px bg-[var(--t-border-subtle)]"
            />

            <Link
              href="/"
              className="hidden sm:inline-flex items-center gap-1.5 text-[13px] font-medium text-[var(--t-ink-secondary)] hover:text-[var(--t-ink)] transition-colors"
            >
              <ArrowLeft className="h-3.5 w-3.5" />
              <span>Back to overview</span>
            </Link>
          </div>

          <div className="flex items-center gap-2 shrink-0">
            <a
              href={SITE_META.pypiUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 rounded-full bg-[var(--t-surface)] hover:bg-[var(--t-surface-muted)] border border-[var(--t-border-subtle)] px-3.5 h-8 sm:h-9 text-[12.5px] font-medium text-[var(--t-ink)] transition-colors"
            >
              <span>PyPI</span>
              <ArrowUpRight className="h-3.5 w-3.5 opacity-70" />
            </a>
            <a
              href={SITE_META.repoUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 rounded-full bg-[var(--t-cta-bg)] hover:bg-[var(--t-cta-hover)] px-3.5 h-8 sm:h-9 text-[12.5px] font-medium text-[var(--t-cta-fg)] transition-colors"
            >
              <span>GitHub</span>
              <ArrowUpRight className="h-3.5 w-3.5" />
            </a>
          </div>
        </div>
      </header>

      <main className="flex-1 mx-auto w-full max-w-6xl px-5 sm:px-8 pt-12 sm:pt-16 pb-20 flex flex-col gap-18 sm:gap-22">
        {/* Page Hero */}
        <section className="flex flex-col gap-4 max-w-4xl">
          <TonalChip tone="blue" className="self-start">
            Comparison Guide · {SITE_META.version} · $0 MIT Open Source · Updated{" "}
            {SITE_META.updatedYear}
          </TonalChip>
          <h1 className="t-display text-[34px] sm:text-[48px] lg:text-[54px]">
            sidefx vs. Claude Code hooks, Temporal, LangSmith & manual dry-run
            flags
          </h1>
          <p className="t-body text-[16px] sm:text-[17.5px] text-[var(--t-ink-secondary)] max-w-3xl">
            Choosing crash recovery for AI agents depends on whether you need a
            local, zero-LLM write-ahead journal for coding agents (
            <strong className="font-medium text-[var(--t-ink)]">sidefx</strong>
            ), distributed microservice orchestration (
            <strong className="font-medium text-[var(--t-ink)]">Temporal</strong>
            ), or LLM prompt/token observability (
            <strong className="font-medium text-[var(--t-ink)]">
              LangSmith / Langfuse
            </strong>
            ). Below are the literal specs, verified trade-offs, and a 60-second
            quick-start.
          </p>
        </section>

        {/* Comparison Table + When NOT to use sidefx + 60-Second Quick-Start */}
        <ComparisonSection showComparePageLink={false} />

        {/* Literal SSR Spec & Pricing Table */}
        <SpecsPricingSection />

        {/* Plain SSR Open FAQ Section */}
        <section id="faq" className="flex flex-col gap-6">
          <div className="flex flex-col gap-2 max-w-3xl">
            <TonalChip tone="blue" className="self-start">
              Frequently Asked Questions
            </TonalChip>
            <h2 className="t-headline text-[28px] sm:text-[36px]">
              Answers on pricing, alternatives, crash recovery & privacy
            </h2>
          </div>

          <dl className="grid grid-cols-1 md:grid-cols-2 gap-5">
            {FAQ_ITEMS.map((item) => (
              <SurfaceTile
                key={item.question}
                tone="neutral"
                bordered
                padding="md"
                className="flex flex-col gap-2.5"
              >
                <dt className="text-[16px] font-medium tracking-[-0.015em] text-[var(--t-ink)] leading-[1.35]">
                  {item.question}
                </dt>
                <dd className="text-[14px] leading-[1.6] text-[var(--t-ink-secondary)]">
                  {item.answer}
                </dd>
              </SurfaceTile>
            ))}
          </dl>
        </section>

        {/* Related harlo.dev Ecosystem */}
        <HarloEcosystemStrip />
      </main>

      {/* Footer */}
      <footer className="border-t border-[var(--t-border-subtle)] mt-auto">
        <div className="mx-auto max-w-6xl px-5 sm:px-8 py-8 flex flex-col sm:flex-row items-center justify-between gap-4 text-[13px] text-[var(--t-ink-muted)]">
          <div className="flex items-center gap-2.5">
            <BrandMark className="h-5 w-5 shrink-0" />
            <span className="font-medium text-[var(--t-ink)]">sidefx</span>
            <span>·</span>
            <span>$0 MIT License</span>
            <span>·</span>
            <span>{SITE_META.version}</span>
            <span>·</span>
            <span>Updated {SITE_META.updatedYear}</span>
          </div>

          <div className="flex flex-wrap items-center justify-center gap-x-5 gap-y-2">
            <Link
              href="/"
              className="hover:text-[var(--t-ink)] transition-colors"
            >
              Overview
            </Link>
            <a
              href={SITE_META.repoUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="hover:text-[var(--t-ink)] transition-colors"
            >
              GitHub
            </a>
            <a
              href={SITE_META.pypiUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="hover:text-[var(--t-ink)] transition-colors"
            >
              PyPI
            </a>
            <a
              href={SITE_META.compactLedgerUrl}
              className="hover:text-[var(--t-ink)] transition-colors"
            >
              compact-ledger
            </a>
            <a
              href={SITE_META.handoffVerifyUrl}
              className="hover:text-[var(--t-ink)] transition-colors"
            >
              handoff-verify
            </a>
            <a
              href={SITE_META.harloUrl}
              className="hover:text-[var(--t-ink)] transition-colors"
            >
              harlo.dev
            </a>
          </div>
        </div>
      </footer>
    </div>
  );
}
