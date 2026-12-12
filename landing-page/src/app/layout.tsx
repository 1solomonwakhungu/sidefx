import type { Metadata } from "next";
import "./globals.css";

const SITE_URL = "https://sidefx.harlo.dev";

export const metadata: Metadata = {
  metadataBase: new URL(SITE_URL),
  title: {
    default:
      "sidefx — Idempotent MCP Proxy, CLI Wrapper & Local SQLite Journal for AI Agents",
    template: "%s — sidefx",
  },
  description:
    "$0 MIT open-source idempotent MCP proxy, CLI mutation wrapper, local SQLite WAL write-ahead journal, crash recovery for AI agents, and ground-truth session receipts. 0 LLM calls, Python 3.11+ stdlib, Claude Code / Codex / Cursor compatible.",
  alternates: {
    canonical: "/",
  },
  openGraph: {
    type: "website",
    url: SITE_URL,
    siteName: "sidefx",
    title:
      "sidefx — Idempotent MCP Proxy, CLI Wrapper & Local SQLite Journal for AI Agents",
    description:
      "Prevent duplicate git push, gh, and MCP writes after timeouts and crashes. $0 MIT open source, 0 LLM calls, local SQLite WAL journal, crash reconciler, and ground-truth session receipts.",
  },
  twitter: {
    card: "summary_large_image",
    title:
      "sidefx — Idempotent MCP Proxy, CLI Wrapper & Local SQLite Journal for AI Agents",
    description:
      "$0 MIT open-source local SQLite WAL journal, stdio MCP proxy, CLI mutation wrapper, crash reconciler, and ground-truth session receipts with 0 LLM calls.",
  },
};

const THEME_INIT_SCRIPT = `(function(){try{var d=document.documentElement;var p=new URLSearchParams(window.location.search);var qT=p.get('theme');var t=(qT==='dark'||qT==='light')?qT:localStorage.getItem('sidefx-theme');if(t!=='dark'&&t!=='light'){t=window.matchMedia&&window.matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light';}d.dataset.tonalTheme=t;d.dataset.tonalMode='pill';}catch(e){}})();`;

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_INIT_SCRIPT }} />
        <link rel="preconnect" href="https://fonts.googleapis.com" />
        <link
          rel="preconnect"
          href="https://fonts.gstatic.com"
          crossOrigin="anonymous"
        />
        <link
          href="https://fonts.googleapis.com/css2?family=Google+Sans:opsz,wght@17..18,400;17..18,500;17..18,700&display=swap"
          rel="stylesheet"
        />
      </head>
      <body>{children}</body>
    </html>
  );
}
